# -*- coding: utf-8 -*-
"""模拟真实电池保护故障(内存温度表法, 配置法兜底)。

原理(见 UDiskTools/_analysis/电池保护模拟触发方法.md):
  sensor_node_carrier 把 MCU 的 NTC 电压按 `battery_temperature_line` 换算成
  `battery_temp` 写入 `/tmp/ro/battery__battery`; app 的充电 NTC 保护、放电温度
  监控、启动前检查都读这一个值。

  内存表法: 在 carrier 进程 [heap] 里找到温度表, 把它当前电压所在那一段的两个
  温度改成目标值, 设备就会按真实保护逻辑上报 /hardware/error。
  不修改配置文件、不重启进程; 恢复时写回原始 6 字节即可。

  配置法兜底: 改 `/oem/bin/app/config/sensor_node_carrier.json` 的 ADC 阈值,
  让当前 NTC 落到目标温度段, 然后 killall carrier 重新加载; 恢复原配置。
"""
import json
import re
import struct
import time

from core.driver import split_texts
from core.logger import get_logger

log = get_logger()

#: 固件默认温度列(18 组, 最后一组是哨兵)
DEFAULT_TEMPS = (120, 110, 100, 90, 80, 70, 60, 50, 40, 30, 20, 10,
                 0, -10, -20, -30, -40, -1)

CONFIG_PATH = "/oem/bin/app/config/sensor_node_carrier.json"
#: 不同项目的 app 运行目录(10.63/10.71 等老项目只有 /tmp/approm)
APP_DIRS = ("/oem/bin/app", "/tmp/approm", "/data/bin/app")
#: 不同固件/项目的配置路径(与 onboard_ui 一样有 /oem 与 /tmp/approm 两种)
CONFIG_PATHS = (
    CONFIG_PATH,
    "/tmp/approm/config/sensor_node_carrier.json",
    "/oem/bin/approm/config/sensor_node_carrier.json",
)

#: 这些状态才算“在基站上”(用户 2026-12-09): 充电/充满/洗拖布/烘干
#: ★ work_status_base_station(对桩中)不算; 集尘也不算(用户 2026-12-09)
DOCK_STATUSES = frozenset({
    "work_status_charging", "work_status_full_charging",
    "work_status_dry_mop", "work_status_wash_mop",
})
SHM_PATH = "/tmp/ro/battery__battery"
MARKER_PATH = "/tmp/autotest_battery_sim.json"
CFG_BAK_PATH = "/tmp/autotest_battery_sim.cfg.bak"
HEAP_DUMP = "/tmp/autotest_battery_sim.heap"
PATCH_FILE = "/tmp/autotest_battery_sim.patch"


#: 页面/测试用的场景目录
SCENARIOS = (
    {"id": "charge_high", "group": "电池保护", "name": "电池充电高温",
     "event": "error_battery_high_temperture", "target_temp": 120,
     "requires_dock": True},
    {"id": "charge_low", "group": "电池保护", "name": "电池充电低温",
     "event": "error_battery_low_temperture", "target_temp": -26,
     "requires_dock": True},
    {"id": "discharge_high", "group": "电池保护", "name": "电池放电高温",
     "event": "error_battery_discharge_high_temperature", "target_temp": 80,
     "requires_dock": False},
    {"id": "discharge_low", "group": "电池保护", "name": "电池放电低温",
     "event": "error_battery_discharge_low_temperature", "target_temp": -40,
     "requires_dock": False},
)
#: 页面上的两个合并场景(用户 2026-12-09): 充电保护 / 放电保护各跑高温+低温
SCENARIO_GROUPS = (
    {"id": "charge", "name": "电池充电保护",
     "cases": ("charge_high", "charge_low")},
    {"id": "discharge", "name": "电池放电保护",
     "cases": ("discharge_high", "discharge_low")},
)
_BY_ID = {s["id"]: s for s in SCENARIOS}
_BY_EVENT = {s["event"]: s for s in SCENARIOS}
_GROUP_BY_ID = {g["id"]: g for g in SCENARIO_GROUPS}


def scenario_by_id(sid):
    return _BY_ID.get(str(sid or ""))


def scenario_by_event(event):
    return _BY_EVENT.get(str(event or ""))


def group_by_id(gid):
    return _GROUP_BY_ID.get(str(gid or ""))


def group_cases(group):
    return [scenario_by_id(x) for x in (group or {}).get("cases") or ()
            if scenario_by_id(x)]


class BatterySimError(RuntimeError):
    pass


def _hexdump(data):
    return str(data or b"").encode("latin1").hex()


class BatterySim:
    """一台设备的电池温度模拟器(SSH 操作, 线程内使用)。"""

    def __init__(self, ip, log_fn=None, timeout=8):
        self.ip = str(ip or "").strip()
        self._log = log_fn or (lambda _m: None)
        self._timeout = timeout
        self._ssh = None
        self._table = None          # {pid, addr, orig, th, temps, segments}
        self._used_memory = False
        self._cfg_backup = ""
        self._cfg_path = CONFIG_PATH

    # ── SSH ──
    def set_log_fn(self, fn):
        """替换日志回调(页面在 worker 创建后接到 Qt 信号上, 不能跨线程碰控件)."""
        self._log = fn or (lambda _m: None)

    def log(self, msg):
        try:
            self._log(str(msg))
        except Exception:
            pass

    def connect(self):
        # ★ 连接已死时不能直接复用(用户 2026-12-09): 10.71 扫描 carrier 堆时
        #   设备关掉 channel, 旧逻辑继续用死会话, 导致配置法兜底和 user_start.sh
        #   全部报 WinError 10054/SSH session not active。
        if self._ssh is not None:
            if self._client_alive():
                return self._ssh
            self.close()
        from core.apos.map_data import _connect
        client, err = _connect(self.ip, self._timeout)
        if client is None:
            raise BatterySimError("SSH 连接失败: %s" % (err or "未知错误"))
        self._ssh = client
        return client

    def _client_alive(self):
        try:
            tr = self._ssh.get_transport() if self._ssh is not None else None
            return bool(tr is not None and tr.is_active())
        except Exception:
            return False

    @staticmethod
    def _is_conn_error(exc):
        """channel close / 10054 / 超时 等连接级错误(可重连重试)."""
        import socket
        if isinstance(exc, (OSError, EOFError, TimeoutError, socket.timeout)):
            return True
        try:
            import paramiko
            return isinstance(exc, paramiko.SSHException)
        except Exception:
            return False

    def close(self):
        """关闭并销毁本次唯一的 SSH 会话(避免 dropbear 会话堆积)。"""
        client, self._ssh = self._ssh, None
        if client is None:
            return
        try:
            tr = client.get_transport()
            if tr is not None:
                tr.close()
                sock = getattr(tr, "sock", None)
                if sock is not None:
                    sock.close()
        except Exception:
            pass
        try:
            client.close()
        except Exception:
            pass

    def __del__(self):
        try:
            self.close()
        except Exception:
            pass

    def _exec_once(self, client, cmd, timeout):
        _i, out, err = client.exec_command(cmd, timeout=timeout)
        data = out.read()
        err_txt = err.read().decode("utf-8", "replace").strip()
        return data, err_txt

    def exec(self, cmd, timeout=40):
        client = self.connect()
        try:
            return self._exec_once(client, cmd, timeout)
        except Exception as e:
            # 断线重连一次: 读命令/把补丁写回等操作都可安全重试
            if not self._is_conn_error(e):
                raise
            self.log("[SSH] 连接已断开(%s), 重连后重试…" % e)
            self.close()
            return self._exec_once(self.connect(), cmd, timeout)

    def exec_text(self, cmd, timeout=40):
        data, err = self.exec(cmd, timeout)
        return data.decode("utf-8", "replace"), err

    def write_remote(self, path, text):
        """用 cat > path 写文本(机器人没有 SFTP)."""
        self.write_remote_bytes(path, str(text).encode("utf-8"))

    def _write_once(self, client, path, data):
        _i, out, err = client.exec_command("cat > %s" % path, timeout=20)
        out.channel.sendall(bytes(data))
        out.channel.shutdown_write()
        rc = out.channel.recv_exit_status()
        err_txt = err.read().decode("utf-8", "replace").strip()
        if rc != 0:
            raise BatterySimError("写入 %s 失败: %s" % (path, err_txt))

    def write_remote_bytes(self, path, data):
        """写二进制文件; 不依赖设备上的 xxd -r(老 projects 没有)."""
        client = self.connect()
        try:
            self._write_once(client, path, data)
            return
        except BatterySimError:
            raise
        except Exception as e:
            if not self._is_conn_error(e):
                raise
            self.log("[SSH] 写入时连接已断开(%s), 重连后重试…" % e)
            self.close()
        self._write_once(self.connect(), path, data)

    # ── 状态 ──
    def read_shm(self):
        text = ""
        err = ""
        for app_dir in APP_DIRS:
            cmd = ("cd %s && LD_LIBRARY_PATH=%s:%s/device_libs "
                   "./shm_operate -p %s -l 32"
                   % (app_dir, app_dir, app_dir, SHM_PATH))
            out, e = self.exec_text(cmd, timeout=15)
            if re.search(r"^[0-9a-f]{2} ", out, re.M):
                text, err = out, e
                break
            text = text or out
            err = e or err
        chunks = []
        for line in text.splitlines():
            if re.match(r"^[0-9a-f]{2} ", line):
                part = line.split("|")[0].strip()
                try:
                    chunks.append(bytes.fromhex(part))
                except ValueError:
                    pass
        if not chunks:
            raise BatterySimError("读取电池共享内存失败: %s" % (err or text[-200:]))
        raw = b"".join(chunks)
        if len(raw) < 20:
            raise BatterySimError("电池共享内存长度异常: %d" % len(raw))
        temp = struct.unpack("<b", raw[14:15])[0]
        ntc = struct.unpack("<H", raw[8:10])[0]
        return {"temp": temp, "ntc": ntc, "work_state": raw[1],
                "error_type": raw[19], "raw": raw}

    def is_charging(self):
        try:
            st = self.read_shm()
        except Exception:
            return None
        return st.get("work_state") in (1, 2)

    # ── 温度表定位 ──
    def _carrier_pid(self):
        text, _ = self.exec_text("pidof sensor_node_carrier")
        pid = text.strip().split()[0] if text.strip() else ""
        if not pid.isdigit():
            raise BatterySimError("找不到 sensor_node_carrier 进程")
        return pid

    def _heap_range(self, pid):
        text, _ = self.exec_text("cat /proc/%s/maps" % pid)
        for line in text.splitlines():
            if "[heap]" in line:
                start, end = line.split()[0].split("-")
                return int(start, 16), int(end, 16)
        raise BatterySimError("找不到 carrier 的 [heap]")

    def carrier_restart_budget(self):
        """carrier 还剩多少次自动拉起配额(autopack_manager.json)。

        ★ 有的进程(如 app_sweeper2)只有 5 次, 耗尽后就不再拉起; 但
          sensor_node_carrier 在当前三个项目里都是 2147483647(无限)。这里读
          实际配置, 配额太少时拒绝继续重启, 避免把设备搞成不再自动拉起。
        """
        for path in ("/tmp/approm/config/autopack_manager.json",
                     "/oem/bin/app/config/autopack_manager.json",
                     "/oem/bin/approm/config/autopack_manager.json",
                     "/data/bin/app/config/autopack_manager.json"):
            try:
                text, _ = self.exec_text("cat %s" % path)
                data = json.loads(text) if text.strip() else None
            except Exception:
                continue
            if not isinstance(data, dict):
                continue
            for item in data.get("property_set") or []:
                if not isinstance(item, dict):
                    continue
                if str(item.get("proc_name") or "") != \
                        "sensor_node_carrier":
                    continue
                try:
                    return int(item.get("crash_reboot_cnts_left"))
                except (TypeError, ValueError):
                    return None
        return None

    def _user_start_path(self):
        """找当前项目的 user_start.sh(空参数=先 kill 再完整启动)."""
        candidates = ["/tmp/approm/user_start.sh"]
        candidates += ["%s/user_start.sh" % d for d in APP_DIRS]
        for path in candidates:
            out, _ = self.exec_text("[ -f %s ] && echo %s" % (path, path))
            if out.strip() == path:
                return path
        return ""

    def _wait_carrier_up(self, old_pid, timeout=20):
        limit = time.time() + float(timeout)
        while time.time() < limit:
            try:
                pid = self._carrier_pid()
                if pid and pid != str(old_pid):
                    self.read_shm()
                    return True
            except Exception:
                pass
            time.sleep(0.5)
        return False

    def restart_stack(self):
        """重启 carrier: 优先只重启 carrier, 起不来再 user_start.sh 整栈拉起。

        ★ 当前三个项目 carrier 的 crash_reboot_cnts_left 都是 2147483647,
          只 kill carrier 最快、影响最小(用户 2026-12-09); 如果配额很小或
          carrier 没被拉起来, 才用 user_start.sh(先 kill.sh 再启动, 不消耗
          崩溃拉起次数)。
        """
        budget = self._check_restart_budget()
        if budget is None or budget >= 4:
            try:
                old = self._carrier_pid()
            except Exception:
                old = ""
            self.log("[重启] 只重启 sensor_node_carrier…")
            self.exec_text("killall sensor_node_carrier")
            if self._wait_carrier_up(old, timeout=25):
                self.log("[重启] carrier 已重新拉起")
                return True
            self.log("[重启] carrier 未自动拉起, 改用 user_start.sh")
        else:
            self.log("[重启] carrier 拉起配额不足(%s), 直接用 user_start.sh"
                     % budget)
        path = self._user_start_path()
        if path:
            self.log("[重启] 调用 %s 重启 app…" % path)
            self.exec_text(
                "nohup sh %s >/tmp/autotest_user_start.log 2>&1 &"
                % path, timeout=15)
            return True
        self.log("[重启] 未找到 user_start.sh, 无法继续重启")
        return False

    def restart_full_app(self):
        """用 user_start.sh 整栈重启, 清掉模拟期间留下的错误/异常状态.

        ★ 用户 2026-12-09: 10.71 只重启 carrier 后仍持续报错, 测试结束必须
          再跑一次 user_start.sh 让整套 app 重新初始化。
        """
        path = self._user_start_path()
        if not path:
            self.log("[恢复] 未找到 user_start.sh, 跳过整栈重启")
            return False
        self.log("[恢复] 调用 %s 重启整套 app, 清除错误状态…" % path)
        # setsid 让脚本脱离当前 SSH 会话; 只 nohup 在部分 dropbear 上仍会
        # 随 channel 关闭被杀, 导致“看起来调了 user_start.sh 但实际没重启”。
        self.exec_text(
            "setsid sh %s >/tmp/autotest_user_start.log 2>&1 </dev/null &"
            % path, timeout=15)
        return True

    def _check_restart_budget(self):
        budget = self.carrier_restart_budget()
        self.log("[准备] carrier 自动拉起配额: %s"
                 % ("未知" if budget is None else budget))
        return budget

    def _config_threshold_arrays(self):
        """读当前项目配置里的**所有**温度阈值数组(去重).

        ★ 10.71 的 carrier 配置里有多个 battery_temperature_line(不同模块/
          不同默认值), 温度表在堆里也有多份; 只认第一份会 patch 到不生效的
          副本。这里把所有数组都收集起来, 逐个在堆里找并全部打补丁。
        """
        last_err = ""
        for path in CONFIG_PATHS:
            text, err = self.exec_text("cat %s" % path)
            if not text.strip():
                last_err = err
                continue
            # 不同项目 key 后面可能还有 labels/specs 等字段, 不能要求紧挨 value
            matches = re.findall(
                r'"battery_temperature_line\[\d+\]"[\s\S]{0,600}?'
                r'"value"\s*:\s*\[([^\]]*)\]', text)
            if not matches:
                matches = re.findall(
                    r'battery_temperature[^"]*"[\s\S]{0,600}?'
                    r'"value"\s*:\s*\[([^\]]*)\]', text)
            arrays = []
            for raw in matches:
                arr = [int(x) for x in split_texts(raw)]
                if arr and arr not in arrays:
                    arrays.append(arr)
            if arrays:
                self._cfg_path = path
                return arrays, text
            last_err = "配置里找不到 battery_temperature_line"
        raise BatterySimError(last_err or "读取 sensor_node_carrier 配置失败")

    def _config_thresholds(self):
        arrays, text = self._config_threshold_arrays()
        return arrays[0], text

    @staticmethod
    def _find_table_offset(data, thresholds):
        """按阈值序列定位温度表; 温度列用通配, 不依赖固件默认温度值.

        每组 4 字节 = ADC 阈值(int16) + 温度(int16), 所以阈值在 +0/+4/+8…
        的位置; 只校验阈值, 项目温度列不同也能找到。
        """
        th = [int(x) for x in thresholds if str(x).strip()]
        if not th:
            return -1
        first = struct.pack("<h", th[0])
        pos = 0
        while True:
            idx = data.find(first, pos)
            if idx < 0:
                return -1
            ok = True
            for k, val in enumerate(th[1:], 1):
                off = idx + k * 4
                if off + 2 > len(data):
                    ok = False
                    break
                if struct.unpack("<h", data[off:off + 2])[0] != val:
                    ok = False
                    break
            if ok:
                return idx
            pos = idx + 1

    def _table_pattern(self, thresholds):
        """测试/旧逻辑用: 按默认温度列拼 72 字节模式."""
        th = list(thresholds) + [-1] * (18 - len(thresholds))
        return b"".join(struct.pack("<hh", int(t), int(tmp))
                        for t, tmp in zip(th, DEFAULT_TEMPS))

    def find_table(self, force=False):
        """定位 carrier 进程里的温度表; 缓存 (pid 变化自动重找)."""
        pid = self._carrier_pid()
        if (not force and self._table
                and str(self._table.get("pid")) == pid):
            return self._table
        start, end = self._heap_range(pid)
        size = end - start
        self.log("[温度表] 扫描 carrier 堆 (%d KB)…" % (size // 1024))
        # ★ 老项目(10.71)的 BusyBox dd 没有 count_bytes, 只用 skip_bytes;
        #   count 按 4K 块向上取整, 读多了在本地截掉。
        blocks = (size + 4095) // 4096
        cmd = ("rm -f %s; dd if=/proc/%s/mem of=%s bs=4096 "
               "iflag=skip_bytes skip=%d count=%d 2>/dev/null"
               % (HEAP_DUMP, pid, HEAP_DUMP, start, blocks))
        self.exec(cmd, timeout=60)
        data, err = self.exec("cat %s" % HEAP_DUMP, timeout=30)
        if not data:
            raise BatterySimError("导出 carrier 堆失败: %s" % err)
        data = data[:size]
        arrays, cfg_text = self._config_threshold_arrays()
        # 只校验阈值序列(每组 4 字节), 不依赖项目的默认温度列。
        # ★ 不同项目/模块会在堆里留多份温度表(10.71: 第一组 7 份 + 第二组
        #   3 份), 无法确定哪份是 live 的, 所以全部打补丁、恢复时全部写回。
        copies = []
        for thresholds in arrays:
            pos = 0
            while True:
                off = self._find_table_offset(data[pos:], thresholds)
                if off < 0:
                    break
                off += pos
                copies.append({
                    "addr": start + off,
                    "thresholds": thresholds,
                    "orig_pairs": [data[off + i * 4 + 2:off + i * 4 + 8]
                                   for i in range(17)],
                })
                pos = off + 1
        if not copies:
            raise BatterySimError("carrier 堆里没找到电池温度表(阈值序列不匹配)")
        self._table = {"pid": pid, "addr": copies[0]["addr"],
                       "copies": copies,
                       "thresholds": arrays[0],
                       "segments": list(DEFAULT_TEMPS),
                       "cfg_text": cfg_text, "cfg_path": self._cfg_path}
        self.log("[温度表] 已定位 pid=%s, %d 份副本 @0x%x"
                 % (pid, len(copies), copies[0]["addr"]))
        return self._table

    def _patch_bytes(self, pid, addr, data):
        # 二进制补丁文件直接从 PC 写过去, 不依赖设备上的 xxd -r(10.71 没有);
        # dd 用 bs=1 + seek(块号) 兼容老 BusyBox(没有 oflag=seek_bytes)。
        self.write_remote_bytes(PATCH_FILE, data)
        cmd = ("dd if=%s of=/proc/%s/mem bs=1 count=%d "
               "seek=%d conv=notrunc 2>/dev/null"
               % (PATCH_FILE, pid, len(data), addr))
        self.exec(cmd, timeout=20)

    def _pair_for_ntc(self, ntc, thresholds):
        th = list(thresholds) + [-1] * (18 - len(thresholds))
        if ntc < th[0]:
            return 0              # 低于首阈值: 固件直接返回 120°C
        for i in range(len(th) - 2):
            if th[i] <= ntc < th[i + 1]:
                return i
        return len(th) - 2

    def apply_memory(self, target_temp):
        """把当前 NTC 所在温度段的两端都改成目标温度; 返回实际温度."""
        table = self.find_table()
        shm = self.read_shm()
        patches = []
        # ★ 先置位并逐条落标记: 中途 SSH 断线时, 已打过的补丁也能被恢复,
        #   不能等全部打完才记(2026-12-09 审核)。
        self._used_memory = True
        table["last_patches"] = patches
        self._write_marker({"method": "memory", "pid": table["pid"],
                            "patches": patches})
        for copy in table.get("copies") or []:
            th = copy["thresholds"]
            i = self._pair_for_ntc(shm["ntc"], th)
            th_next = th[i + 1] if i + 1 < len(th) else -1
            patch = struct.pack("<hhh", int(target_temp), int(th_next),
                                int(target_temp))
            addr = int(copy["addr"]) + i * 4 + 2
            orig = copy["orig_pairs"][i]
            self._patch_bytes(table["pid"], addr, patch)
            patches.append({"addr": addr, "orig": orig.hex()})
            table["last_patches"] = patches
            self._write_marker({"method": "memory", "pid": table["pid"],
                                "patches": patches})
        limit = time.time() + 8
        while time.time() < limit:
            st = self.read_shm()
            if abs(int(st["temp"]) - int(target_temp)) <= 1:
                self.log("[温度表] carrier 温度已变为 %d°C" % st["temp"])
                return st["temp"]
            time.sleep(0.3)
        raise BatterySimError("温度写入后未生效(当前 %s°C)" % self.read_shm().get("temp"))

    def restore_memory(self):
        table = self._table or {}
        marker = self._read_marker()
        patches = []
        if marker and marker.get("method") == "memory":
            pid = str(marker.get("pid") or "")
            patches = list(marker.get("patches") or [])
            if not patches and marker.get("addr"):
                patches = [{"addr": marker.get("addr"),
                            "orig": marker.get("orig")}]
        elif table.get("last_patches"):
            pid = str(table.get("pid") or "")
            patches = table["last_patches"]
        else:
            self._clear_marker()
            return
        if not pid or not patches:
            self._clear_marker()
            return
        # 进程已经重启 -> 补丁随进程消失, 直接清标记
        if self._carrier_pid() != pid:
            self._clear_marker()
            self.log("[恢复] carrier 已重启, 内存补丁已自然失效")
            return
        for item in patches:
            try:
                addr = int(item.get("addr") or 0)
                orig = bytes.fromhex(str(item.get("orig") or ""))
                if addr and len(orig) == 6:
                    self._patch_bytes(pid, addr, orig)
            except Exception as e:
                self.log("[恢复] 写回 0x%x 失败: %s"
                         % (int(item.get("addr") or 0), e))
        self._clear_marker()
        self.log("[恢复] 已写回原始温度表(%d 处)" % len(patches))

    # ── 配置法兜底 ──
    def _target_pair(self, target):
        best = None
        for i in range(1, len(DEFAULT_TEMPS)):
            avg = (DEFAULT_TEMPS[i - 1] + DEFAULT_TEMPS[i]) / 2.0
            score = abs(avg - float(target))
            if best is None or score < best[0]:
                best = (score, i)
        return best[1]

    @staticmethod
    def _thresholds_for_target(target, ntc, count=17):
        """构造一组让当前 NTC 稳定落在目标温度附近的阈值。

        固件只用阈值列、温度列固定；做法是把 NTC 放在目标温度所在段的
        “靠目标端点”的位置，并把该段拉得很宽，NTC 小幅抖动时插值变化很小。
        """
        target = max(min(float(target), float(DEFAULT_TEMPS[0])),
                     float(DEFAULT_TEMPS[-2]))
        count = max(2, int(count))
        limit_i = min(count, len(DEFAULT_TEMPS)) - 1
        exact = next((i for i in range(limit_i)
                      if DEFAULT_TEMPS[i] == int(round(target))), None)
        if exact is not None:
            # 目标正好是某个温度点: 用“以它为高温端点”的那一段, NTC 落在
            # 端点附近, 四舍五入后就是目标值(80→80, -30→-30).
            idx = exact
            a, b = DEFAULT_TEMPS[idx], DEFAULT_TEMPS[idx + 1]
            frac = 0.04
        else:
            for i in range(limit_i):
                hi, lo = DEFAULT_TEMPS[i], DEFAULT_TEMPS[i + 1]
                if lo <= target <= hi:
                    a, b, idx = hi, lo, i
                    break
            else:
                idx = limit_i
                a = b = DEFAULT_TEMPS[idx]
            if a == b:
                frac = 0.5
            elif abs(target - b) < 1e-9:
                frac = 0.95
            elif abs(target - a) < 1e-9:
                frac = 0.04
            else:
                frac = (a - target) / float(a - b)
        # 留出边界余量, 避免 NTC 抖动越过段边界导致跳变
        frac = max(0.002, min(0.95, frac))
        idx = min(idx, count - 2)
        # 最低温端点 -40 只能用倒数第二段; 让 NTC 落中间, 避免抖动越过
        # 最后阈值后固件返回 20°C。
        if idx == count - 2 and abs(target - b) < 1e-9:
            frac = 0.5
        # ★ 阈值不能写 0: 10.71 的配置解析会把 0 当无效值, 整张表按默认值
        #   处理, 温度完全不变。用当前 NTC 的一半作为安全下沿。
        baseline = max(1, int(ntc) // 2)
        upper = max(int(ntc) + 100,
                    int(round(baseline + (ntc - baseline) / frac)))
        arr = [baseline] * count
        arr[idx + 1] = upper
        for j in range(idx + 2, count):
            arr[j] = upper + 1000
        return arr

    @staticmethod
    def _calc_temp(ntc, thresholds, temps=DEFAULT_TEMPS):
        """按 BatteryTempcal 的规则估算新阈值表会算出的温度."""
        th = list(thresholds) + [-1] * max(0, len(temps) - len(thresholds))
        if ntc < th[0]:
            return 120
        for i in range(len(th) - 1):
            if th[i] <= ntc < th[i + 1]:
                lo, hi = temps[i], temps[i + 1]
                if th[i + 1] == th[i]:
                    return lo
                return lo + (ntc - th[i]) * (hi - lo) / (th[i + 1] - th[i])
        return 20

    def apply_config(self, target_temp):
        """配置法: 让当前 NTC 落入目标温度段, 重启 carrier 生效."""
        thresholds, text = self._config_thresholds()
        shm = self.read_shm()
        ntc = int(shm["ntc"])
        count = max(2, len(thresholds))
        # ★ 阈值不能让 NTC 贴着段边界: 抖动时会跳到相邻段/直接返回 120.
        #   这里按目标温度反算一个很宽的段, 让 NTC 落点稳定。
        new_arr = self._thresholds_for_target(target_temp, ntc, count)
        repl = ",".join(str(int(v)) for v in new_arr)
        pat = re.compile(
            r'("battery_temperature_line\[\d+\]"[\s\S]{0,600}?'
            r'"value"\s*:\s*\[)([^\]]*)(\])')
        # 不同项目同一文件里有多组 battery_temperature_line, 全部替换
        new_text, n = pat.subn(lambda m: m.group(1) + repl + m.group(3),
                               text, count=0)
        if n < 1:
            raise BatterySimError("配置温度表替换失败")
        json.loads(new_text)
        self._cfg_backup = text
        self.write_remote(CFG_BAK_PATH, text)
        self.write_remote(self._cfg_path, new_text)
        self._write_marker({"method": "config", "backup": CFG_BAK_PATH,
                            "path": self._cfg_path})
        expect = self._calc_temp(ntc, new_arr)
        self.log("[配置法] 已写入临时温度表, 预计 %d°C, 重启 app…"
                 % int(round(expect)))
        self.restart_stack()
        limit = time.time() + 70
        while time.time() < limit:
            try:
                st = self.read_shm()
                if abs(int(st["temp"]) - expect) <= 6:
                    self.log("[配置法] 温度已变为 %d°C" % st["temp"])
                    return st["temp"]
            except Exception:
                pass
            time.sleep(0.5)
        raise BatterySimError("配置法写入后温度未生效")

    def restore_config(self):
        marker = self._read_marker()
        path = self._cfg_path
        if not (marker and marker.get("method") == "config"):
            # 没有标记也按本地备份尝试一次(进程内兜底)
            if not self._cfg_backup:
                return
            text = self._cfg_backup
        else:
            path = str(marker.get("path") or path or CONFIG_PATH)
            bak, err = self.exec_text("cat %s" % CFG_BAK_PATH)
            text = bak
            if not text.strip():
                raise BatterySimError("配置备份读取失败: %s" % err)
        self.write_remote(path, text)
        self.restart_stack()
        # 等新 carrier 起来并回到常温, 不能写完就立刻读(读到的是旧进程值)
        limit = time.time() + 70
        while time.time() < limit:
            try:
                st = self.read_shm()
                if 5 <= int(st["temp"]) <= 45:
                    self.log("[恢复] 已还原 carrier 配置, 当前温度 %d°C"
                             % st["temp"])
                    break
            except Exception:
                pass
            time.sleep(0.5)
        self._cfg_backup = ""
        self._clear_marker()

    # ── 标记 ──
    def _write_marker(self, data):
        try:
            data = dict(data or {})
            data["ip"] = self.ip
            data["ts"] = time.strftime("%Y-%m-%d %H:%M:%S")
            self.write_remote(MARKER_PATH, json.dumps(data, ensure_ascii=False))
        except Exception as e:
            self.log("[恢复标记] 写入失败: %s" % e)

    def _read_marker(self):
        try:
            text, _ = self.exec_text("cat %s 2>/dev/null" % MARKER_PATH)
            data = json.loads(text) if text.strip() else {}
            return data if isinstance(data, dict) else {}
        except Exception:
            return {}

    def _clear_marker(self):
        try:
            self.exec_text("rm -f %s %s %s"
                           % (MARKER_PATH, HEAP_DUMP, PATCH_FILE))
        except Exception:
            pass

    def recover_stale(self):
        """上次异常退出留下的模拟状态, 连接/进页面时自动恢复."""
        marker = self._read_marker()
        if not marker:
            return False
        method = str(marker.get("method") or "")
        self.log("[恢复] 发现上次未恢复的模拟状态(%s), 正在恢复…" % method)
        if method == "config":
            self.restore_config()
        else:
            self.restore_memory()
        return True


# ── 触发编排(页面 QThread 调用) ──

def _sleep_stop(seconds, stop=None):
    """分段睡眠, 期间可被停止按钮打断(避免停止后还要干等)."""
    limit = time.time() + float(seconds)
    while time.time() < limit:
        if stop is not None and stop.is_set():
            raise BatterySimError("用户停止")
        time.sleep(min(0.2, max(0.0, limit - time.time())))


def on_dock(svc, sim):
    """是否在基站上: 充电/充满/洗拖布/烘干算(集尘不算, 用户 2026-12-09)."""
    try:
        ok = (svc.latest() or {}).get("ok") or {}
        status = str(ok.get("/CleanTask/CleanAppStatus") or "").strip()
        if status in DOCK_STATUSES:
            return True
    except Exception:
        pass
    try:
        return sim.read_shm().get("work_state") in (1, 2)
    except Exception:
        return False


#: 启动前检查的拒绝提示(用户 2026-12-09): battery_error_type 非 0 说明 MCU
#: 侧已有电池故障(10.71 实测为 error_battery_disconnect); Linux 重启不会复位
#: MCU，必须先断电重新上电，否则模拟结果会被硬件故障污染。
FAULT_STATE_HINT = (
    "设备当前已处于电池故障状态（battery_error_type=%d，work_state=%d），"
    "常见为电池断开/通信异常；Linux 重启不会复位 MCU，"
    "请先断开电池重新上电，确认 battery_error_type 恢复 0 后再测试。")

#: 设备就绪探测(用户 2026-12-09): SSH/carrier/APOS 状态都可用才允许开始,
#: 避免 app 栈还在初始化时扫描堆被设备断开连接。
READY_TIMEOUT = 120.0
READY_INTERVAL = 2.0
READY_SETTLE = 0.5


def _probe_ready(sim, svc):
    """探测一次设备是否就绪; 就绪返回 shm, 否则返回 None."""
    try:
        shm = sim.read_shm()
    except Exception:
        return None
    pid_fn = getattr(sim, "_carrier_pid", None)
    if callable(pid_fn):
        try:
            if not pid_fn():
                return None
        except Exception:
            return None
    try:
        snap = svc.latest() or {}
        status = str((snap.get("ok") or {}).get(
            "/CleanTask/CleanAppStatus") or "")
        # 快照时间戳太旧 = app 栈还在重启/断流, 不算就绪(没有 ts 的测试替身不拦)
        ts = float(snap.get("ts") or 0)
    except Exception:
        return None
    if not status:
        return None
    if ts and time.time() - ts > 10.0:
        return None
    return shm


def wait_ready(sim, svc, log_fn=None, stop=None, timeout=READY_TIMEOUT):
    """等 SSH + carrier + APOS 应用状态连续两次可用; 超时抛 BatterySimError."""
    def say(msg):
        try:
            (log_fn or (lambda _m: None))(msg)
        except Exception:
            pass

    limit = time.time() + float(timeout)
    first_ok = False
    while time.time() < limit:
        if stop is not None and stop.is_set():
            raise BatterySimError("用户停止")
        shm = _probe_ready(sim, svc)
        if shm is not None:
            if first_ok:
                return shm
            # 连续探测两次, 避免刚好撞上 carrier/app 重启的瞬间
            first_ok = True
            time.sleep(max(0.0, READY_SETTLE))
            continue
        if not first_ok:
            say("[准备] 等待设备就绪（SSH/carrier/app 启动中）…")
        first_ok = False
        time.sleep(max(0.0, READY_INTERVAL))
    raise BatterySimError(
        "等待设备就绪超时（SSH/carrier/app 状态未就绪），请稍后重试")


def precheck_fault(sim):
    """启动前检查电池错误态; 返回拒绝原因, 正常返回空串。

    读不到 shm 时不拦截(避免 SSH 抖动误判), 交给后续流程报错。
    """
    try:
        shm = sim.read_shm() or {}
    except Exception:
        return ""
    try:
        error_type = int(shm.get("error_type") or 0)
    except (TypeError, ValueError):
        return ""
    if error_type == 0:
        return ""
    try:
        work_state = int(shm.get("work_state") or 0)
    except (TypeError, ValueError):
        work_state = 0
    return FAULT_STATE_HINT % (error_type, work_state)


def actual_summary(actual, event="", expected=None):
    """失败原因只写实际值(不写期望, 用户 2026-12-09)."""
    from core.apos import faults
    beep = actual.get("beep") or "未捕获"
    led = faults.led_display(
        actual.get("led") or {},
        {event: expected} if expected and event else {}) or "未捕获"
    code = actual.get("code") or "—"
    return "语音 %s · 灯显 %s · 故障码 %s" % (beep, led, code)


def _wait_event(mcu, events, t0, timeout=10.0, stop=None):
    """等任意一个候选事件出现; 返回 (命中的 event, 解析结果, 日志行)。

    ★ 用户只设一个目标温度, 不预先区分高/低温; 由设备实际报哪个事件决定。
    """
    from core.apos import faults
    if isinstance(events, str):
        events = [events]
    events = [str(e) for e in events or [] if str(e)]
    if not events:
        return "", {}, []

    def _scan(lines):
        for ev in events:
            res = faults.parse_verification(lines, ev)
            if (res.get("matched") or res.get("beep")
                    or res.get("led") or res.get("code")):
                return ev, res
        return "", None

    limit = time.time() + float(timeout)
    matched_event = ""
    matched_at = None
    while time.time() < limit:
        if stop is not None and stop.is_set():
            break
        try:
            lines = mcu.log_since(t0) if mcu is not None else []
        except Exception:
            lines = []
        ev, res = _scan(lines)
        if res is not None:
            matched_event = ev
            # ★ 事件名可能先到, 语音/LED/故障码要晚 3~6 秒(用户 2026-12-09):
            #   不要一看到 matched 就返回, 再等一段补齐 beep/MusicPlay/灯显。
            if (res.get("beep") or res.get("led") or res.get("code")
                    or matched_at is None):
                matched_at = matched_at or time.time()
            if (res.get("beep") or res.get("led") or res.get("code")
                    or time.time() - matched_at >= 6.0):
                return ev, res, lines
        time.sleep(0.5)
    try:
        lines = mcu.log_since(t0) if mcu is not None else []
    except Exception:
        lines = []
    ev = matched_event or events[0]
    return ev, faults.parse_verification(lines, ev), lines


def run_scenario(sim, svc, mcu, scenario, log_fn=None, stop=None,
                 force_config=False, hold_s=60):
    """执行一条电池保护真实故障; 返回 {ok, actual, expected, reason, method}。

    ★ 无论成功/失败/停止, 都会恢复温度表/配置。
    """
    logf = log_fn or (lambda _m: None)

    def say(msg):
        try:
            logf(msg)
        except Exception:
            pass

    events = [str(x) for x in (scenario.get("events")
                               or [scenario.get("event")]) if str(x)]
    event = events[0] if events else ""
    target = int(scenario["target_temp"])
    requires_dock = bool(scenario.get("requires_dock"))
    method = ""
    result = {"ok": False, "actual": {}, "expected": {}, "reason": "",
              "method": ""}
    was_docked = False
    # ★ 先等设备就绪, 再做故障检查(用户 2026-12-09): app 栈未起完就扫堆会被
    #   设备断开连接, 后续配置法兜底也会一起失败。
    try:
        wait_ready(sim, svc, say, stop=stop)
    except BatterySimError as e:
        say("[拒绝] %s" % e)
        result.update(reason=str(e), event=event,
                      label=scenario.get("name") or event)
        return result
    # ★ 启动前检查: 设备已有电池故障时直接拒绝, 不做任何恢复/重启(用户 2026-12-09)
    blocked = precheck_fault(sim)
    if blocked:
        say("[拒绝] %s" % blocked)
        result.update(reason=blocked, event=event,
                      label=scenario.get("name") or event)
        return result
    try:
        sim.recover_stale()
        shm = sim.read_shm()
        say("[准备] 当前电池温度 %d°C, NTC=%d, work_state=%d"
            % (shm["temp"], shm["ntc"], shm["work_state"]))
        was_docked = on_dock(svc, sim)
        if requires_dock:
            if not was_docked:
                say("[准备] 机器不在基站, 自动下发回充…")
                try:
                    svc.start_find_charger()
                except Exception as e:
                    say("[准备] 回充指令失败: %s" % e)
                limit = time.time() + 180
                while time.time() < limit:
                    if stop is not None and stop.is_set():
                        raise BatterySimError("用户停止")
                    if on_dock(svc, sim):
                        was_docked = True
                        break
                    time.sleep(2.0)
                if not was_docked:
                    raise BatterySimError(
                        "自动回充超时，请人工放回基站后重试")
                # ★ 刚回基站不要立刻改温度: 等 3 秒让充电状态稳定(用户 2026-12-09)
                say("[准备] 已回到基站, 等待 3 秒再修改温度…")
                _sleep_stop(3.0, stop)
        else:
            from core.apos.test_runtime import set_sweep_only
            set_sweep_only(svc, say)
            if was_docked:
                # 在桩: 先下桩, 暂停后改温度, 再继续清扫
                say("[准备] 机器在充电座, 下发全局清扫让它自动下桩…")
                svc.start_total_clean()
                limit = time.time() + 90
                while time.time() < limit:
                    if stop is not None and stop.is_set():
                        raise BatterySimError("用户停止")
                    time.sleep(1.0)
                    if not on_dock(svc, sim):
                        break
                else:
                    raise BatterySimError("等待自动下桩超时")
                say("[准备] 已下桩")
                if stop is not None and stop.is_set():
                    raise BatterySimError("用户停止")
                # ★ 下发清扫后不要马上暂停: 至少间隔 5 秒再暂停(用户 2026-12-09)
                say("[准备] 等待 5 秒后再暂停清扫…")
                _sleep_stop(5.0, stop)
                say("[准备] 暂停清扫…")
                try:
                    svc.post_event("/event/task_manager",
                                   "pause_clean_task", {})
                except Exception as e:
                    say("[准备] 暂停指令失败: %s" % e)
                time.sleep(1.0)
            else:
                # 不在桩: 不用回基站/下桩, 改完温度直接启动清扫(用户 2026-12-09)
                say("[准备] 当前不在基站, 改温度后直接启动清扫")
        if stop is not None and stop.is_set():
            raise BatterySimError("用户停止")
        t0 = time.time()
        if force_config:
            sim.apply_config(target)
            method = "配置表"
        else:
            try:
                sim.apply_memory(target)
                method = "内存表"
            except Exception as mem_err:
                say("[兜底] 内存表法失败(%s), 改用配置法…" % mem_err)
                sim.apply_config(target)
                method = "配置表"
        result["method"] = method
        if stop is not None and stop.is_set():
            raise BatterySimError("用户停止")
        if not requires_dock:
            # ★ 改温后统一重新启动清扫: 配置法会重启 carrier、暂停态也可能
            #   收不到 continue_clean; start_total_clean 最可靠(用户 2026-12-09)。
            say("[执行] 改温完成, 重新启动清扫等待上报…")
            try:
                svc.start_total_clean()
            except Exception as e:
                say("[执行] 启动清扫失败: %s" % e)
        # 放电场景: 启动/继续清扫后先等状态真正进入清扫, 再给检查器/启动检查
        # 更长的窗口(10.63 启动后要经历离桩/重定位, 12 秒不够)
        if not requires_dock:
            limit = time.time() + 10
            while time.time() < limit:
                try:
                    st = str(((svc.latest() or {}).get("ok") or {}).get(
                        "/CleanTask/CleanAppStatus") or "")
                    if "clean" in st or "base_station" in st:
                        break
                except Exception:
                    pass
                time.sleep(0.5)
        fired, actual, lines = _wait_event(
            mcu, events, t0, timeout=max(30, int(hold_s)), stop=stop)
        from core.apos import faults
        event = fired or event
        expected = faults.load_cached_robot_event_config().get(event) or {}
        cmp = faults.compare(actual, {event: expected}, event) if expected \
            else {"ok": None, "problems": []}
        # 没有期望配置时, 只要设备真的上报了语音/灯显/故障码就算捕获成功
        if expected:
            ok = bool(cmp.get("ok"))
        else:
            # 没有期望配置时, 日志里捕获到事件本身也算成功(可能没有语音)
            ok = bool(actual.get("matched") or actual.get("beep")
                      or actual.get("led") or actual.get("code"))
        result.update(actual=actual, expected=expected, ok=ok,
                      event=event, label=scenario.get("name") or event,
                      reason="" if ok else actual_summary(
                          actual, event, expected))
        if actual.get("beep") or actual.get("led") or actual.get("code"):
            say("[结果] 语音 %s · 灯显 %s · 故障码 %s"
                % (actual.get("beep") or "—",
                   faults.led_display(actual.get("led") or {}, {event: expected}),
                   actual.get("code") or "—"))
        else:
            result["reason"] = result["reason"] or "未捕获到事件上报"
    except Exception as e:
        result["reason"] = str(e)
        say("[失败] %s" % e)
    finally:
        # ★ 先停清扫/找桩, 再做耗时的温度恢复和 app 重启(用户 2026-12-09):
        #   否则点停止后机器还会继续清扫一分多钟, 看起来像"没停"。
        try:
            svc.stop_clean()
        except Exception as e:
            say("[恢复] 停止清扫失败: %s" % e)
        try:
            if sim._used_memory:
                sim.restore_memory()
        except Exception as e:
            say("[恢复失败] 内存表恢复: %s" % e)
            result["reason"] = (result["reason"] + "；恢复失败: %s" % e).strip("；")
        try:
            sim.restore_config()
        except Exception as e:
            say("[恢复失败] 配置恢复: %s" % e)
            result["reason"] = (result["reason"] + "；恢复失败: %s" % e).strip("；")
        # 先清 MCU 故障状态, 再做整栈重启; 只恢复温度不会清掉已锁存的错误。
        try:
            svc.clear_faults()
        except Exception as e:
            say("[恢复] 清除故障状态失败: %s" % e)
        # ★ 测试结束统一再跑 user_start.sh: 只重启 carrier 时, app 里的
        #   电池错误状态可能一直保留(10.71 实测), 整栈重启才能清干净。
        try:
            sim.restart_full_app()
        except Exception as e:
            say("[恢复] user_start.sh 调用失败: %s" % e)
        # ★ 结束后不再发回充指令(用户 2026-12-09): user_start.sh 会重启整套
        #   app, 清扫/回充状态自然被清掉, 多发一次回充反而和重启抢状态。
    return result
