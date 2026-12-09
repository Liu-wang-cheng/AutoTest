# -*- coding: utf-8 -*-
"""回充测试: 地图生命周期 + 30 点位执行器。

用户流程(2026-12-03 真机确认):
  · 点位 = 5 个方向角 × 2 个距离 × 3 个机器人朝向(左/前/右), 共 30 个;
  · 每个点位: 恢复专用图 → 小区域划区清扫到点 → 暂停 → 删图 →
    start_find_charger → 等进入充电/集尘/烘干/洗拖布等成功状态;
    回充只记录耗时, 不设用户可调超时(故障记录后继续回充);
  · 全程记录红外 8 路、前撞 4 路触发方向/次数、用时;
  · 无论上一点成功/失败, 下一点导航前都恢复测试开始时那张地图;
  · 测试结束生成 result.json + Excel 报告。

这里只依赖 APOS 推送 + 7809 调试流; 导航用已验证的 move_target 事件。
"""
import hashlib
import json
import math
from collections import deque
from decimal import Decimal, ROUND_CEILING
import os
import threading
import time
from datetime import datetime

from core.apos.map_data import (active_map_id_raw, invalidate_shared_map,
                                maps_info, maps_info_path, read_active_map)
from core.apos.faults import event_name, fault_events_in_lines
from core.area_clean_nav import navigate_area_clean, parse_nav_pose
from core.apos.service import ParamService
from core.apos.status import (SUCCESS_STATUSES, is_success,
                              status_label)
from core.apos.test_runtime import (close_test_io, keepalive, open_test_io,
                                    set_sweep_only)
from core.charge_guard import (battery_pct, is_low_battery_recharge,
                               wait_charge_to, wait_ready_before_test)
from core.driver import BASE_DIR, REPORT_SUBDIRS, unique_path
from core.logger import get_logger
from core.relocation import (_forbid_areas,
                             _grid_free, _grid_world_mm, _in_forbid, _load_map,
                             _pack_full_bkmap, _save_current_map, _ssh_close,
                             _ssh_get, _stop_clean_idle,
                             _wait_idle)

ANGLES = (0, 45, 90, 135, 180)
DISTS = (1.0, 2.0)
#: (名称, 相对"前=背对基站"的偏航角)
ORIENTS = (("左", 90.0), ("前", 0.0), ("右", -90.0))
TIMEOUT_REASON = "回充超时"


class _UserStopped(Exception):
    """用户停止(用于开测前等待充电期间提前退出)."""

IR_DATA_PATHS = (
    "/IrRecvLeft/Data",
    "/IrRecvFrontLeft/Data",
    "/IrRecvFrontRight/Data",
    "/IrRecvRight/Data",
    "/IrRecvBackLeft/Data",
    "/IrRecvBackRight/Data",
    "/IrRecvLeftTwo/Data",
    "/IrRecvRightTwo/Data",
)
COLLI_PATHS = (
    ("左", "/KeyColliLeft/WorkState"),
    ("右", "/KeyColliRight/WorkState"),
    ("左前", "/KeyColliFrontLeft/WorkState"),
    ("右前", "/KeyColliFrontRight/WorkState"),
)

#: 所有点位统一前伸 10cm(用户 2026-12-07); 0°/180° 也一样
WALL_POINT_MARGIN_M = 0.10
#: 1m/2m 点位额外前伸 10cm: 补偿划区清扫到达判定偏差(用户 2026-12-07)
LONG_DIST_MARGIN_M = 0.10
#: 除「等待到达区域」外的操作步骤间隔(s): 避免指令下发过快
STEP_GAP_S = 3.0
#: 回充指令下发重试: 上传流重建期间 start_find_charger 会返回 False,
#: 不能一次失败就把本点判失败(用户 2026-12-07 要求)
RECHARGE_SEND_RETRIES = 3
#: 回充指令重试间隔(s): 覆盖 APOS 会话释放/上传流重建窗口
RECHARGE_SEND_RETRY_GAP_S = 10.0
#: 到达点位后的遥控转向.
#: 2026-12-08 诊断结论:
#:   · APOS 的 `/Carrier/CarrierSpeed` 会被改成一段段 500ms 的
#:     `/event/task_manager change_speed`, 所以原“按误差算时长”永远转不够;
#:   · 直接 post change_speed(duration=2000, speed_w=600) 实测转 66.2°
#:     (理论 68.8°), 底盘按整段时长执行, 角速度约 0.57 rad/s;
#:   · GetSlamPose 的 Phi 在纯原地旋转时不实时刷新(约 20° 一跳), 不能做
#:     高频闭环, 因此按“角度→时长”开环分块旋转, 位姿刷新时再校正。
REMOTE_TURN_W_MRAD_S = 600
#: 实测 600mrad/s 的等效角速度(rad/s): 66.2°/2s ≈ 0.578, 取 0.57
REMOTE_TURN_RATE_RAD_S = 0.57
#: 单块最大转角(90°), 超过则分块, 避免一次长命令误差累积
REMOTE_TURN_MAX_CHUNK_RAD = math.radians(90.0)
REMOTE_TURN_MIN_MS = 200
REMOTE_TURN_SETTLE_S = 1.0
REMOTE_TURN_MAX_CHUNKS = 5
REMOTE_TURN_TOL_RAD = math.radians(8.0)
REMOTE_TURN_TIMEOUT_S = 30.0
#: 回充失败事件(7809 调试流): 命中即判本点回充失败
RECHARGE_FAIL_EVENTS = (
    "infrared_guidance_back_charger_fail",
    "clean_not_find_single_back_charger_fail",
    "back_charger_fail", "back_charger_lost_pose", "charger_slow_err",
)


def _recharge_fail_event(line):
    low = str(line or "").lower()
    for ev in RECHARGE_FAIL_EVENTS:
        if ev in low:
            return ev
    return ""


#: 回充只记录耗时, 不设用户可调超时; 这里的 20 分钟仅为防止无限挂起
#: 的安全上限(与机器人自身回充配置量级一致)
RECHARGE_MAX_S = 1200.0

log = get_logger()

#: 回充专用图备份 —— 放在地图库之外, 删当前图时不会被一起清掉
DEDICATED_DIR = "/userdata/autotest"
DEDICATED_BKMP = DEDICATED_DIR + "/recharge_dedicated.bkmap"
DEDICATED_BAK = DEDICATED_BKMP + ".bak"
#: 随工具携带的默认专用图(10.21 导出, map_id=1796282026);
#: 目标机没有专用图时先上传这张, 上传失败才回退到从当前地图导出/建图。
DEDICATED_ASSET = os.path.join(BASE_DIR, "assets", "recharge",
                               "recharge_dedicated.bkmap")
#: 建图的就绪状态: 必须真正进入充电/充满/烘干, base_station 只是过渡态
BASE_STATUSES = frozenset({
    "work_status_charging", "work_status_full_charging",
    "work_status_dry_mop",
})
#: 已经在基站的其它状态(集尘/洗拖布/基站过渡) —— 只等待, 不重复发回充
ON_BASE_STATUSES = SUCCESS_STATUSES | {"work_status_base_station"}
#: 探索建图允许的总时长(s)与"多久没进入建图状态就判失败"(s)
EXPLORE_TIMEOUT_S = 1200.0
EXPLORE_START_TIMEOUT_S = 30.0


# ── 地图生命周期 ────────────────────────────────────────────────
def saved_map_path(st, mapid):
    """地图在 maps_info 里注册的 bkmap 路径; 未保存返回 ""。"""
    if not mapid:
        return ""
    try:
        return maps_info_path(st, mapid) or ""
    except Exception:
        return ""


def ensure_map_saved(st, mcu, mapid, log, last_ts=None):
    """建图完成后: 未保存则手动保存, 保存后复查 maps_info。

    返回 bkmap 路径; 仍未保存成功返回 ""。
    """
    mapid = str(mapid or active_map_id_raw(st) or "")
    if not mapid:
        log("[地图] 读不到当前地图 ID, 无法检查保存状态")
        return ""
    path = saved_map_path(st, mapid)
    if path:
        log("[地图] 地图 %s 已保存: %s" % (mapid, path))
        return path
    log("[地图] 地图 %s 未保存, 手动保存…" % mapid)
    save_path, _ts = _save_current_map(
        st, mcu, mapid, time.time() if last_ts is None else last_ts, log)
    path = saved_map_path(st, mapid)
    if path:
        invalidate_shared_map()
        log("[地图] 保存完成: %s" % path)
        return path
    log("[地图] 保存后 maps_info 仍没有地图 %s(保存包 %s)" % (mapid, save_path))
    return ""


def restore_test_map(st, svc, mapid, bkmap, log, stopped=None, timeout=20.0):
    """把活动地图恢复成测试开始时那张图。

    已一致直接返回 True; 不一致时先停任务/终止回充, 再 upload_bkmap 加载,
    并校验 GetMapInfo.mapID 回到测试图。
    """
    cur = str(active_map_id_raw(st) or "")
    if cur == str(mapid):
        return True
    path = bkmap or saved_map_path(st, mapid)
    if not path:
        log("[地图] 找不到测试图 %s 的 bkmap, 无法恢复" % (mapid or "?"))
        return False
    log("[地图] 当前地图 %s ≠ 测试图 %s, 重新加载测试图…"
        % (cur or "?", mapid))
    flag = _stop_flag(stopped)
    _stop_clean_idle(st, svc, timeout, flag)
    if not _load_map(st, path, mapid, log):
        log("[地图] 加载测试图失败: %s" % path)
        return False
    invalidate_shared_map()
    _wait_idle(st, 10.0, flag)
    return True


def prepare_navigation(st, svc, mapid, bkmap, log, stopped=None):
    """每个点位开始导航前调用 —— 无论上一点回充成功还是失败。"""
    return restore_test_map(st, svc, mapid, bkmap, log, stopped)


# ── 回充专用图: 测试前建图 + 文件备份 + 每点恢复 ──────────────────
def _ssh_ok(ip, cmd, timeout=20):
    """执行一条 SSH 命令, 返回是否 exit 0; 连接坏了关闭缓存会话。"""
    client = _ssh_get(ip, timeout)
    if client is None:
        return False
    try:
        _in, out, err = client.exec_command(cmd, timeout=timeout)
        out.read()
        err.read()
        return out.channel.recv_exit_status() == 0
    except Exception:
        _ssh_close()
        return False


#: 测试前地图的独立备份目录(在 store 之外, 删 store 地图不会碰它)
ORIGINAL_MAP_DIR = "/userdata/autotest/original_map"


def backup_original_map(ip, mapid, log):
    """测试前把当前活动地图备份到独立目录, 返回备份路径(失败返回 "").

    测试会在每个点位回充前删当前/store 地图, 收尾必须能加载回
    测试前那张图(用户 2026-12-08)。
    """
    mapid = str(mapid or "").strip()
    if not ip or not mapid or mapid == "0":
        return ""
    dst = "%s/%s.bkmap" % (ORIGINAL_MAP_DIR, mapid)
    srcs = (
        "/userdata/store/maps/%s/map/%s.bkmap" % (mapid, mapid),
        "/userdata/store/maps/%s.bkmap" % mapid,
        "/userdata/autotest/maps_backup/%s.bkmap" % mapid,
        "/userdata/autotest/maps_backup/%s/map/%s.bkmap" % (mapid, mapid),
    )
    for src in srcs:
        cmd = ("mkdir -p %s && cp -f %s %s.tmp && "
               "tar -tzf %s.tmp 2>/dev/null | grep -q 'map.segmentmap' && "
               "mv %s.tmp %s"
               % (ORIGINAL_MAP_DIR, src, dst, dst, dst, dst))
        if _ssh_ok(ip, cmd):
            log("[准备] 已备份测试前地图: mapID=%s → %s" % (mapid, dst))
            return dst
    log("[准备] 测试前地图备份失败(源不可用): mapID=%s" % mapid)
    return ""


def restore_original_map(st, ip, mapid, bak_path, log):
    """收尾: 重新加载测试前备份的地图, 返回是否成功。"""
    mapid = str(mapid or "").strip()
    if not mapid:
        return False
    if not bak_path:
        bak_path = "%s/%s.bkmap" % (ORIGINAL_MAP_DIR, mapid)
    if not _ssh_ok(ip, "test -s %s" % bak_path):
        log("[收尾] 测试前地图备份不存在: %s" % bak_path)
        return False
    # 原图还完整在机器人上就不用重新上传
    cur = str(active_map_id_raw(st) or "")
    if cur == mapid and _ssh_ok(
            ip, "test -e /userdata/store/maps/%s/map/%s.bkmap || "
                "test -e /userdata/store/maps/%s.bkmap"
                % (mapid, mapid, mapid)):
        log("[收尾] 原地图仍在机器人上: mapID=%s" % mapid)
        return True
    for attempt in (1, 2):
        try:
            st.post_event("/event/map_manager", "upload_bkmap",
                          {"bkmap_path": bak_path})
        except Exception as e:
            log("[收尾] 恢复原地图上传失败: %s" % e)
            if attempt == 2:
                return False
        end = time.time() + 20
        while time.time() < end:
            mid = str(active_map_id_raw(st) or "")
            if mid and mid != "0":
                invalidate_shared_map()
                _wait_idle(st, 10.0, None)
                log("[收尾] 已加载回测试前地图: mapID=%s" % mid)
                return True
            _sleep(0.5, None)
        if attempt == 1:
            # 测试后 APOS 会话可能失联(已知问题): 重建一次再试
            log("[收尾] 原地图未生效, 重建上传流后重试…")
            try:
                st.restart()
                st.wait_ready(5.0)
            except Exception as e:
                log("[收尾] 重建上传流失败: %s" % e)
    log("[收尾] 恢复原地图超时: mapID=%s" % mapid)
    return False


def delete_stored_map(ip, mapid, log):
    """删除 store 里的当前地图(先备份到 /userdata/autotest/maps_backup).

    多地图管理器在回充时会从 store 自动选回旧图; 仅 /MapData/DeleteMap
    只卸载当前图, 不够。先尝试删文件, 失败只记日志。
    """
    mapid = str(mapid or "").strip()
    if not ip or not mapid or mapid == "0":
        return False
    client = _ssh_get(ip)
    if client is None:
        log("[地图] SSH 不可用, 跳过删除 store 地图")
        return False
    bak = "/userdata/autotest/maps_backup"
    cmd = ("mkdir -p %s; "
           "cp -f /userdata/store/maps/%s.bkmap %s/ 2>/dev/null; "
           "cp -a /userdata/store/maps/%s %s/ 2>/dev/null; "
           "rm -rf /userdata/store/maps/%s /userdata/store/maps/%s.bkmap; "
           "echo DELETED"
           % (bak, mapid, bak, mapid, bak, mapid, mapid))
    try:
        _i, out, _e = client.exec_command(cmd, timeout=20)
        text = out.read().decode("utf-8", "replace")
    except Exception as e:
        log("[地图] 删除 store 地图异常: %s" % e)
        return False
    if "DELETED" in text:
        log("[地图] 已删除 store 地图 %s(备份 %s)" % (mapid, bak))
        return True
    log("[地图] 删除 store 地图未确认: %s" % mapid)
    return False


def _delete_current_map(st, log, ip=""):
    """删除当前地图并等它生效。

    固件有时把 mapID 置为 "" / "0"(空图), 两者都算删除成功; 不能用
    relocation 里只认空串的版本, 否则回充测试会一直以为删除失败。

    ip 非空时同时删除 store 里的该地图(先备份): 只发 `/MapData/DeleteMap`
    只卸载当前图, 多地图管理器回充后会从 store 自动选回旧图
    (2026-12-07 实测)。
    """
    before = str(active_map_id_raw(st) or "")
    try:
        # 用 AP 上位机同款事件: /MapData/DeleteMap + {"JsonParam":"{}"}
        # (2026-12-07 7809 抓包确认)。旧的 /event/map_manager delete_map
        # 只卸载当前图, store 里剩下的图会被多地图管理器自动选回来。
        send = getattr(st, "send_binpack_event", None)
        if callable(send):
            send("/MapData/DeleteMap", {"JsonParam": "{}"})
        else:
            st.post_event("/event/map_manager", "delete_map", {})
    except Exception as e:
        log("[地图] 删除当前地图失败: %s" % e)
        return False
    for _ in range(12):
        time.sleep(0.5)
        mid = str(active_map_id_raw(st) or "")
        if mid in ("", "0") or (before and mid != before):
            log("[地图] 已删除当前地图")
            if ip and before:
                delete_stored_map(ip, before, log)
            return True
    log("[地图] 删除当前地图失败: mapID=%s" % (active_map_id_raw(st) or "?"))
    return False


def wait_base_status(st, timeout=600.0, stopped=None, log=None):
    """等机器人回到基站(充电/充满/集尘/烘干/洗拖布/基站)."""
    end = time.time() + max(0.0, float(timeout))
    while time.time() < end:
        if stopped is not None and stopped.is_set():
            return False
        s = _status_text(st)
        if s in BASE_STATUSES:
            if log:
                log("[建图] 机器人已在基站: %s" % (status_label(s) or s))
            return True
        if log and int(time.time()) % 15 == 0:
            log("[建图] 等待机器人回基站, 当前: %s" % (status_label(s) or s))
        if not _sleep(1, stopped):
            return False
    return False


def ensure_base_for_build(st, svc, log, stopped=None, timeout=600.0):
    """测试前确保机器人在基站; 不在就主动下发回充, 最多试两次."""
    if wait_base_status(st, timeout=5.0, stopped=stopped, log=log):
        return True
    for attempt in (1, 2):
        s = _status_text(st)
        if s in ON_BASE_STATUSES:
            # 已经在基站里, 但还在基站任务(集尘/洗拖布/过渡) —— 只等充电/烘干,
            # 不要重复下发回充; base_station 不是回充成功, 不能当就绪
            log("[建图] 机器人已在基站(%s), 等待进入充电/烘干…"
                % (status_label(s) or s))
        else:
            log("[建图] 机器人不在基站(%s), 下发回充(第 %d 次)…"
                % (status_label(s) or s or "未知", attempt))
            if "back_charge" not in s and "go_charge" not in s:
                _stop_clean_idle(st, svc, 20.0, _stop_flag(stopped))
                ok = False
                try:
                    ok = bool(svc is not None and svc.start_find_charger())
                except Exception:
                    ok = False
                if not ok:
                    try:
                        st.post_event("/event/task_manager",
                                      "start_find_charger", {})
                    except Exception:
                        pass
        if wait_base_status(st, timeout=timeout, stopped=stopped, log=log):
            log("[建图] 机器人已进入充电/烘干, 可以开始建图")
            return True
        if stopped is not None and stopped.is_set():
            return False
    return False


def wait_explore_map_done(st, timeout=EXPLORE_TIMEOUT_S, stopped=None,
                          log=None, on_explore_end=None):
    """等探索建图开始并结束(回到基站).

    建图完成不一定立刻充电, 有的固件先回 `base_station`; 两者都算完成。
    `on_explore_end(status)` 在**刚离开建图状态**时回调一次 —— 用于立刻
    保存新地图, 不能等回到充电, 否则固件可能已经切回旧图。
    """
    def _log(msg):
        if log:
            log(msg)

    t0 = time.time()
    saw = False
    while time.time() - t0 < EXPLORE_START_TIMEOUT_S:
        if stopped is not None and stopped.is_set():
            return False
        s = _status_text(st)
        if s in ("work_status_explore_map", "work_status_build_map"):
            saw = True
            _log("[建图] 已进入建图状态")
            break
        if s in BASE_STATUSES and time.time() - t0 >= 10:
            _log("[建图] 未进入建图状态(当前 %s)" % (status_label(s) or s))
            return False
        if not _sleep(1, stopped):
            return False
    if not saw:
        _log("[建图] 等待进入建图状态超时")
        return False

    end = time.time() + max(0.0, float(timeout))
    last_status_log = 0.0
    ended = False
    while time.time() < end:
        if stopped is not None and stopped.is_set():
            return False
        s = _status_text(st)
        if (not ended and s
                and s not in ("work_status_explore_map",
                              "work_status_build_map")):
            ended = True
            if on_explore_end is not None:
                try:
                    on_explore_end(s)
                except Exception as e:
                    _log("[建图] 建图结束回调失败: %s" % e)
        if s in BASE_STATUSES:
            _log("[建图] 建图结束, 已回到基站: %s"
                 % (status_label(s) or s))
            return True
        if s == "work_status_error":
            _log("[建图] 建图过程中机器人故障")
            return False
        if time.time() - last_status_log >= 30:
            last_status_log = time.time()
            _log("[建图] 等待建图结束/回充, 当前: %s"
                 % (status_label(s) or s or "未知"))
        if not _sleep(1, stopped):
            return False
    _log("[建图] 等待建图完成超时(%ds)" % int(timeout))
    return False


def pack_dedicated_backup(ip, log, st=None, mapid=None):
    """把当前建好的图打包到固定备份路径(不依赖地图槽位).

    优先复制**活动地图已保存的 bkmap**: `/tmp/run/record` 可能还是旧图
    (实测 2026-11-30), 用 record 打包会把旧地图当成专用图。
    只有找不到活动地图文件时, 才回退到 `_pack_full_bkmap`。
    """
    log("[建图] 开始打包回充专用图…")
    if not _ssh_ok(ip, "mkdir -p %s" % DEDICATED_DIR):
        log("[建图] 创建备份目录失败: %s" % DEDICATED_DIR)
        return ""
    ok = False
    mapid = str(mapid or (active_map_id_raw(st) if st is not None else "") or "")
    if st is not None:
        candidates = []
        path = saved_map_path(st, mapid)
        if path:
            candidates.append(path)
        if mapid:
            candidates.append("/userdata/store/maps/%s/map/%s.bkmap"
                              % (mapid, mapid))
            candidates.append("/userdata/store/maps/%s.bkmap" % mapid)
        for src in candidates:
            cmd = ("cp -f %s %s.tmp && mv %s.tmp %s && "
                   "tar -tzf %s | grep -q 'map.segmentmap'"
                   % (src, DEDICATED_BKMP, DEDICATED_BKMP, DEDICATED_BKMP,
                      DEDICATED_BKMP))
            if _ssh_ok(ip, cmd):
                ok = True
                log("[建图] 已从活动地图复制专用图: mapID=%s, %s"
                    % (mapid, src))
                break
            log("[建图] 活动地图备份不可用: %s" % src)
    if not ok:
        log("[建图] 活动地图文件不可用, 回退用 record 打包")
        ok = _pack_full_bkmap(ip, DEDICATED_BKMP)
    if not ok:
        log("[建图] 专用图打包失败: %s" % DEDICATED_BKMP)
        return ""
    if not _ssh_ok(ip, "test -s %s" % DEDICATED_BKMP):
        log("[建图] 专用图备份为空: %s" % DEDICATED_BKMP)
        return ""
    log("[建图] 专用图已备份: %s" % DEDICATED_BKMP)
    return DEDICATED_BKMP




def _map_created_key(item, index):
    """地图建立时间排序键; 没有时间字段时按地图列表顺序(旧→新)."""
    for key in ("createdTime", "createTime", "created_time",
                "create_timestamp", "timestamp"):
        value = item.get(key)
        if value not in (None, ""):
            return (0, str(value), index)
    return (1, "", index)


def evict_oldest_map(st, log, protect=()):
    """删除建立时间最早的地图, 给新图腾槽位(专用图除外)."""
    protect = {str(x) for x in protect if x}
    items = maps_info(st).get("maps") or []
    candidates = [(i, it) for i, it in enumerate(items)
                  if str(it.get("mapId") or "") not in protect]
    if not candidates:
        log("[地图] 地图槽位已满, 但没有可删除的非专用图")
        return False
    _idx, item = min(candidates,
                     key=lambda x: _map_created_key(x[1], x[0]))
    mid = str(item.get("mapId") or "")
    if not mid:
        return False
    if mid == str(active_map_id_raw(st) or ""):
        if not _delete_current_map(st, log):
            return False
        log("[地图] 槽位已满, 已删除最早的地图 %s" % mid)
        return True
    path = item.get("bkmapPath") or "/userdata/store/maps/%s.bkmap" % mid
    if not _load_map(st, path, mid, log):
        log("[地图] 无法加载最早的地图 %s, 放弃腾槽位" % mid)
        return False
    if not _delete_current_map(st, log):
        return False
    log("[地图] 槽位已满, 已删除最早的地图 %s" % mid)
    return True


def upload_dedicated_map(st, svc, log, stopped=None):
    """从备份 upload_bkmap 恢复专用图, 返回新活动地图 ID(失败返回 "").

    ★ 每点停任务后 APOS 会话可能整体失联(读地图列表/活动地图全空, 下发
      全 False), 看门狗要过一会儿才恢复; 实测 10.21 连续 3 点因此误判
      "专用图恢复失败"。这里失败后重建一次上传流再试, 最多 3 轮。
    """
    for round_i in (1, 2, 3):
        mid = _upload_dedicated_map_once(st, svc, log, stopped)
        if mid:
            return mid
        if stopped is not None and stopped.is_set():
            return ""
        if round_i >= 3:
            break
        log("[地图] 专用图恢复失败, 重建上传流后重试(%d/3)…" % (round_i + 1))
        try:
            st.restart()
            st.wait_ready(5.0)
        except Exception as e:
            log("[地图] 重建上传流失败: %s" % e)
        if not _sleep(3, stopped):
            return ""
    log("[地图] 从备份恢复专用图失败: %s" % DEDICATED_BKMP)
    return ""


def _upload_dedicated_map_once(st, svc, log, stopped=None):
    """单轮恢复: 删当前图→上传→等新活动图; 槽位满删最早图重试一次."""
    flag = _stop_flag(stopped)
    log("[地图] 准备从备份恢复专用图…")
    _stop_clean_idle(st, svc, 20.0, flag)
    cur = str(active_map_id_raw(st) or "")
    deleted = False
    if cur:
        log("[地图] 删除当前地图 %s 后加载专用图" % cur)
        deleted = _delete_current_map(st, log)
        if not deleted:
            log("[地图] 删除当前地图未确认, 继续尝试上传专用图")
    for attempt in (1, 2):
        try:
            st.post_event("/event/map_manager", "upload_bkmap",
                          {"bkmap_path": DEDICATED_BKMP})
        except Exception as e:
            log("[地图] 上传专用图失败: %s" % e)
            return ""
        end = time.time() + 20
        while time.time() < end:
            if stopped is not None and stopped.is_set():
                return ""
            mid = str(active_map_id_raw(st) or "")
            # ★ "0"/"" 是固件删除后的空图(见 _delete_current_map), 不能当
            #   上传成功; 也不能认可删除前的旧 mapID, 否则专用图没加载就
            #   当作恢复完成, 后续按错误地图算点位(2026-12-04 审查)。
            # 删图确认成功后, 重新加载同一张专用图会得到相同 mapID, 必须认可;
            # 删图未确认时才要求 ID 变化, 避免把删除前残留的旧图当成成功。
            if mid and mid != "0" and (mid != cur or deleted):
                invalidate_shared_map()
                _wait_idle(st, 10.0, flag)
                log("[地图] 已从备份恢复专用图, mapID=%s" % mid)
                return mid
            if not _sleep(0.5, stopped):
                return ""
        if attempt == 1 and evict_oldest_map(st, log):
            log("[地图] 已腾出地图槽位, 重试上传专用图")
            continue
        break
    return ""


def _ssh_output(ip, cmd, timeout=20):
    """执行一条 SSH 命令并返回 stdout; 失败返回 None."""
    client = _ssh_get(ip, timeout)
    if client is None:
        return None
    try:
        _in, out, _err = client.exec_command(cmd, timeout=timeout)
        text = out.read().decode("utf-8", "replace")
        if out.channel.recv_exit_status() != 0:
            return None
        return text
    except Exception:
        _ssh_close()
        return None


def dedicated_map_status(ip):
    """查机器人上的专用图: 是否存在/是否合法(gzip bkmap)/sha256/大小.

    SSH 不可用时一律按"不存在"处理(调用方会尝试上传随工具图)。
    """
    cmd = ("f=%s; if [ ! -f \"$f\" ]; then echo NO; exit 0; fi; "
           "echo SIZE=$(wc -c < \"$f\"); "
           "echo SHA=$(sha256sum \"$f\" 2>/dev/null | awk '{print $1}'); "
           "echo MAGIC=$(head -c 2 \"$f\" | od -An -tx1 | tr -d ' \\n')"
           % DEDICATED_BKMP)
    text = _ssh_output(ip, cmd)
    if text is None or text.strip().startswith("NO"):
        return {"exists": False, "valid": False, "sha": "", "size": 0}
    info = {}
    for line in text.splitlines():
        if "=" in line:
            key, value = line.split("=", 1)
            info[key.strip()] = value.strip()
    size_text = info.get("SIZE", "")
    size = int(size_text) if size_text.isdigit() else 0
    sha = info.get("SHA", "").strip().lower()
    magic = info.get("MAGIC", "").replace(" ", "").lower()
    valid = size > 0 and magic.startswith("1f8b") and len(sha) == 64
    return {"exists": True, "valid": valid, "sha": sha, "size": size}


def dedicated_map_exists(ip):
    return dedicated_map_status(ip)["exists"]


def _asset_sha256():
    """随工具携带的专用图 SHA256; 读不到返回空串."""
    try:
        with open(DEDICATED_ASSET, "rb") as f:
            return hashlib.sha256(f.read()).hexdigest()
    except OSError:
        return ""


def backup_dedicated_map(ip, log):
    """覆盖前把现有专用图备份为 .bak; 返回是否备份成功."""
    if _ssh_ok(ip, "cp -f %s %s && test -s %s"
               % (DEDICATED_BKMP, DEDICATED_BAK, DEDICATED_BAK)):
        log("[地图] 已备份现有专用图: %s" % DEDICATED_BAK)
        return True
    log("[地图] 备份现有专用图失败: %s" % DEDICATED_BAK)
    return False


def upload_dedicated_asset(ip, log):
    """把随工具携带的回充专用图上传到机器人(仅在目标机没有专用图时调用)."""
    if not os.path.isfile(DEDICATED_ASSET):
        log("[地图] 工具未携带回充专用图")
        return False
    try:
        with open(DEDICATED_ASSET, "rb") as f:
            data = f.read()
    except OSError as e:
        log("[地图] 读取随工具专用图失败: %s" % e)
        return False
    if not data:
        return False
    want = hashlib.sha256(data).hexdigest()
    client = _ssh_get(ip)
    if client is None:
        log("[地图] SSH 不可用, 无法上传随工具专用图")
        return False
    try:
        stdin, stdout, stderr = client.exec_command(
            "mkdir -p %s && cat > %s"
            % (DEDICATED_DIR, DEDICATED_BKMP), timeout=30)
        stdin.write(data)
        stdin.channel.shutdown_write()
        rc = stdout.channel.recv_exit_status()
        err = stderr.read().decode("utf-8", "replace").strip()
        if rc != 0:
            log("[地图] 上传随工具专用图失败: %s" % (err or rc))
            return False
        _i, out, _e = client.exec_command(
            "sha256sum %s" % DEDICATED_BKMP, timeout=10)
        got = out.read().decode("utf-8", "replace").split()
        if not got or got[0].lower() != want:
            log("[地图] 随工具专用图 SHA256 校验失败: %s != %s"
                % (got[0] if got else "?", want))
            return False
        return True
    except Exception as e:
        log("[地图] 上传随工具专用图异常: %s" % e)
        return False
    finally:
        try:
            client.close()
        except Exception:
            pass


def ensure_dedicated_map(st, svc, ip, log, stopped=None, mcu=None):
    """回基站后优先加载已导出的回充专用图; 没有才从当前地图导出一次.

    专用图持久保存在机器人 `/userdata/autotest/`，后续测试不再建图/保存，
    每个点位导航前直接 `upload_bkmap` 它。
    """
    # 先确保机器人在基站并真正进入充电/烘干, 否则桩位姿不可靠、点位也会错
    if not ensure_base_for_build(st, svc, log, stopped=stopped):
        log("[地图] 机器人未回基站, 无法准备回充专用图")
        return ""
    status = dedicated_map_status(ip)
    want = _asset_sha256()
    if (status["exists"] and status["valid"]
            and (not want or status["sha"] == want)):
        log("[地图] 使用已有回充专用图: %s" % DEDICATED_BKMP)
        return DEDICATED_BKMP
    if status["exists"]:
        why = "损坏或格式不符" if not status["valid"] else "与随工具图不一致"
        log("[地图] 现有专用图%s, 准备替换为随工具图" % why)
        if not backup_dedicated_map(ip, log):
            log("[地图] 备份失败, 不覆盖现有专用图")
            if status["valid"]:
                log("[地图] 继续使用现有专用图")
                return DEDICATED_BKMP
        elif upload_dedicated_asset(ip, log):
            log("[地图] 已用随工具图替换: %s" % DEDICATED_BKMP)
            return DEDICATED_BKMP
    elif upload_dedicated_asset(ip, log):
        log("[地图] 已上传随工具回充专用图: %s" % DEDICATED_BKMP)
        return DEDICATED_BKMP
    log("[地图] 未找到回充专用图, 从当前设备地图导出…")
    mapid = str(active_map_id_raw(st) or "")
    if mapid:
        # 地图槽位满时 maps_info 可能注册不进去, 但 save 已经写出了
        # /userdata/store/maps/<id>/map/<id>.bkmap —— 直接复制文件也能用,
        # 不要因此回退到重新建图
        ensure_map_saved(st, mcu, mapid, log)
        backup = pack_dedicated_backup(ip, log, st=st, mapid=mapid)
        if backup:
            log("[地图] 已把当前地图导出为回充专用图: mapID=%s"
                % mapid)
            return backup
    log("[地图] 当前地图导出失败, 回退测试前建图")
    return build_dedicated_map(st, svc, ip, log, stopped=stopped, mcu=mcu)


def build_dedicated_map(st, svc, ip, log, stopped=None, mcu=None):
    """测试前建图: 基站内删旧图 → 探索建图 → 回基站 → 备份专用图."""
    if not ensure_base_for_build(st, svc, log, stopped=stopped):
        log("[建图] 机器人未回到基站, 无法开始建图")
        return ""
    old_mapid = str(active_map_id_raw(st) or "")
    log("[建图] 删除当前地图(mapID=%s), 开始探索建图"
        % (old_mapid or "?"))
    _delete_current_map(st, log)
    if svc is None or not svc.start_explore_map():
        try:
            st.post_event("/event/task_manager",
                          "app_sweeper_start_explore_map",
                          {"afterExplore": "RECHARGE_AFTER_EXPLORE_MAP"})
        except Exception as e:
            log("[建图] 下发建图命令失败: %s" % e)
            return ""
    built = {"mapid": "", "path": "", "backup": ""}

    def _save_new_map_on_exit(status):
        # 关键: 建图状态一结束就保存, 不能等回充到充电 —— 固件会在充电前
        # 自动切回旧地图, 那时读到的 mapID 已经是旧图了
        mid = str(active_map_id_raw(st) or "")
        log("[建图] 建图结束(%s), 立即保存新地图 mapID=%s"
            % (status_label(status) or status or "?", mid or "?"))
        if not mid:
            return
        path = ensure_map_saved(st, mcu, mid, log)
        if path:
            built["mapid"], built["path"] = mid, path
            log("[建图] 新建地图已保存: %s" % path)
            # 立即备份一次: 等回充结束可能已被切回旧图
            backup = pack_dedicated_backup(ip, log, st=st, mapid=mid)
            if backup:
                built["backup"] = backup
        else:
            log("[建图] 新建地图立即保存失败, 回充后再尝试")

    if not wait_explore_map_done(st, timeout=EXPLORE_TIMEOUT_S,
                                 stopped=stopped, log=log,
                                 on_explore_end=_save_new_map_on_exit):
        return ""
    if built["backup"]:
        return built["backup"]
    # 回基站后等地图落盘; 如果建图结束时没保存成功, 再尝试一次
    _sleep(8, stopped)
    invalidate_shared_map()
    mapid = built["mapid"] or str(active_map_id_raw(st) or "")
    log("[建图] 建图完成, 使用地图 mapID=%s" % (mapid or "?"))
    if mapid:
        path = ensure_map_saved(st, mcu, mapid, log)
        if path:
            log("[建图] 新建地图已保存: %s" % path)
        else:
            log("[建图] 新建地图保存失败, 将尝试打包当前 record")
    return pack_dedicated_backup(ip, log, st=st, mapid=mapid)


# ── 几何 ────────────────────────────────────────────────────────
def point_xy(base, angle_deg, dist_m):
    """点位世界坐标: 0 = 基站左侧, 90 = 基站正前方, 180 = 基站右侧。

    角度相对基站自身朝向(Phi)计算, 与基站靠哪面墙无关:
    0° = phi + 90°(左), 90° = phi(前), 180° = phi - 90°(右)。
    """
    x0, y0, phi = float(base["X"]), float(base["Y"]), float(base.get("Phi") or 0)
    rad = math.radians(90.0 - float(angle_deg))
    h = phi + rad
    return (x0 + float(dist_m) * math.cos(h),
            y0 + float(dist_m) * math.sin(h))






def reachable_cells(map_data, start_xy):
    """从基站位姿所在格做 4 邻域 BFS, 返回可达自由格集合 (col,row).

    0°/180° 的点常贴着墙/基站, 只判断"自由格"可能吸附到墙外另一个
    区域; 必须保证目标格与基站连通。
    """
    if not map_data:
        return None
    grid = map_data.get("grid")
    w = int(map_data.get("width") or 0)
    h = int(map_data.get("height") or 0)
    res = float(map_data.get("resolution") or 0)
    if not grid or w <= 0 or h <= 0 or res <= 0:
        return None
    x0 = float(map_data.get("x_min") or 0.0)
    y0 = float(map_data.get("y_min") or 0.0)
    sc = int((float(start_xy[0]) - x0) / res)
    sr = int((float(start_xy[1]) - y0) / res)
    # 起点不在自由格时, 找最近自由格
    start = None
    for r in range(0, 30):
        for dy in range(-r, r + 1):
            for dx in range(-r, r + 1):
                if r and max(abs(dx), abs(dy)) != r:
                    continue
                c, ro = sc + dx, sr + dy
                if (0 <= c < w and 0 <= ro < h
                        and grid[ro * w + c] not in (0, 127)):
                    start = (c, ro)
                    break
            if start:
                break
        if start:
            break
    if start is None:
        return None
    seen = {start}
    q = deque([start])
    while q:
        c, r = q.popleft()
        for dc, dr in ((1, 0), (-1, 0), (0, 1), (0, -1)):
            nc, nr = c + dc, r + dr
            if nc < 0 or nr < 0 or nc >= w or nr >= h:
                continue
            if ((nc, nr) in seen
                    or grid[nr * w + nc] in (0, 127)):
                continue
            seen.add((nc, nr))
            q.append((nc, nr))
    return seen


def nearest_free_point(map_data, xy, max_m=1.0, radius_cells=2,
                       reachable=None):
    """把理想点位吸附到地图内最近的可通行格(1..126 且非禁区).

    返回世界坐标(m)或 None; 找不到说明该方向在墙外/禁区, 本点不应导航。
    """
    if not map_data:
        return xy
    grid = map_data.get("grid")
    w = int(map_data.get("width") or 0)
    h = int(map_data.get("height") or 0)
    res = float(map_data.get("resolution") or 0)
    if not grid or w <= 0 or h <= 0 or res <= 0:
        return xy
    x0 = float(map_data.get("x_min") or 0.0)
    y0 = float(map_data.get("y_min") or 0.0)
    x_mm = int(round(float(xy[0]) * 1000))
    y_mm = int(round(float(xy[1]) * 1000))
    col0 = int((x_mm / 1000.0 - x0) / res)
    row0 = int((y_mm / 1000.0 - y0) / res)
    if _grid_free(grid, map_data, x_mm, y_mm, radius_cells) \
            and (reachable is None or (col0, row0) in reachable) \
            and not _in_forbid(x_mm, y_mm, _forbid_areas(map_data)):
        return (float(xy[0]), float(xy[1]))
    max_r = max(1, int(math.ceil(float(max_m) / res)))
    forbid = _forbid_areas(map_data)
    for r in range(1, max_r + 1):
        best = None
        for dy in range(-r, r + 1):
            for dx in range(-r, r + 1):
                if max(abs(dx), abs(dy)) != r:
                    continue
                col, row = col0 + dx, row0 + dy
                if col < 0 or row < 0 or col >= w or row >= h:
                    continue
                xm, ym = _grid_world_mm(col, row, map_data)
                if reachable is not None and (col, row) not in reachable:
                    continue
                if _in_forbid(xm, ym, forbid):
                    continue
                if not _grid_free(grid, map_data, xm, ym, radius_cells):
                    continue
                d = dx * dx + dy * dy
                if best is None or d < best[0]:
                    best = (d, xm, ym)
        if best is not None:
            return (best[1] / 1000.0, best[2] / 1000.0)
    return None


#: 点位周围需保证的自由半径(m): 150mm 划区半宽 75mm + 余量
POINT_CLEAR_M = 0.10
#: 0/180° 贴墙点只要求离墙至少 1cm, 不按 10cm 净距回退
WALL_MIN_CLEAR_M = 0.01


def pull_back_to_free(map_data, base_xy, target_xy, max_back_m=1.2,
                      step_m=0.05, clear_m=POINT_CLEAR_M):
    """目标点落在墙外/未知区时, 沿基站→目标方向回退到自由区域。

    只缩短距离, 不改变方位角(吸附会横向跳到别的格, 曾把 90° 点
    拉到充电桩旁)。要求落点周围 clear_m 内均非 0/127, 避免 150mm
    划区压墙。返回 (世界坐标, 回退距离m); 找不到返回 (None, ...)。
    """
    if target_xy is None:
        return None, 0.0
    if not map_data or not map_data.get("grid"):
        return target_xy, 0.0
    grid = map_data.get("grid")
    res = float(map_data.get("resolution") or 0.0)
    if res <= 0:
        return target_xy, 0.0
    radius_cells = max(1, int(round(float(clear_m) / res)))
    forbid = _forbid_areas(map_data)

    def _ok(x, y):
        xm = int(round(float(x) * 1000))
        ym = int(round(float(y) * 1000))
        return (_grid_free(grid, map_data, xm, ym, radius_cells)
                and not _in_forbid(xm, ym, forbid))

    tx, ty = float(target_xy[0]), float(target_xy[1])
    if _ok(tx, ty):
        return (tx, ty), 0.0
    bx, by = float(base_xy[0]), float(base_xy[1])
    d = math.hypot(tx - bx, ty - by)
    if d <= 1e-6:
        return None, 0.0
    ux, uy = (tx - bx) / d, (ty - by) / d
    back = float(step_m)
    while back <= float(max_back_m) + 1e-9:
        x, y = tx - ux * back, ty - uy * back
        if _ok(x, y):
            return (x, y), back
        back += float(step_m)
    return None, float(max_back_m)


def ceil_2(value):
    """保留 2 位小数, 去掉四舍五入, 按进一法: 有尾数就进位.

    用户 2026-12-08 指定: 0.994→1.00, 0.989→0.99, 1.982→1.99,
    正好两位的 2.16 保持 2.16(用 Decimal 避免浮点误差多进一位)。
    距离非负, ROUND_CEILING 即向数值增大的方向进一。
    """
    try:
        return float(Decimal(str(float(value))).quantize(
            Decimal("0.01"), rounding=ROUND_CEILING))
    except (TypeError, ValueError):
        return value


def dist_to_base(pose, base):
    """到达位姿到基站(充电桩)的直线距离(m); pose 支持 (x,y) 或 dict."""
    try:
        if isinstance(pose, dict):
            px = float(pose.get("X"))
            py = float(pose.get("Y"))
        else:
            px = float(pose[0])
            py = float(pose[1])
        return math.hypot(px - float(base["X"]), py - float(base["Y"]))
    except (KeyError, TypeError, ValueError, IndexError):
        return None


def _wall_inside_shift(map_data, raw, sign, step=0.01, max_shift=0.30):
    """0°/180° 坐标落墙时, 只向内挪到最近自由格; 已在自由区则不动."""
    if not map_data or not map_data.get("grid"):
        return raw
    x0, y0 = float(raw[0]), float(raw[1])
    try:
        n = int(max(0.0, float(max_shift)) / float(step)) + 1
    except Exception:
        n = 1
    for i in range(n):
        x = x0 + sign * i * step
        try:
            if _grid_free(map_data.get("grid"), map_data,
                          x * 1000.0, y0 * 1000.0, radius_cells=1):
                return (x, y0)
        except Exception:
            break
    return raw


def target_xy(map_data, base, angle, dist):
    """按固定专用图计算回充目标点位。

    - 1m/2m 统一按 +0.10m 下发(补偿到达判定偏差, 用户 2026-12-07);
    - 0°/180° 不再固定内缩, 只有坐标落墙时才挪到最近自由格;
    - 压墙/越界时沿锚点方向回退到自由区域(不横向吸附)。
    返回 ((x, y)|None, 回退距离m, 内移后的原始点)。
    """
    d = float(dist)
    # 0°/180° 沿基站墙方向默认不加前伸(避免贴近 5m 墙端头), 可用
    # WALL_POINT_MARGIN_M 做 5/10cm 实验; 前向/斜向仍用 15cm 补偿。
    if d >= 1.0:
        d += (WALL_POINT_MARGIN_M if angle in (0, 180)
              else LONG_DIST_MARGIN_M)
    raw = point_xy(base, angle, d)
    anchor = (float(base["X"]), float(base["Y"]))
    if angle in (0, 180):
        if map_data:
            mid_x = (float(map_data.get("x_min") or 0.0)
                     + int(map_data.get("width") or 0)
                     * float(map_data.get("resolution") or 0) / 2.0)
            sign = 1.0 if raw[0] < mid_x else -1.0
        else:
            sign = 1.0
        raw = _wall_inside_shift(map_data, raw, sign)
        # 锚点用调整后的 x; 基站在桩位栅格可能是未知/障碍
        anchor = (float(raw[0]), float(base["Y"]))
    # 0/180 只要求离墙 >=1cm; 其它方向仍按 10cm 净距避免压墙
    clear_m = (WALL_MIN_CLEAR_M if angle in (0, 180)
               else POINT_CLEAR_M)
    xy, back_m = pull_back_to_free(map_data, anchor, raw, clear_m=clear_m)
    return xy, back_m, raw


# ── 运行时辅助 ───────────────────────────────────────────────────
def _stop_flag(stopped):
    """把 threading.Event / callable / None 统一成 relocation 需要的 callable.

    ★ relocation 的 _stop_clean_idle/_wait_idle 调 `stopped()`, 而回充执行器
      传的是 threading.Event; 直接透传会报 `'Event' object is not callable`.
    """
    if stopped is None or callable(stopped):
        return stopped
    return getattr(stopped, "is_set", None)


def wait_base_pose(st, timeout=20.0, log=None, map_data=None):
    """等充电桩/SLAM 给出可靠的基站位姿(地图刚加载时可能全 0)."""
    end = time.time() + max(0.0, float(timeout))
    last_log = 0.0
    while time.time() < end:
        pose = _read_base_pose(st, map_data=map_data)
        if pose:
            return pose
        if log and time.time() - last_log >= 5:
            last_log = time.time()
            log("[准备] 等待地图定位/充电桩位姿…")
        time.sleep(0.5)
    return {}


def _sleep(seconds, stopped):
    end = time.time() + max(0.0, float(seconds))
    while time.time() < end:
        if stopped is not None and stopped.is_set():
            return False
        time.sleep(min(0.2, end - time.time()))
    return True


def send_find_charger_with_retry(svc, log_fn=None, stopped=None,
                                 retries=RECHARGE_SEND_RETRIES,
                                 gap_s=RECHARGE_SEND_RETRY_GAP_S):
    """下发回充指令; 上传流重建导致失败时等待恢复再重试。

    返回 (是否下发成功, 是否用户停止)。`start_find_charger` 在 APOS
    上传流重建窗口会返回 False(2026-12-07 点 3 实测), 不能一次失败就
    把本点判失败; 每次重试间隔 gap_s, 期间可被 stopped 打断。
    """
    log = log_fn or (lambda _m: None)
    total = max(1, int(retries))
    for attempt in range(1, total + 1):
        if stopped is not None and stopped.is_set():
            return False, True
        try:
            log("[回充] 下发回充指令 start_find_charger(第 %d/%d 次)"
                % (attempt, total))
            sent = bool(svc.start_find_charger())
        except Exception as e:
            sent = False
            log("[回充] 回充指令下发异常: %s" % e)
        log("[回充] 回充指令返回: %s" % sent)
        if sent:
            return True, False
        if attempt < total:
            log("[回充] 回充指令未下发, 等待上传流恢复后重试…")
            if not _sleep(gap_s, stopped):
                return False, True
    return False, False


def _wrap_rad(angle):
    """把角度归一化到 (-pi, pi]。"""
    return (float(angle) + math.pi) % (2.0 * math.pi) - math.pi


def orientation_phi(base, target_xy, delta_deg):
    """点位上的目标朝向(rad)。

    ORIENTS 的定义是「前 = 车尾朝基站(车头背对基站)」；左/右再相对
    「前」偏 ±90°。所以先取目标点→基站方向, 车头朝远离基站 = +180°。
    """
    if not base or not target_xy:
        return 0.0
    bearing_to_base = math.atan2(
        float(base["Y"]) - float(target_xy[1]),
        float(base["X"]) - float(target_xy[0]))
    return _wrap_rad(bearing_to_base + math.pi
                     + math.radians(float(delta_deg or 0.0)))


def remote_ctrl_speed(st, speed_v, speed_w, duration_ms, log=None):
    """直接写底盘遥控速度 `/Carrier/CarrierSpeed`(AP SDK 同款)。

    字段 LineSpeed/AngularSpeed/duration 单位 mm/s、mrad/s、ms;
    2026-12-07 反编译 APOSSDKHelp.Carrier.CarrierSpeed 确认。
    """
    try:
        rc = st.carrier_speed(speed_v, speed_w, duration_ms)
    except Exception as e:
        if log:
            log("[朝向] 遥控速度下发异常: %s" % e)
        return False
    if log:
        log("[朝向] 遥控速度 v=%d w=%d dur=%dms rc=%s"
            % (int(round(speed_v)), int(round(speed_w)),
               int(round(duration_ms)), rc))
    return int(rc) >= 0


def remote_change_speed(st, speed_v, speed_w, duration_ms, log=None):
    """直接发 `/event/task_manager change_speed`(底盘按整段时长执行)。

    2026-12-08 实测: APOS 的 `/Carrier/CarrierSpeed` 会被拆成 500ms
    小段下发, 按误差算出的长时长根本转不到; 直接 post 该事件时底盘
    按整段 duration 执行, w=600、2000ms 实测转 66.2°(理论 68.8°)。
    """
    try:
        st.post_event("/event/task_manager", "change_speed",
                      {"duration": int(round(duration_ms)),
                       "speed_v": int(round(speed_v)),
                       "speed_w": int(round(speed_w))})
    except Exception as e:
        if log:
            log("[朝向] change_speed 下发异常: %s" % e)
        return False
    if log:
        log("[朝向] change_speed v=%d w=%d dur=%dms"
            % (int(round(speed_v)), int(round(speed_w)),
               int(round(duration_ms))))
    return True


def turn_to_heading(st, target_phi, log=None, stopped=None):
    """到点后原地转到 target_phi(rad), 返回是否（按指令估算）到位。

    通道: `/event/task_manager change_speed`(整段时长, 实测约 0.57rad/s)。
    GetSlamPose 的 Phi 在纯原地旋转时不实时刷新(约 20° 一跳), 所以按
    “角度→时长”分块开环旋转(每块 ≤90°); 若位姿恰好在块间刷新, 且与
    指令估算接近, 就用实测值校正剩余角度。
    遥控必须在桩外执行, 调用点位于划区清扫到达之后。
    """
    def _log(msg):
        if log:
            log(msg)

    pose = _read_pose(st)
    if not pose:
        _log("[朝向] 读不到当前位姿, 跳过转向")
        return False
    start_cur = float(pose.get("Phi") or 0.0)
    target = float(target_phi)
    err = _wrap_rad(target - start_cur)
    _log("[朝向] 目标 %.1f°, 当前 %.1f°, 误差 %.1f°"
         % (math.degrees(target), math.degrees(start_cur),
            math.degrees(err)))
    if abs(err) <= REMOTE_TURN_TOL_RAD:
        _log("[朝向] 已在目标朝向")
        return True
    deadline = time.time() + REMOTE_TURN_TIMEOUT_S
    known = start_cur          # 已知/按指令估算的当前朝向
    remaining = err
    for _i in range(REMOTE_TURN_MAX_CHUNKS):
        if abs(remaining) <= REMOTE_TURN_TOL_RAD:
            break
        if time.time() >= deadline:
            _log("[朝向] 转向超时")
            break
        if stopped is not None and stopped.is_set():
            break
        sign = 1.0 if remaining > 0 else -1.0
        chunk = min(abs(remaining), REMOTE_TURN_MAX_CHUNK_RAD)
        dur_ms = int(round(chunk / REMOTE_TURN_RATE_RAD_S * 1000.0)) + _i
        dur_ms = max(REMOTE_TURN_MIN_MS, dur_ms)
        _log("[朝向] 第%d块 估算当前 %.1f°, 剩余 %.1f°, 下发 %dms"
             % (_i + 1, math.degrees(known),
                math.degrees(remaining), dur_ms))
        if not remote_change_speed(
                st, 0, sign * REMOTE_TURN_W_MRAD_S, dur_ms, _log):
            _log("[朝向] 转向指令下发失败, 停止转向")
            break
        if not _sleep(dur_ms / 1000.0 + REMOTE_TURN_SETTLE_S, stopped):
            break
        prev = known
        est = _wrap_rad(known + sign * chunk)
        # 位姿若已刷新且与指令估算接近, 用实测校正; 否则继续按指令估算。
        # ★ 纯旋转时 GetSlamPose 常滞后(一次跳约 20°), 读到的值可能还是
        #   旋转前的旧值; 必须同时满足“比旋转前确实动了”且“接近估算”，
        #   否则小角度会把旧值当刷新、重复下发同一段旋转。
        pose = _read_pose(st)
        cur = None
        if pose:
            cur = float(pose.get("Phi") or 0.0)
        if cur is not None:
            moved_deg = abs(math.degrees(_wrap_rad(cur - prev)))
            diff_deg = abs(math.degrees(_wrap_rad(cur - est)))
            min_moved = max(2.0, math.degrees(chunk) * 0.3)
            if moved_deg >= min_moved and diff_deg <= 12.0:
                known = cur
                _log("[朝向] 位姿刷新: 当前 %.1f°, 剩余 %.1f°"
                     % (math.degrees(cur),
                        math.degrees(_wrap_rad(target - cur))))
            else:
                known = est
        else:
            known = est
        remaining = _wrap_rad(target - known)
    remote_change_speed(st, 0, 0, 1, _log)
    pose = _read_pose(st)
    meas = ""
    if pose:
        cur = float(pose.get("Phi") or 0.0)
        meas = ", 实测当前 %.1f°(位姿可能滞后)" % math.degrees(cur)
    _log("[朝向] 结束: 估算当前 %.1f°, 误差 %.1f°%s"
         % (math.degrees(known), math.degrees(remaining), meas))
    ok = abs(remaining) <= REMOTE_TURN_TOL_RAD * 2
    _log("[朝向] 结果: %s" % ("到位" if ok else "未到位"))
    return ok


def _read_pose(st):
    try:
        data = st.call_service("/MapData/GetSlamPose", {}, timeout_ms=5000) or {}
    except Exception:
        return {}
    pose = data.get("data") if isinstance(data, dict) else {}
    return pose if isinstance(pose, dict) and pose.get("Result") else {}


def _read_base_pose(st, log=None, map_data=None):
    """读基站位姿: 优先充电桩位姿, 避免地图刚加载时 GetSlamPose 返回 (0,0,0).

    2026-12-03 实测: 上传地图后 GetSlamPose 可能 Result=true 但 X/Y=0,
    按这个原点算出来的点位全部偏移; /Charger/ChargerInfo 是固定桩位姿
    (PoseX/PoseY 单位 mm, PosePhi 单位度), 更可靠。
    """
    # 地图固定时, 点位直接用地图 charger_pose.json 计算, 不依赖机器人实时
    # 状态; 这是最稳定、可复现的基准
    cp = (map_data or {}).get("charger_pose")
    if isinstance(cp, (list, tuple)) and len(cp) >= 2:
        try:
            cx, cy = float(cp[0]), float(cp[1])
            if abs(cx) > 1e-6 or abs(cy) > 1e-6:
                pose = {"X": cx, "Y": cy,
                        "Phi": float((map_data or {}).get("charger_phi") or 0.0)}
                if log:
                    log("[准备] 使用地图内充电桩位姿 (%.2f, %.2f, %.1f°)"
                        % (pose["X"], pose["Y"],
                           math.degrees(pose["Phi"])))
                return pose
        except (TypeError, ValueError):
            pass
    # 点位必须以**回充地图里的充电桩中心**为基准, 否则点位整体偏移
    info = st.values().get("/Charger/ChargerInfo")
    if isinstance(info, dict) and info.get("PoseX") is not None \
            and info.get("PoseY") is not None:
        try:
            cx, cy = float(info["PoseX"]), float(info["PoseY"])
            if abs(cx) > 1e-6 or abs(cy) > 1e-6:
                pose = {"X": cx / 1000.0, "Y": cy / 1000.0,
                        "Phi": math.radians(float(info.get("PosePhi") or 0.0))}
                if log:
                    log("[准备] 使用充电桩位姿 (%.2f, %.2f, %.1f°)"
                        % (pose["X"], pose["Y"],
                           float(info.get("PosePhi") or 0.0)))
                return pose
        except (TypeError, ValueError):
            pass
    pose = _read_pose(st)
    if pose and (abs(float(pose.get("X") or 0)) > 1e-6
                 or abs(float(pose.get("Y") or 0)) > 1e-6):
        return pose
    return {}


def _read_ir(st):
    vals = st.values()
    out = []
    for path in IR_DATA_PATHS:
        value = vals.get(path)
        if isinstance(value, dict):
            value = value.get("Data")
        try:
            out.append(int(value) if value is not None else None)
        except (TypeError, ValueError):
            out.append(None)
    return out


def _read_colli(st):
    vals = st.values()
    out = {}
    for name, path in COLLI_PATHS:
        value = vals.get(path)
        if isinstance(value, dict):
            value = value.get("WorkState")
        try:
            out[name] = int(value) if value is not None else 0
        except (TypeError, ValueError):
            out[name] = 0
    return out


_STATUS_READ_AT = 0.0






def _status_text(st):
    """当前清扫状态; 推送值可能长时间停在旧状态, 定期直接读一次兜底."""
    global _STATUS_READ_AT
    value = st.values().get("/CleanTask/CleanAppStatus")
    if isinstance(value, dict):
        value = value.get("CleanAppStatus")
    text = str(value or "")
    now = time.time()
    if not text or now - _STATUS_READ_AT >= 2.0:
        _STATUS_READ_AT = now
        try:
            data = st.read(["/CleanTask/CleanAppStatus"], timeout_ms=1500) or {}
        except Exception:
            data = {}
        raw = data.get("/CleanTask/CleanAppStatus")
        if isinstance(raw, dict):
            raw = raw.get("CleanAppStatus")
        if raw:
            text = str(raw)
    return text








# 兼容旧测试/调用: 位姿解析已抽到公共导航模块
_parse_nav_pose = parse_nav_pose




# ── 执行器 ──────────────────────────────────────────────────────
def run_recharge_test(ip, nav_retries=3, timeout=180.0, out_dir=None,
                      log_fn=None, stop_event=None, on_state=None,
                      stream=None, mcu=None, build_map=False,
                      angles=ANGLES, dists=DISTS, orients=ORIENTS):
    """执行回充测试, 返回 (result, base_dir, report_path)。"""
    def _log(msg):
        # 同时写文件日志: GUI 面板只保留最近内容, 卡住/失败后要能从 test.log 追溯
        try:
            log.info("[回充] %s" % msg)
        except Exception:
            pass
        if log_fn is not None:
            log_fn(msg)

    def _emit(obj):
        if on_state is not None:
            try:
                on_state(obj)
            except Exception:
                pass

    paths = (["/CleanTask/CleanAppStatus", "/BatteryBattery/BatteryLevel",
              "/Charger/ChargerInfo"]
             + list(IR_DATA_PATHS) + [p for _n, p in COLLI_PATHS])
    st, mcu, own_stream, own_mcu = open_test_io(
        ip, stream=stream, mcu=mcu, paths=paths, attempts=3, delay=1.5)
    svc = ParamService(None, stream=st, mcu=mcu)
    # APOS 推送长时间无数据会停在旧 work_status(如一直“回充中”),
    # 这里起看门狗定期 poke/断线重订, 否则等不到充电状态
    ka_stop = threading.Event()
    ka_state = {}

    def _ka_loop():
        while not ka_stop.is_set():
            try:
                keepalive(st, ka_state, _log, ip, paths)
            except Exception:
                pass
            ka_stop.wait(5.0)

    threading.Thread(target=_ka_loop, name="recharge-keepalive",
                     daemon=True).start()
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    base_dir = (_abs_out_dir(out_dir) if out_dir else
                unique_path(_abs_out_dir(os.path.join(
                    "reports", REPORT_SUBDIRS.get("recharge", "回充测试报告"),
                    "recharge_%s" % stamp))))
    result = {"kind": "recharge", "ip": ip,
              "start_time": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
              "completed": False, "cases": [], "build_map": bool(build_map),
              "nav_retries": int(nav_retries), "timeout_s": float(timeout)}
    backup = ""
    original_mapid = ""
    original_bkmap = ""
    started = False
    try:
        # 开测前电量守卫(用户 2026-12-04): 机器人正在充电/充满/烘干且
        # 电量不足 50% 时先等充电; 其他状态不看电量。
        wait_ready_before_test(st, svc=svc, min_pct=50.0, log=_log,
                               stopped=stop_event)
        if stop_event is not None and stop_event.is_set():
            raise _UserStopped()
        # 重定位/回充测试统一先切仅扫模式再开始(用户 2026-12-07)
        set_sweep_only(svc, _log)
        # ★ 测试前先备份原地图: 测试会删当前/store 地图, 收尾要能加载回来
        original_mapid = str(active_map_id_raw(st) or "")
        if original_mapid:
            original_bkmap = backup_original_map(ip, original_mapid, _log)
        result["original_mapid"] = original_mapid
        result["original_bkmap"] = original_bkmap
        if build_map:
            _log("[准备] 准备回充专用图(优先复用, 没有则从当前地图导出)…")
            backup = ensure_dedicated_map(st, svc, ip, _log, stop_event,
                                          mcu=mcu)
            if not backup:
                raise RuntimeError("回充专用图准备失败, 无法开始回充测试")
            _sleep(STEP_GAP_S, stop_event)
            _log("[准备] 从专用图备份加载地图…")
            mapid = upload_dedicated_map(st, svc, _log, stop_event)
            if not mapid:
                raise RuntimeError("回充专用图加载失败, 无法开始回充测试")
            bkmap = backup
            result["dedicated_bkmap"] = backup
            _sleep(STEP_GAP_S, stop_event)
        else:
            mapid = str(active_map_id_raw(st) or "")
            bkmap = ""
        try:
            map_data, _mid, _bk, _can = read_active_map(
                st, log=_log, need_pack_info=False)
        except Exception as e:
            map_data = None
            _log("[地图] 读取地图用于选点失败: %s" % e)
        pose = wait_base_pose(st, timeout=20.0, log=_log,
                              map_data=map_data)
        if not pose:
            raise RuntimeError("读不到可靠的基站位姿, 请确认机器人已定位")
        base = {"X": float(pose.get("X") or 0),
                "Y": float(pose.get("Y") or 0),
                "Phi": float(pose.get("Phi") or 0)}
        result["base_pose"] = base
        _log("[准备] 基站位姿 (%.2f, %.2f, %.2f rad)" %
             (base["X"], base["Y"], base["Phi"]))
        if not build_map:
            if not mapid:
                raise RuntimeError("读不到当前地图 ID, 请先在 APP 完成建图")
            bkmap = ensure_map_saved(st, mcu, mapid, _log)
            if not bkmap:
                raise RuntimeError("测试地图无法保存, 不能开始回充测试")
        result["mapid"] = mapid
        result["bkmap"] = bkmap
        reachable = reachable_cells(map_data, (base["X"], base["Y"])) \
            if map_data else None
        if reachable is not None:
            _log("[选点] 从基站出发可达自由格 %d 个" % len(reachable))
        # 启动阶段(建图/加载地图/读位姿)成功后才创建报告目录
        os.makedirs(base_dir, exist_ok=True)
        started = True

        total = len(angles) * len(dists) * len(orients)
        idx = 0
        aborted = False
        for angle in angles:
            for dist in dists:
                for orient, delta in orients:
                    if aborted:
                        break
                    idx += 1
                    if stop_event is not None and stop_event.is_set():
                        result["end_reason"] = "用户停止"
                        aborted = True
                        break
                    # 每点开始前: 上一轮若因低电停在充电(<=20%), 先等充到
                    # 50% 再开始本点(用户 2026-12-04)
                    _pct = battery_pct(st)
                    if _pct is not None and is_low_battery_recharge(st):
                        _log("[电量] 当前 %.0f%% 低电回充, 等待充到 50%% "
                             "再开始本点" % _pct)
                        wait_charge_to(st, svc=svc, min_pct=50.0, log=_log,
                                       stopped=stop_event, logged_pct=_pct)
                        if stop_event is not None and stop_event.is_set():
                            result["end_reason"] = "用户停止"
                            aborted = True
                            break
                    row = {"index": idx, "angle": angle, "dist": dist,
                           "orient": orient, "result": "", "nav": "",
                           "seconds": None, "colli_dir": "", "colli_cnt": 0,
                           "reason": "", "ir": [], "faults": []}
                    _emit({"kind": "point", "index": idx - 1,
                           "phase": "run", "row": dict(row)})
                    _log("[点 %d/%d] %d° %.1fm %s: 开始" %
                         (idx, total, angle, dist, orient))
                    # 固定专用图方案: +0.2m 避桩、0/180° 内移 0.2m、
                    # 越界沿方位回退; 点位在每点开始前统一算好
                    target, back_m, raw_target = target_xy(
                        map_data, base, angle, dist)
                    if angle in (0, 180):
                        _log("[选点] %d° 贴墙点自动内移到自由区 → (%.2f, %.2f)"
                             % (angle, raw_target[0], raw_target[1]))
                    if target is not None and back_m > 0:
                        real_m = math.hypot(target[0] - base["X"],
                                            target[1] - base["Y"])
                        _log("[选点] 目标(%.2f, %.2f) 贴墙/越界, 沿方位回退 "
                             "%.2fm → (%.2f, %.2f), 实际距基站 %.2fm" % (
                                 raw_target[0], raw_target[1], back_m,
                                 target[0], target[1], real_m))
                    restored = True
                    if backup and idx > 1:
                        # 上一点回充时地图已被删除/重建, 每点都从备份重新加载
                        mapid = upload_dedicated_map(st, svc, _log,
                                                     stop_event)
                        restored = bool(mapid)
                    elif not backup:
                        restored = prepare_navigation(
                            st, svc, mapid, bkmap, _log, stop_event)
                    if not restored or target is None:
                        row["result"] = "失败"
                        row["reason"] = ("点位在地图外/禁区" if target is None
                                         else ("专用图恢复失败" if backup
                                               else "测试图恢复失败"))
                    else:
                        # 地图恢复后先隔 3s 再下发划区清扫(指令不要过快)
                        _sleep(STEP_GAP_S, stop_event)
                        # 用 0.15m 划区清扫导航到目标坐标, 到达后停止清扫,
                        # 然后进入回充流程
                        ok_nav = False
                        # 直接下发目标划区清扫, 机器人原生任务会自动下桩;
                        # 不要先单独下桩再发目标, 避免两段任务互相打断
                        _attempt = 0
                        _nav_limit = max(1, int(nav_retries))
                        while _attempt < _nav_limit:
                            if stop_event is not None and stop_event.is_set():
                                break
                            _attempt += 1
                            # 与重定位一致: 200mm 小区域、下发失败多重试;
                            # 到点瞬间先暂停, 随后统一停任务转空闲再转向
                            nav = navigate_area_clean(
                                st, svc, target, _log, stop_event,
                                timeout=180.0, mcu=mcu, side_mm=200,
                                step_gap_s=STEP_GAP_S, start_retries=1,
                                clear_on_arrival=True,
                                cleanup_on_failure=False,
                                arrive_tol_m=0.15)
                            if nav.get("arrived"):
                                ok_nav = True
                                pose = nav.get("pose")
                                if pose:
                                    row["arrive_pose"] = [
                                        round(pose[0], 3), round(pose[1], 3)]
                                    d_base = dist_to_base(pose, base)
                                    if d_base is not None:
                                        # 保留 2 位, 进一法(用户 2026-12-08)
                                        row["arrive_dist"] = ceil_2(d_base)
                                        _log("[精度] 到达点距基站 %.2fm"
                                             % row["arrive_dist"])
                                dev = nav.get("deviation_m")
                                if dev is not None:
                                    row["arrive_dev"] = round(dev, 3)
                                break
                            if is_low_battery_recharge(st):
                                # 低电自动回充打断导航(用户 2026-12-04):
                                # 等充到 50% 后重测本点, 不消耗重试次数
                                _log("[电量] 低电回充打断导航, 等待充到 50%% "
                                     "后重测本点")
                                wait_charge_to(st, svc=svc, min_pct=50.0,
                                               log=_log, stopped=stop_event)
                                if (stop_event is not None
                                        and stop_event.is_set()):
                                    break
                                _attempt -= 1
                                _sleep(STEP_GAP_S, stop_event)
                                continue
                            _log("[导航] 第 %d/%d 次划区清扫失败%s, 重试"
                                 % (_attempt, _nav_limit,
                                    ("：" + nav["reason"])
                                    if nav.get("reason") else ""))
                            _sleep(STEP_GAP_S, stop_event)
                        row["nav"] = "通过" if ok_nav else "失败"
                        if not ok_nav:
                            row["result"] = "失败"
                            if stop_event is not None and stop_event.is_set():
                                row["reason"] = "用户停止"
                                result["end_reason"] = "用户停止"
                                aborted = True
                            else:
                                row["reason"] = "导航失败"
                        else:
                            # 到点后严格按: 立刻暂停 -> 下发空闲 -> 遥控转向
                            _log("[朝向] 到点: 先暂停清扫…")
                            try:
                                st.post_event("/event/task_manager",
                                              "pause_clean_task", {})
                            except Exception:
                                pass
                            _log("[朝向] 下发空闲并等待机器人停下…")
                            _stop_clean_idle(
                                st, svc, 20.0, _stop_flag(stop_event))
                            orient_ok = True
                            if delta is not None:
                                target_phi = orientation_phi(base, target, delta)
                                _log("[朝向] %d° %.1fm %s: 目标朝向 %.1f°"
                                     % (angle, dist, orient,
                                        math.degrees(target_phi)))
                                orient_ok = turn_to_heading(
                                    st, target_phi, _log, stop_event)
                                row["orient_ok"] = bool(orient_ok)
                                if not orient_ok:
                                    _log("[朝向] %d° %.1fm %s 未转到目标朝向, "
                                         "继续回充" % (angle, dist, orient))
                            # 转向结束后才删地图: 先停稳/转完, 再删当前图
                            # 和 store 图, 让机器人无图回充并重新建图
                            _log("[朝向] 转向结束, 删除当前地图后下发回充")
                            _sleep(STEP_GAP_S, stop_event)
                            if backup:
                                if not _delete_current_map(st, _log, ip=ip):
                                    _log("[地图] 删除当前地图失败, 回充继续")
                            _sleep(STEP_GAP_S, stop_event)
                            colli_last = {n: 0 for n, _p in COLLI_PATHS}
                            colli_cnt = 0
                            colli_hits = {}
                            ok = False
                            reason = ""
                            sent, stopped_by_user = send_find_charger_with_retry(
                                svc, _log, stop_event)
                            if not sent:
                                reason = ("用户停止" if stopped_by_user
                                          else "回充指令下发失败")
                            # 回充计时从"删图后真正下发回充"开始, 不含前面的间隔
                            t0 = time.time()
                            recharge_ts = time.time()
                            last_ir = None
                            last_colli = None
                            last_status = ""
                            resend_cnt = 0
                            last_resend = 0.0
                            idle_since = None
                            dock_seen = False
                            fault_logged = False
                            fault_events_seen = set()
                            fault_resume_cnt = 0
                            last_fault_resume = 0.0
                            while not reason and time.time() - t0 < RECHARGE_MAX_S:
                                if stop_event is not None \
                                        and stop_event.is_set():
                                    reason = "用户停止"
                                    break
                                # 明确的回充失败事件(厂商事件名): 记录并判失败
                                if mcu is not None:
                                    batch = [ln for _ts, ln in
                                             mcu.log_since(recharge_ts)]
                                    recharge_ts = time.time()
                                    # 故障事件提取统一走公共方法
                                    for fev in fault_events_in_lines(batch):
                                        if fev in fault_events_seen:
                                            continue
                                        fault_events_seen.add(fev)
                                        fname = event_name(fev) or fev
                                        row["faults"].append({
                                            "time": time.strftime("%H:%M:%S"),
                                            "event": fev,
                                            "name": fname})
                                        _log("[回充] 记录故障: %s(%s)"
                                             % (fname, fev))
                                    for line in batch:
                                        ev = _recharge_fail_event(line)
                                        if ev:
                                            if ev not in fault_events_seen:
                                                fault_events_seen.add(ev)
                                                fname = event_name(ev) or ev
                                                row["faults"].append({
                                                    "time": time.strftime(
                                                        "%H:%M:%S"),
                                                    "event": ev,
                                                    "name": fname})
                                            row["recharge_fail_event"] = ev
                                            reason = "回充失败(%s)" % ev
                                            _log("[回充] 检测到回充失败事件: %s"
                                                 % ev)
                                            break
                                    if reason:
                                        break
                                s = _status_text(st)
                                if s != last_status:
                                    last_status = s
                                    _log("[回充] 状态 → %s"
                                         % (status_label(s) or s or "?"))
                                if is_success(s):
                                    _log("[回充] 已进入成功状态: %s"
                                         % (status_label(s) or s))
                                    ok = True
                                    break
                                if s == "work_status_error":
                                    # 故障只记录, 不中断回充; 记录一次后继续
                                    # 等待状态恢复/重新上桩(用户 2026-12-03)
                                    if not fault_logged:
                                        fault_logged = True
                                        if ("work_status_error"
                                                not in fault_events_seen):
                                            fault_events_seen.add(
                                                "work_status_error")
                                            row["faults"].append({
                                                "time": time.strftime(
                                                    "%H:%M:%S"),
                                                "event": "work_status_error",
                                                "name": "机器人故障"})
                                        _log("[回充] 机器人故障(%s), 已记录, "
                                             "继续回充"
                                             % (status_label(s) or s))
                                    # 报错状态不会自己恢复: 发「继续回充」事件
                                    if (fault_resume_cnt < 3
                                            and time.time() - last_fault_resume
                                            > 15):
                                        fault_resume_cnt += 1
                                        last_fault_resume = time.time()
                                        try:
                                            st.post_event(
                                                "/event/onboard_ui",
                                                "back_charger_resume", {})
                                            _log("[回充] 已发送继续回充事件 "
                                                 "back_charger_resume (%d/3)"
                                                 % fault_resume_cnt)
                                        except Exception:
                                            pass
                                elif s:
                                    fault_logged = False
                                # 机器人进入回桩/对桩流程后, 状态短暂变 idle
                                # 是正常的过渡, 不能再重发回充(会打断对桩)
                                if s in ("work_status_back_charge",
                                         "work_status_back_charge_pause",
                                         "work_status_go_charge",
                                         "work_status_base_station"):
                                    dock_seen = True
                                # 只有从未进入回桩流程、且空闲持续 10s 才重发;
                                # 单次 idle 不再触发
                                if s in ("work_status_idle",
                                         "work_status_dormant"):
                                    if dock_seen:
                                        pass      # 已在对桩, 不重发
                                    elif idle_since is None:
                                        idle_since = time.time()
                                    elif time.time() - idle_since < 10.0:
                                        pass
                                    elif (resend_cnt == 0
                                          and time.time() - t0 <= 60):
                                        resend_cnt += 1
                                        last_resend = time.time()
                                        _log("[回充] 持续空闲 %.1fs, 重发一次回充"
                                             % (time.time() - idle_since))
                                        try:
                                            st.post_event(
                                                "/event/onboard_ui",
                                                "back_charger_resume", {})
                                        except Exception:
                                            pass
                                        try:
                                            svc.start_find_charger()
                                        except Exception:
                                            pass
                                    elif (resend_cnt == 1
                                          and time.time() - last_resend < 8):
                                        pass
                                    else:
                                        reason = "回充失败(%s)" % (
                                            status_label(s) or s)
                                        _log("[回充] 机器人持续%s, 判本点回充"
                                             "失败, 继续下一个点"
                                             % (status_label(s) or s))
                                        break
                                else:
                                    idle_since = None
                                ir = _read_ir(st)
                                if ir != last_ir:
                                    last_ir = ir
                                    row["ir"] = ir
                                    _emit({"kind": "ir", "values": ir})
                                colli = _read_colli(st)
                                for name, v in colli.items():
                                    if v and not colli_last.get(name):
                                        colli_cnt += 1
                                        colli_hits[name] = \
                                            colli_hits.get(name, 0) + 1
                                    colli_last[name] = v
                                if colli != last_colli:
                                    last_colli = colli
                                    _emit({"kind": "colli", "values": colli})
                                time.sleep(0.3)
                            if not ok and not reason:
                                # 只做安全兜底: 正常回充不设用户超时, 超过
                                # 20 分钟仍未成功才记录超时并进下一点
                                reason = TIMEOUT_REASON
                                _log("[回充] 超过安全上限 %.0f 分钟, 记录超时"
                                     % (RECHARGE_MAX_S / 60.0))
                            if reason == "用户停止":
                                result["end_reason"] = "用户停止"
                                aborted = True
                            row["seconds"] = round(time.time() - t0, 1)
                            row["colli_cnt"] = colli_cnt
                            row["colli_dir"] = "、".join(
                                "%s×%d" % (n, c)
                                for n, c in colli_hits.items())
                            row["fault_text"] = "、".join(
                                "%s(%s)" % (f.get("name") or f.get("event"),
                                            f.get("event"))
                                for f in row["faults"] if f.get("event"))
                            row["recharge_ok"] = bool(ok)
                            limit_s = float(timeout or 0)
                            # 本次回充成功但超过用户设定时限 -> 该点不算通过
                            if ok and limit_s > 0 \
                                    and row["seconds"] > limit_s:
                                row["result"] = TIMEOUT_REASON
                                row["reason"] = TIMEOUT_REASON
                                _log("[回充] 实际 %.1fs 超过用户时限 %.0fs, "
                                     "本点记回充超时"
                                     % (row["seconds"], limit_s))
                            elif ok:
                                row["result"] = "通过"
                                row["reason"] = ""
                            else:
                                row["result"] = (
                                    TIMEOUT_REASON
                                    if reason == TIMEOUT_REASON else "失败")
                                row["reason"] = reason
                    result["cases"].append(row)
                    _emit({"kind": "point", "index": idx - 1,
                           "phase": "done", "row": dict(row)})
                    _log("[点 %d/%d] %s %s %s" %
                         (idx, total, row["result"],
                          ("%.1fs" % row["seconds"])
                          if row["seconds"] is not None else "",
                          row["reason"]))
                    # 下一个点开始前留间隔(检测/等待步骤本身不受影响)
                    _sleep(STEP_GAP_S, stop_event)
        result["completed"] = not result.get("end_reason")
    except _UserStopped:
        result["end_reason"] = "用户停止"
        _log("[停止] 用户停止测试(开测前等待充电中)")
    except Exception as e:
        result["end_reason"] = "启动失败: %s" % e
        _log("[失败] %s" % e)
        try:
            import traceback
            _log("[失败] 调用栈:\n%s" % traceback.format_exc())
        except Exception:
            pass
    finally:
        result["end_time"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        try:
            st.post_event("/event/move_manager", "navigator_stop",
                          {"node_name": "move_target"})
        except Exception:
            pass
        # ★ 收尾: 加载回测试前的地图(用户 2026-12-08)
        if original_mapid:
            try:
                restore_original_map(st, ip, original_mapid,
                                     original_bkmap, _log)
            except Exception as e:
                _log("[收尾] 恢复原地图异常: %s" % e)
        # 专用图持久化保留: 后续测试直接复用, 不再每次建图/保存
        if backup:
            _log("[地图] 回充专用图保留: %s" % backup)
        ka_stop.set()
        close_test_io(st, mcu, own_stream, own_mcu)

    report = ""
    if started:
        report = _write_recharge_report(result, base_dir, _log)
        result["report"] = report
    _emit({"kind": "finished", "result": result,
           "base": base_dir if started else ""})
    return result, (base_dir if started else ""), report


def _abs_out_dir(path):
    return path if os.path.isabs(str(path)) else os.path.join(BASE_DIR, path)


def _write_recharge_report(result, base, log_fn):
    """写 result.json + 简单 Excel 报告(汇总 + 点位明细)。"""
    try:
        with open(os.path.join(base, "result.json"), "w",
                  encoding="utf-8") as f:
            json.dump(result, f, ensure_ascii=False, indent=1)
    except Exception as e:
        log_fn("[报告] result.json 写入失败: %s" % e)
    path = os.path.join(base, "回充测试报告.xlsx")
    try:
        from openpyxl import Workbook
        from openpyxl.styles import Alignment, Font, PatternFill
        from openpyxl.utils import get_column_letter

        wb = Workbook()
        ws = wb.active
        ws.title = "汇总"
        cases = result.get("cases") or []
        passed = sum(1 for c in cases if c.get("result") == "通过")
        failed = sum(1 for c in cases if c.get("result") == "失败")
        timeout = sum(1 for c in cases if c.get("result") == TIMEOUT_REASON)
        rows = [
            ("测试项目", "回充测试"),
            ("设备 IP", result.get("ip")),
            ("开始时间", result.get("start_time")),
            ("点位数", len(cases)),
            ("通过", passed), ("失败", failed), ("回充超时", timeout),
            ("回充时限(s)", result.get("timeout_s")),
            ("通过率", ("%.1f%%" % (passed * 100.0 / len(cases)))
             if cases else "—"),
            ("结束原因", result.get("end_reason") or "完成"),
        ]
        for r, (k, v) in enumerate(rows, 1):
            ws.cell(r, 1, k).font = Font(bold=True)
            ws.cell(r, 2, v)
        ws.column_dimensions["A"].width = 16
        ws.column_dimensions["B"].width = 40

        ws2 = wb.create_sheet("点位明细")
        headers = ["#", "点位", "朝向", "导航", "回充结果", "用时(s)",
                   "距基站(m)", "回充时限(s)", "时间判定", "碰撞方向",
                   "碰撞次数", "故障记录", "失败原因"]
        for c, h in enumerate(headers, 1):
            cell = ws2.cell(1, c, h)
            cell.font = Font(bold=True, color="FFFFFF")
            cell.fill = PatternFill("solid", start_color="4472C4",
                                    end_color="4472C4")
            cell.alignment = Alignment(horizontal="center", vertical="center",
                                       wrap_text=True)
        ws2.row_dimensions[1].height = 30
        limit = result.get("timeout_s")
        for r, item in enumerate(cases, 2):
            secs = item.get("seconds")
            if item.get("result") == TIMEOUT_REASON:
                judge = "超时"
            elif secs is not None and limit is not None:
                judge = "满足" if float(secs) <= float(limit) else "超时"
            else:
                judge = "—"
            vals = [item.get("index"),
                    "%s° %.1fm" % (item.get("angle"), item.get("dist")),
                    item.get("orient"), item.get("nav"), item.get("result"),
                    secs, item.get("arrive_dist"), limit, judge,
                    item.get("colli_dir"), item.get("colli_cnt"),
                    item.get("fault_text"), item.get("reason")]
            for c, v in enumerate(vals, 1):
                cell = ws2.cell(r, c, v)
                # 明细数据统一居中(用户 2026-12-09); 长文本换行, 不挤成一行
                cell.alignment = Alignment(horizontal="center",
                                           vertical="center", wrap_text=True)
            # 距基站固定显示 2 位小数(四舍五入后的值)
            if item.get("arrive_dist") is not None:
                ws2.cell(r, 7).number_format = "0.00"
        # 列宽: 短列收窄, 故障记录/失败原因留宽一点
        widths = {1: 6, 2: 14, 3: 10, 4: 12, 5: 12, 6: 10, 7: 12,
                  8: 12, 9: 10, 10: 12, 11: 10, 12: 32, 13: 32}
        for idx in range(1, len(headers) + 1):
            ws2.column_dimensions[get_column_letter(idx)].width = \
                widths.get(idx, 14)
        wb.save(path)
        log_fn("[报告] %s" % path)
    except Exception as e:
        log_fn("[报告] Excel 写入失败: %s" % e)
        path = ""
    return path
