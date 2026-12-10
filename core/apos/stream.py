# -*- coding: utf-8 -*-
"""属性上传流：AutopackDebugger 同款的实时数据通道。

厂商工具不是轮询读属性，而是：
  1. `AposSdkSetEventSubscribe` 订阅 `/AposSystem/PropertyUpload`；
  2. 发 `/AposSystem/PropertyUploadAdd`，参数是 `{属性路径: {offset:0, len:N}}`；
  3. 机器人按变化/周期把值推到 `PropertyUpload` 事件里(实测 ~50 次/秒)。

和 `CppAposSdkRead` 批量读相比：
  · 不存在的路径会被静默忽略 —— 不会像批量读那样"一条坏路径拖垮整批"，
    也就没有机器人侧 `AposSdkRead failed` 的刷屏和客户端二分重试；
  · 曲线数据是推送的，5Hz 刷新不需要反复读全表。

依赖：`libapos_client.dll` + `BinpackCLR.dll`（后者负责构造请求/解析事件）。
这两个文件都在 `apos\\` 目录；缺 BinpackCLR 时本模块 start() 返回 False，
调用方退回普通轮询读。
"""
import ctypes
import json
import re
import threading
import time
from pathlib import Path

from core.apos import sdk as sdk_mod
from core.apos import client as client_mod
from core.logger import get_logger

log = get_logger()

#: 事件回调签名：(handle, topic, len, binpack_ptr)
EVENT_CB = ctypes.CFUNCTYPE(None, ctypes.c_int32, ctypes.c_char_p,
                            ctypes.c_int32, ctypes.c_void_p)

#: 进程级调用锁(用户 2026-12-01 闪退排查):
#: libapos_client 和 BinpackCLR 都是 .NET 实现, 本身不是线程安全的。原先
#: 回调线程(解析推送)与 GUI/服务线程(读属性、读地图、发事件)会同时调用,
#: 表现为偶发 `Windows fatal exception: access violation` 原生崩溃。
#: 两把锁分开: SDK 调用与 BinPack 调用各自串行化 —— 回调只碰 BinPack,
#: 所以 SDK 读调用期间不会把回调锁死(否则实测读会超时)。
_SDK_LOCK = threading.RLock()
_BP_LOCK = threading.RLock()

#: 推送续期间隔(秒): 机器人约 30~40 秒不续期会自己停推; 实测在同一句柄上
#: 每 10 秒重发 PropertyUploadAdd 可一直保持推送(用户 2026-12-04 实测)。
REFRESH_INTERVAL_S = 10.0

#: 推送超过这么久没更新才算真断; 先续期, 续期无效才重建会话。
STALE_REBUILD_S = 12.0


class _Serialized:
    """给 WinDLL 对象包一层: 每次方法调用都拿同一把进程级锁(只包单次调用)。"""

    def __init__(self, target, lock):
        self._target = target
        self._lock = lock

    def __getattr__(self, name):
        attr = getattr(self._target, name)
        if not callable(attr):
            return attr

        def _call(*args, **kwargs):
            with self._lock:
                return attr(*args, **kwargs)

        return _call


class UploadStream:
    """订阅属性上传流；线程安全。值由 SDK 内部线程回调写入。"""

    def __init__(self, sdk_dir=None, license_text=None):
        self.sdk_dir = Path(sdk_dir) if sdk_dir else sdk_mod.default_sdk_dir()
        self._license = (license_text if license_text is not None
                         else sdk_mod.load_license(self.sdk_dir))
        self._lock = threading.Lock()
        self._api_lock = threading.RLock()   # BinpackCLR 调用(回调线程/读取线程)
        #: 读与句柄生命周期的互斥锁: 读进行中不能被 stop() DeInit 掉句柄
        #  (后台 read_once / 采集线程与断开/切换设备并发时, 拿已销毁的句柄
        #  读最坏是进程访问违例)。回调线程只碰 _api_lock, 不会因这把锁死锁。
        self._life = threading.RLock()
        self._values = {}            # path -> (value, ts)
        #: 服务调用应答（/AposSystem/ServiceResponse → event_id → data）
        self._service_cond = threading.Condition()
        self._service_resp = {}
        #: 返回值不是合法 JSON 的属性（实测 /IrAlongWall/AdcDifValue[...] 会吐
        #: 一大串裸数字）—— 会让整批解析失败, 二分定位后记住不再读。
        self._bad_paths = set()
        self._last_event = 0.0
        self._handle = -1
        self._cb = None              # 必须保持引用，否则回调被 GC
        #: 回调 thunk 保活池(用户 2026-12-01 闪退审查): SDK DeInit 之后内部
        #  线程仍可能派发最后一个回调; CFUNCTYPE 一旦被 GC, C++ 再调就是
        #  野指针 → `Windows fatal exception: access violation` 原生闪退。
        #  会话重建/停流时仍可能派发最后一个回调, 所以 thunk 永不释放。
        self._cb_keepalive = []
        #: 回调入口开关: 停流时先关掉, 迟到回调直接返回, 不再碰已释放的数据
        self._accept_events = False
        self._root = None
        self._api = None             # (libapos_client, BinpackCLR)
        self._paths = []
        self._ip = ""
        #: 推送看门狗: 机器人侧推送约 30~40 秒不续期会自己停, 定期重发
        #  PropertyUploadAdd 即可续期(GUI 的 ParamService 有自己的看门狗;
        #  测试/脚本直接 new UploadStream 时用 auto_restart=True 打开这条)。
        self._auto_restart = False
        self._keepalive_stop = threading.Event()
        self._keepalive_thread = None
        #: 最近一次 IO 时间; 看门狗不在长时间分块读(如地图包)中途重建会话
        self._last_io = 0.0
        #: 最近一次 start 失败原因(给测试看门狗日志用, 不抛异常)
        self.last_error = ""

    # ── 生命周期 ──
    @property
    def running(self):
        return self._handle > 0

    def wait_ready(self, timeout_s=2.0):
        """等待会话重建完成(句柄就绪); 重建窗口内命令先等一下再发."""
        if self.running:
            return True
        end = time.time() + max(0.0, float(timeout_s or 0.0))
        while time.time() < end:
            if self.running:
                return True
            time.sleep(0.1)
        return self.running

    def start(self, ip, paths, preserve=False, auto_restart=False):
        """连接机器人并开始接收上传流。失败返回 False（调用方退回轮询）。

        preserve=True: 重启订阅时保留已收到的值（界面不闪空）。
        auto_restart=True: 开启推送看门狗, 每 10 秒重发 PropertyUploadAdd
        续期(机器人推送约 30~40 秒不续期会停); 续期无效才重建会话。
        """
        with self._life:
            return self._start(ip, paths, preserve, auto_restart)

    def _start(self, ip, paths, preserve=False, auto_restart=False):
        # ★ 内部重建不能走 stop(): 它会置 _keepalive_stop, 使看门狗线程在
        #   一次重连失败后永久退出。显式的 stop() 仍然会置位。
        self.last_error = ""
        self._stop_locked(clear=not preserve)
        self._auto_restart = bool(auto_restart)
        paths = [str(p) for p in (paths or []) if p]
        if not ip or not paths or not self._license:
            self.last_error = ("参数不完整(ip/订阅路径/license)"
                               if not self._license else "参数不完整(ip/订阅路径)")
            return False
        self._ip = str(ip)
        # ★ 订阅路径先记下来: 初始化失败时也要保留, 否则看门狗后续的
        #   restart() 会因为"没有路径"直接放弃, 推送通道再也恢复不了
        #   (实测: 模拟 wifi_reset 后断流, 之后所有发事件都报"推流未就绪")。
        self._paths = list(paths)
        try:
            client, bp = self._load_api()
        except Exception as e:
            self.last_error = "加载 SDK 失败: %s" % e
            log.info(f"[上传流] 不可用(BinpackCLR 缺失或加载失败): {e}")
            return False
        try:
            handle = client.AposSdkInit(self._license.encode("utf-8"),
                                        str(ip).encode("utf-8"))
        except Exception as e:
            self.last_error = "AposSdkInit 异常: %s" % e
            log.info(f"[上传流] AposSdkInit 异常: {e}")
            return False
        if handle <= 0:
            self.last_error = "AposSdkInit 失败(handle=%s, 机器人会话未释放/网络不通)" % handle
            log.info(f"[上传流] AposSdkInit 失败: {ip}")
            return False
        self._api = (client, bp)
        self._handle = handle
        try:
            cb = EVENT_CB(self._on_event)
            self._cb = cb
            topics = [b"/AposSystem/PropertyUpload",
                      b"/AposSystem/ServiceResponse"]
            arr = (ctypes.c_char_p * len(topics))(*topics)
            # 新会话刚 Init 时订阅偶发失败(机器人侧旧会话还在释放),
            # 短重试几次通常能成功; 失败后也必须保留看门狗(用户 2026-12-04)
            rc = -1
            for _try in range(3):
                rc = client.AposSdkSetEventSubscribe(
                    handle, cb, arr, len(topics))
                if rc == 0:
                    break
                time.sleep(0.4)
            if rc != 0:
                self.last_error = "订阅 PropertyUpload 失败"
                log.info("[上传流] 订阅 PropertyUpload 失败")
                # 失败也保留旧值: 看门狗马上会重试, 界面/采样不要闪成空值。
                # ★ 这里不能走 stop(): 它会置 _keepalive_stop, 看门狗线程
                #   会永久退出, 之后推送/命令再也恢复不了。
                self._stop_locked(clear=not preserve)
                self._paths = list(paths)   # 失败也保留, 供看门狗重试
                return False
            self._accept_events = True      # 订阅成功后回调才允许处理
            root = bp.Init()
            for path in paths:
                sub = bp.Init()
                bp.SetInt32(sub, b"offset", 0)
                # 二进制数组按厂商的 6 字节/段结构取，留 256 字节足够
                bp.SetInt32(sub, b"len",
                            256 if path in client_mod.BINARY_PATHS else 800)
                bp.SetObject(root, path.encode("utf-8"), sub)
            self._root = root
            client.AposSdkSendEvent(handle, b"/AposSystem/PropertyUploadAdd", root)
        except Exception as e:
            self.last_error = "PropertyUploadAdd 异常: %s" % e
            log.info(f"[上传流] 启动失败: {e}")
            # 同上: 内部失败不能停看门狗, 否则通道永不恢复
            self._stop_locked(clear=not preserve)
            self._paths = list(paths)       # 失败也保留, 供看门狗重试
            return False
        log.info(f"[上传流] 已订阅 {len(paths)} 条属性: {ip}")
        self._start_keepalive()
        return True

    def _start_keepalive(self):
        if not self._auto_restart:
            return
        self._keepalive_stop.clear()
        t = self._keepalive_thread
        if t is not None and t.is_alive():
            return
        self._keepalive_thread = threading.Thread(
            target=self._keepalive_loop, name="apos-keepalive", daemon=True)
        self._keepalive_thread.start()

    def _keepalive_loop(self):
        """推送看门狗: 每 10 秒续期订阅, 真断推才重建会话.

        ★ 用户 2026-12-04 实测: 机器人推送约 30~40 秒后会停, 但在**同一个
          句柄**上重发 `/AposSystem/PropertyUploadAdd` 就能续期; 定期读属性
          无效。以前每 28 秒主动 `AposSdkInit` 重建会话会不断产生
          TIME_WAIT/会话抖动, AP 共存时更容易订阅失败。现在只在续期后仍
          没有推送时才重建会话。
        """
        while True:
            # 会话已断时短间隔重试(2.5s), 正常时每 10 秒续期一次
            down = not self.running
            if self._keepalive_stop.wait(2.5 if down else REFRESH_INTERVAL_S):
                break
            if not self._auto_restart:
                break               # 调用方已关掉看门狗(普通 start)
            if not self.running:
                # ★ 会话断了(机器人重启/网络抖动): 继续重连, 只有显式
                #   stop()(置 _keepalive_stop)才退出看门狗。
                try:
                    self.restart()
                except Exception as e:
                    log.debug(f"[上传流] 看门狗重连异常: {e}")
                continue
            # 长时间分块读(地图包)期间不要中途换句柄
            if time.time() - self._last_io < 5.0:
                continue
            last = self.last_event()
            age = (time.time() - last) if last else None
            if age is not None and age <= STALE_REBUILD_S:
                # 推送还新鲜: 只续期, 不重建会话
                self.refresh_subscription()
                continue
            # 已停推/还没收到第一条: 先续期, 给机器人 2 秒; 仍无推送再重建
            self.refresh_subscription()
            time.sleep(2.0)
            last2 = self.last_event()
            if last2 and time.time() - last2 <= STALE_REBUILD_S:
                continue
            try:
                if not self.restart():
                    log.debug("[上传流] 看门狗重连失败, 下轮再试")
            except Exception as e:
                log.debug(f"[上传流] 看门狗重连异常: {e}")

    def stop(self, clear=True):
        # 等正在进行的读结束再 DeInit（读调用有超时上限, 不会无限等）
        self._keepalive_stop.set()
        with self._life:
            self._stop_locked(clear)

    def _stop_locked(self, clear=True):
        # 先关回调入口: DeInit 之后迟到的回调直接返回, 不再解析已释放数据。
        # 在 _api_lock 里关: 正在解析中的回调先跑完, 之后的回调进锁会看到
        # False 直接返回 —— 保证 DeInit 之后没有任何回调再碰 binpack 指针。
        with self._api_lock:
            self._accept_events = False
        handle, self._handle = self._handle, -1
        if handle > 0 and self._api is not None:
            try:
                self._api[0].AposSdkDeInit(handle)
            except Exception:
                pass
        # ★ 回调 thunk 保活: SDK 收到 DeInit 后仍可能派发最后一个回调,
        #   CFUNCTYPE 被 GC 后 C++ 再调就是野指针(原生闪退)。这里只断开本
        #   实例引用, thunk 本身放进保活池永不释放。
        if self._cb is not None:
            self._cb_keepalive.append(self._cb)
        self._cb = None
        self._root = None
        if clear:
            with self._lock:
                self._values.clear()
                self._last_event = 0.0
        self._paths = []

    def restart(self):
        """换一个新句柄重新订阅（推送续期无效时的最后手段）。

        保留已收到的值，界面不会闪空。
        """
        paths = list(self._paths)
        if not paths:
            return False
        return self.start(self._ip, paths, preserve=True,
                          auto_restart=self._auto_restart)

    def refresh_subscription(self):
        """在同一句柄上重发 PropertyUploadAdd, 给机器人推送续期.

        用户 2026-12-04 实测: 机器人约 30~40 秒不续期会停推; 每 10 秒重发
        可一直保持推送, 且不产生新会话/TIME_WAIT。返回 True = 已发送。
        """
        if not self.running:
            return False
        paths = list(self._paths)
        if not paths:
            return False
        with self._life:
            if not self.running:
                return False
            client, bp = self._api
            handle = self._handle
            try:
                # 构造 BinPack 时加锁; 发送放锁外(SDK 收线程的回调要拿锁)
                with self._api_lock:
                    root = bp.Init()
                    for path in paths:
                        sub = bp.Init()
                        bp.SetInt32(sub, b"offset", 0)
                        bp.SetInt32(
                            sub, b"len",
                            256 if path in client_mod.BINARY_PATHS else 800)
                        bp.SetObject(root, str(path).encode("utf-8"), sub)
                rc = int(client.AposSdkSendEvent(
                    handle, b"/AposSystem/PropertyUploadAdd", root))
                return rc >= 0
            except Exception as e:
                log.debug(f"[上传流] 推送续期失败: {e}")
                return False

    # ── 数据 ──
    def values(self):
        with self._lock:
            return {p: v for p, (v, _ts) in self._values.items()}

    def last_event(self):
        with self._lock:
            return self._last_event

    def read(self, paths, timeout_ms=3000):
        """用**同一个句柄**做一次 binpack 读（和推送流共用 libapos_client）。

        为什么不走 `CppAposSdkRead`：librpc_base 和 libapos_client 两套客户端
        同时用会互相卡死 —— 实测推送流一开，CppAposSdkRead 一次读要 11~22 秒
        且返回空。厂商本来也是用 libapos_client 的 binpack 读。

        不存在的路径会让返回码是 -1，但**有效值仍然在输出里**，所以不看返回码，
        直接解出拿到的键值（无二分、无报错刷屏）。
        """
        with self._life:      # 读期间不许 stop()/start() 换句柄
            return self._read_batch(paths, timeout_ms)

    def read_file(self, path, timeout_ms=3000):
        """在推流句柄上读机器人文件（`/System/FileStrOp`），返回原始 JSON 文本。

        ★ 不能再走 librpc_base 的 CppAposSdkReadFile：推流一开，librpc 的文件读
          就返回空（实测），而且停流也恢复不了 —— 读基站版本时只能在这个
          句柄上读（厂商工具同样是用 binpack 读文件）。
        """
        if not self.running or not path:
            return ""
        with self._life:
            if not self.running:
                return ""
            client, bp = self._api
            try:
                with self._api_lock:      # CLR 对象不并发; 读调用本身不持锁
                    req = bp.Init()
                    sub = bp.Init()
                    bp.SetString(sub, b"FilePath", str(path).encode("utf-8"))
                    bp.SetObject(req, b"/System/FileStrOp", sub)
                    out = bp.Init()
                client.AposSdkRead(self._handle, req, out, int(timeout_ms))
                with self._api_lock:
                    raw = self._bp_copy(bp, out)
                return raw.decode("utf-8", "replace") if raw else ""
            except Exception as e:
                log.debug(f"[上传流] 读文件失败 {path}: {e}")
                return ""

    def read_file_bytes(self, path, timeout_ms=5000, chunk=16384,
                        max_bytes=16 * 1024 * 1024):
        """用 `/System/FileByOffset` 分块读机器人文件(二进制)，返回 bytes。

        应答里 `FileTotalLen` 是文件总长、`FileData` 是本块数据的十六进制串。
        读取地图读取 `/userdata/run/record.tar.gz` 走这里 —— 不依赖 SSH(用户
        2026-11-29: 上位机也是走 APOS，不走 SSH)。
        """
        if not self.running or not path:
            return b""
        out = bytearray()
        offset = 0
        total = None
        chunk = max(256, int(chunk))
        while total is None or offset < total:
            if len(out) >= max_bytes:
                log.info(f"[上传流] 读文件超过上限 {max_bytes}: {path}")
                break
            self._last_io = time.time()
            with self._life:
                if not self.running:
                    break
                client, bp = self._api
                try:
                    with self._api_lock:
                        req = bp.Init()
                        sub = bp.Init()
                        bp.SetString(sub, b"FilePath", str(path).encode("utf-8"))
                        bp.SetInt32(sub, b"offset", int(offset))
                        bp.SetInt32(sub, b"len", int(chunk))
                        bp.SetObject(req, b"/System/FileByOffset", sub)
                        resp = bp.Init()
                    client.AposSdkRead(self._handle, req, resp, int(timeout_ms))
                    with self._api_lock:
                        raw = self._bp_copy(bp, resp)
                except Exception as e:
                    log.debug(f"[上传流] 分块读文件失败 {path}@{offset}: {e}")
                    break
            if not raw:
                break
            text = raw.decode("utf-8", "replace")
            # ★ 这个应答不是合法 JSON: FileData 的十六进制串没有引号
            #   (`"FileData":1F8B08...`)，只能用正则抠字段(实测 2026-11-29)。
            mt = re.search(r'"FileTotalLen"\s*:\s*(\d+)', text)
            md = re.search(r'"FileData"\s*:?\s*"?([0-9A-Fa-f]+)"?', text)
            if not md:
                break
            total = int(mt.group(1)) if mt else 0
            try:
                data = bytes.fromhex(md.group(1))
            except ValueError:
                break
            if not data:
                break
            out.extend(data)
            offset += len(data)
            if total <= 0:
                break
        return bytes(out)

    def file_size(self, path, timeout_ms=3000):
        """只读 1 字节, 从应答里取 FileTotalLen(文件大小); 失败返回 -1。

        地图缓存用: 文件大小没变就不重复下载整包地图。
        """
        if not self.running or not path:
            return -1
        self._last_io = time.time()
        with self._life:
            if not self.running:
                return -1
            client, bp = self._api
            try:
                with self._api_lock:
                    req = bp.Init()
                    sub = bp.Init()
                    bp.SetString(sub, b"FilePath", str(path).encode("utf-8"))
                    bp.SetInt32(sub, b"offset", 0)
                    bp.SetInt32(sub, b"len", 1)
                    bp.SetObject(req, b"/System/FileByOffset", sub)
                    resp = bp.Init()
                client.AposSdkRead(self._handle, req, resp, int(timeout_ms))
                with self._api_lock:
                    raw = self._bp_copy(bp, resp)
            except Exception as e:
                log.debug(f"[上传流] 读文件大小失败 {path}: {e}")
                return -1
        if not raw:
            return -1
        text = raw.decode("utf-8", "replace")
        mt = re.search(r'"FileTotalLen"\s*:\s*(\d+)', text)
        return int(mt.group(1)) if mt else -1

    def send_event(self, event_id):
        """在推流句柄上发 APOS 事件（基站版本刷新等）。返回 SDK 返回值。

        ★ 不要在 _api_lock 里调 SDK: SDK 的收线程同时处理发送应答与属性
          回调, 而回调解析要拿 _api_lock —— 持锁发送会和回调互等(SDK 会卡住
          到超时)。SDK 调用本身已由进程级 _SDK_LOCK 串行化。
        """
        # ★ 必须持 _life 覆盖"检查句柄 + 调 SDK"整个过程(用户 2026-12-09):
        #   模拟结束重启机器人 app 时会话会被重建, 看门狗线程 DeInit 后旧句柄
        #   已失效; 这里只检查不加锁会和 DeInit 并发, 向已释放会话发事件会
        #   直接把 libapos_client 的堆写坏(0xc0000374 闪退)。
        with self._life:
            if not self.running:
                return -1
            try:
                if self._api is None or self._handle <= 0:
                    return -1
                return int(self._api[0].AposSdkSendEvent(
                    self._handle, str(event_id).encode("utf-8"), 0))
            except Exception:
                return -1

    def send_binpack_event(self, event_id, params=None):
        """发带参数的事件（APOS 事件载荷就是 BinPack）。

        无参事件用 `send_event`；需要挡位/清扫类型这类参数时用这里：
        bool/int → INT32，float → FLOAT，其它 → STRING，全部挂在根节点。
        """
        if not self.wait_ready(2.0) or not event_id:
            return -1
        with self._life:
            if not self.running:
                return -1
            client, bp = self._api
            try:
                # 构造 BinPack 时加 API 锁；发送放在锁外 —— SDK 收线程会回调
                # `_on_event`，持锁发送会和回调抢同一把锁(实测会卡住)。
                with self._api_lock:
                    root = bp.Init()
                    for key, value in (params or {}).items():
                        name = str(key).encode("utf-8")
                        if isinstance(value, bool):
                            bp.SetInt32(root, name, int(value))
                        elif isinstance(value, int):
                            bp.SetInt32(root, name, value)
                        elif isinstance(value, float):
                            bp.SetFloat(root, name, value)
                        else:
                            bp.SetString(root, name,
                                         str(value).encode("utf-8"))
                return int(client.AposSdkSendEvent(
                    self._handle, str(event_id).encode("utf-8"), root))
            except Exception as e:
                log.debug(f"[上传流] 发参数事件失败 {event_id}: {e}")
                return -1

    def call_service(self, func_id, params=None, timeout_ms=5000):
        """调用机器人 APOS 服务（ServiceRequest 协议），返回 {"rc", "data"}。

        协议来自机器人端 libapos_sdk_v2 的 AposSdkService 反编译（2026-11-26）：
          · 请求事件 `/AposSystem/ServiceRequest`
            载荷 `{"event_id": "/TaskControl/...", "data": {参数...}}`
          · 应答事件 `/AposSystem/ServiceResponse`（start() 里一起订阅）
        旧版 Windows SDK 的 `AposSdkService` 把服务名当普通事件发，机器人会
        回 iRet -1/-10；这里直接按新版协议走，不依赖新的 DLL。
        """
        if not self.running or not func_id:
            return {}
        key = str(func_id)
        with self._life:
            if not self.running:
                return {}
            client, bp = self._api
            try:
                with self._api_lock:
                    root = bp.Init()
                    bp.SetString(root, b"event_id", key.encode("utf-8"))
                    inner = bp.Init()
                    for k, v in (params or {}).items():
                        name = str(k).encode("utf-8")
                        if isinstance(v, bool):
                            bp.SetInt32(inner, name, int(v))
                        elif isinstance(v, int):
                            bp.SetInt32(inner, name, v)
                        elif isinstance(v, float):
                            bp.SetFloat(inner, name, v)
                        else:
                            bp.SetString(inner, name,
                                         str(v).encode("utf-8"))
                    bp.SetObject(root, b"data", inner)
                with self._service_cond:
                    self._service_resp.pop(key, None)
                rc = int(client.AposSdkSendEvent(
                    self._handle, b"/AposSystem/ServiceRequest", root))
                if rc < 0:
                    return {"rc": rc, "data": {}}
                with self._service_cond:
                    self._service_cond.wait_for(
                        lambda: key in self._service_resp,
                        timeout=max(0.1, int(timeout_ms) / 1000.0))
                    data = self._service_resp.pop(key, {})
                return {"rc": 0 if data else -1, "data": data}
            except Exception as e:
                log.debug(f"[上传流] 服务调用失败 {func_id}: {e}")
                return {}

    def call_service_native(self, func_id, params=None, timeout_ms=3000):
        """旧版 SDK 的 AposSdkService（只用于对照排查，机器人会拒绝）。"""
        if not self.running or not func_id:
            return {}
        with self._life:
            if not self.running:
                return {}
            client, bp = self._api
            try:
                with self._api_lock:
                    req = bp.Init()
                    for key, value in (params or {}).items():
                        name = str(key).encode("utf-8")
                        if isinstance(value, bool):
                            bp.SetInt32(req, name, int(value))
                        elif isinstance(value, int):
                            bp.SetInt32(req, name, value)
                        elif isinstance(value, float):
                            bp.SetFloat(req, name, value)
                        else:
                            bp.SetString(req, name,
                                         str(value).encode("utf-8"))
                    out = bp.Init()
                rc = int(client.AposSdkService(
                    self._handle, str(func_id).encode("utf-8"), req, out,
                    int(timeout_ms)))
                with self._api_lock:
                    raw = self._bp_copy(bp, out)
                data = {}
                if raw:
                    text = raw.decode("utf-8", "replace")
                    try:
                        data = json.loads(client_mod.repair_binary_json(text))
                    except Exception:
                        data = {"raw": text}
                return {"rc": rc, "data": data}
            except Exception as e:
                log.debug(f"[上传流] native 服务调用失败 {func_id}: {e}")
                return {}

    def carrier_set_speed(self, line_speed, angular_speed,
                          line_acc=0, angular_acc=0):
        """直接写 `/Carrier/SetSpeed` 事件(AP SDK `Carrier.SetSpeed` 同款).

        与 CarrierSpeed 的定时命令不同, 这是持续速度, 直到再写 0 才停;
        适合闭环小角度转向。
        """
        return self.send_binpack_event("/Carrier/SetSpeed", {
            "LineSpeed": int(line_speed),
            "LineAcc": int(line_acc),
            "AngularSpeed": int(angular_speed),
            "AngularAcc": int(angular_acc),
        })

    def carrier_speed(self, line_speed, angular_speed, duration_ms,
                      timeout_ms=3000):
        """直接写 `/Carrier/CarrierSpeed`(AP SDK 同款遥控底盘).

        结构来自 AP `APOSSDKHelp.Carrier.CarrierSpeed`:
          root["/Carrier/CarrierSpeed"]["data"] =
              {LineSpeed:int, AngularSpeed:int, duration:int}
        单位与 AP 遥控页一致: LineSpeed mm/s, AngularSpeed mrad/s,
        duration ms。不需要先进遥控任务。
        """
        if not self.running:
            return -1
        with self._life:
            if not self.running:
                return -1
            client, bp = self._api
            try:
                with self._api_lock:
                    data = bp.Init()
                    bp.SetInt32(data, b"LineSpeed", int(line_speed))
                    bp.SetInt32(data, b"AngularSpeed", int(angular_speed))
                    bp.SetInt32(data, b"duration", int(duration_ms))
                    node = bp.Init()
                    bp.SetObject(node, b"data", data)
                    root = bp.Init()
                    bp.SetObject(root, b"/Carrier/CarrierSpeed", node)
                return int(client.AposSdkWrite(self._handle, root,
                                               int(timeout_ms)))
            except Exception as e:
                log.debug(f"[上传流] 写 CarrierSpeed 失败: {e}")
                return -1

    def write_props(self, items, timeout_ms=3000):
        """批量写属性（`AposSdkWrite` + BinPack 树）。

        items: `[(path, value, kind)]`，kind ∈ uint8/int8/uint16/int16/
        int32/float/string。设备按字段类型解析，类型不对会被拒：
        例如滚筒伸缩电机 `WorkModeCtl` 必须 uint8、`PwmOrLevelCtl`
        必须 int16（反编译 AutopackDebugger 的
        `Event.MotorDrumTelescopic.SetPWM` 得到，真机验证）。
        返回 SDK 原始返回值（>=0 视为已下发）。
        """
        if not self.running or not items:
            return -1
        with self._life:
            if not self.running:
                return -1
            client, bp = self._api
            setters = {
                "uint8": bp.SetUint8, "int8": bp.SetInt8,
                "uint16": bp.SetUint16, "int16": bp.SetInt16,
                "int32": bp.SetInt32, "float": bp.SetFloat,
                "string": bp.SetString,
            }
            try:
                with self._api_lock:
                    root = bp.Init()
                    for path, value, kind in items:
                        sub = bp.Init()
                        setters[kind](sub, b"data", value)
                        bp.SetObject(root, str(path).encode("utf-8"), sub)
                return int(client.AposSdkWrite(self._handle, root,
                                               int(timeout_ms)))
            except Exception as e:
                log.debug(f"[上传流] 写属性失败: {e}")
                return -1

    def send_json_event(self, topic, json_text):
        """以 JSON 载荷发事件（厂商 `CppAposSdkSentEventByJson` 同款）。

        机器人把 JSON 放进 BinPack 的 `JsonParam` 字段：服务类接口
        （如 `/Fan/SetLevel`）就是这么调用的。
        """
        if not self.wait_ready(2.0) or not topic:
            return -1
        with self._life:
            if not self.running:
                return -1
            client, bp = self._api
            try:
                with self._api_lock:
                    root = bp.Init()
                    bp.SetString(root, b"JsonParam",
                                 str(json_text).encode("utf-8"))
                return int(client.AposSdkSendEvent(
                    self._handle, str(topic).encode("utf-8"), root))
            except Exception as e:
                log.debug(f"[上传流] 发 JSON 事件失败 {topic}: {e}")
                return -1

    def send_set_cmd(self, cmd, params=None):
        """发 `/Common/SetCmd` 通用命令（机器人 AposService 的 common_* 接口）。

        与 PostEvent 同一入口，`Cmd` 换成具体方法名，例如 `fan_set_level`、
        `water_pump_set_level`、`task_set_cleanmode`。
        """
        if not self.running or not cmd:
            return -1
        with self._life:
            if not self.running:
                return -1
            client, bp = self._api
            try:
                with self._api_lock:
                    req = bp.Init()
                    bp.SetString(req, b"Cmd", str(cmd).encode("utf-8"))
                    inner = bp.Init()
                    for k, v in (params or {}).items():
                        name = str(k).encode("utf-8")
                        if isinstance(v, bool):
                            bp.SetInt32(inner, name, int(v))
                        elif isinstance(v, int):
                            bp.SetInt32(inner, name, v)
                        elif isinstance(v, float):
                            bp.SetFloat(inner, name, v)
                        else:
                            bp.SetString(inner, name, str(v).encode("utf-8"))
                    bp.SetObject(req, b"Params", inner)
                return int(client.AposSdkSendEvent(
                    self._handle, b"/Common/SetCmd", req))
            except Exception as e:
                log.debug(f"[上传流] 发 SetCmd 失败 {cmd}: {e}")
                return -1

    def post_event(self, topic, event, params=None):
        """发一个机器人内部事件（厂商 `/Common/SetCmd` + `PostEvent`）。

        故障模拟用的就是这条通道（AutopackDebugger 的模拟按钮同款）:
          `{Cmd:"PostEvent", Params:{Topic, Event, Params:{}}}`
        返回 SDK 返回值（<0 视为失败）。
        """
        if not self.wait_ready(2.0):
            return -1
        with self._life:
            if not self.running:
                return -1
            client, bp = self._api
            try:
                with self._api_lock:
                    req = bp.Init()
                    bp.SetString(req, b"Cmd", b"PostEvent")
                    p = bp.Init()
                    bp.SetString(p, b"Topic", str(topic).encode("utf-8"))
                    bp.SetString(p, b"Event", str(event).encode("utf-8"))
                    inner = bp.Init()
                    for k, v in (params or {}).items():
                        name = str(k).encode("utf-8")
                        # 参数保持类型: 挡位这类字段机器人按 INT32 读, 传字符串
                        # 会被解析成 0(实测)。
                        if isinstance(v, bool):
                            bp.SetInt32(inner, name, int(v))
                        elif isinstance(v, int):
                            bp.SetInt32(inner, name, v)
                        elif isinstance(v, float):
                            bp.SetFloat(inner, name, v)
                        else:
                            bp.SetString(inner, name, str(v).encode("utf-8"))
                    bp.SetObject(p, b"Params", inner)
                    bp.SetObject(req, b"Params", p)
                return int(client.AposSdkSendEvent(
                    self._handle, b"/Common/SetCmd", req))
            except Exception as e:
                log.debug(f"[上传流] 发事件失败 {topic}/{event}: {e}")
                return -1

    def _read_batch(self, paths, timeout_ms=3000):
        if not self.running or not paths:
            return {}
        paths = [str(p) for p in paths if p]
        plain = [p for p in paths if p not in client_mod.COMPOSITE_PATHS]
        composites = [p for p in paths if p in client_mod.COMPOSITE_PATHS]
        data = {}
        # 复合属性(固件信息)先读: 单条很快(几十毫秒), 让型号/固件立刻显示,
        # 不用等普通批次(首次可能要做一次二分定位坏路径)。
        for path in composites:
            raw = self._read_raw([path], timeout_ms)
            value = client_mod.AposClient._extract_composite(raw, path)
            if value is not None:
                data[path] = value
        if plain:
            data.update(self._read_plain(plain, timeout_ms))
        return data

    def _read_plain(self, paths, timeout_ms=3000):
        """批量读普通属性；某条路径让整批不是合法 JSON 时二分定位并记住。"""
        paths = [p for p in paths if p not in self._bad_paths]
        if not paths:
            return {}
        obj = self._parse(self._read_raw(paths, timeout_ms))
        if obj is not None:
            return obj
        if len(paths) == 1:
            self._bad_paths.add(paths[0])
            return {}
        mid = len(paths) // 2
        out = self._read_plain(paths[:mid], timeout_ms)
        out.update(self._read_plain(paths[mid:], timeout_ms))
        return out

    @staticmethod
    def _parse(raw):
        if not raw:
            return None
        try:
            text = client_mod.repair_binary_json(
                raw.decode("utf-8", "replace"))
            obj = json.loads(text)
        except Exception:
            return None
        if not isinstance(obj, dict):
            return None
        return {k: v for k, v in obj.items() if k != "AposTimeStamp"}

    def _read_raw(self, paths, timeout_ms=3000):
        """一次 binpack 读，返回原始字节（失败 None）。"""
        self._last_io = time.time()
        client, bp = self._api
        try:
            # ★ 构造/解析 Binpack 时加锁（CLR 对象不并发），但**不能**在
            #   AposSdkRead 期间持锁：回调和读响应由 SDK 同一个收线程处理，
            #   锁住它会让回调卡住 → 读一直等到超时(实测 3 秒返回空)。
            with self._api_lock:
                req = bp.Init()
                for path in paths:
                    sub = bp.Init()
                    bp.SetInt32(sub, b"offset", 0)
                    bp.SetInt32(sub, b"len", 2000)
                    bp.SetObject(req, str(path).encode("utf-8"), sub)
                out = bp.Init()
            client.AposSdkRead(self._handle, req, out, int(timeout_ms))
            with self._api_lock:
                return self._bp_copy(bp, out)
        except Exception as e:
            log.debug(f"[上传流] 读取失败: {e}")
            return None

    # ── 内部 ──
    def _load_api(self):
        if self._api is not None:
            return self._api
        dll = self.sdk_dir / "libapos_client.dll"
        if not dll.is_file():
            raise FileNotFoundError(dll.name)
        bp_path = sdk_mod.binpack_path(self.sdk_dir)
        if bp_path is None:
            raise FileNotFoundError("BinpackCLR.dll")
        import os
        if hasattr(os, "add_dll_directory"):
            os.add_dll_directory(str(self.sdk_dir))
            os.add_dll_directory(str(Path(bp_path).parent))
        client = ctypes.WinDLL(str(dll))
        bp = ctypes.WinDLL(str(bp_path))
        client.AposSdkInit.argtypes = [ctypes.c_char_p, ctypes.c_char_p]
        client.AposSdkInit.restype = ctypes.c_int32
        client.AposSdkDeInit.argtypes = [ctypes.c_int32]
        client.AposSdkDeInit.restype = ctypes.c_int32
        client.AposSdkSendEvent.argtypes = [ctypes.c_int32, ctypes.c_char_p,
                                            ctypes.c_void_p]
        client.AposSdkSendEvent.restype = ctypes.c_int32
        client.AposSdkRead.argtypes = [ctypes.c_int32, ctypes.c_void_p,
                                       ctypes.c_void_p, ctypes.c_int32]
        client.AposSdkRead.restype = ctypes.c_int32
        client.AposSdkSetEventSubscribe.argtypes = [
            ctypes.c_int32, EVENT_CB, ctypes.POINTER(ctypes.c_char_p),
            ctypes.c_int32]
        client.AposSdkSetEventSubscribe.restype = ctypes.c_int32
        # 属性写: AposSdkWrite(handle, binpack, timeout_ms)（厂商
        # Event.MotorDrumTelescopic.SetPWM 等就是这条路）
        client.AposSdkWrite.argtypes = [ctypes.c_int32, ctypes.c_void_p,
                                        ctypes.c_int32]
        client.AposSdkWrite.restype = ctypes.c_int32
        # 通用服务调用 AposSdkService(handle, func_id, req, resp, timeout)
        # 反汇编确认的签名（2026-11-26）：rcx=handle, rdx=func_id(c_char*),
        #   r8=req(binpack), r9=resp(binpack), [rsp+0x70]=timeout_ms
        client.AposSdkService.argtypes = [ctypes.c_int32, ctypes.c_char_p,
                                          ctypes.c_void_p, ctypes.c_void_p,
                                          ctypes.c_int32]
        client.AposSdkService.restype = ctypes.c_int32
        bp.Init.restype = ctypes.c_void_p
        bp.SetInt8.argtypes = [ctypes.c_void_p, ctypes.c_char_p, ctypes.c_int8]
        bp.SetInt8.restype = ctypes.c_void_p
        bp.SetUint8.argtypes = [ctypes.c_void_p, ctypes.c_char_p,
                                ctypes.c_uint8]
        bp.SetUint8.restype = ctypes.c_void_p
        bp.SetInt16.argtypes = [ctypes.c_void_p, ctypes.c_char_p,
                                ctypes.c_int16]
        bp.SetInt16.restype = ctypes.c_void_p
        bp.SetUint16.argtypes = [ctypes.c_void_p, ctypes.c_char_p,
                                 ctypes.c_uint16]
        bp.SetUint16.restype = ctypes.c_void_p
        bp.SetInt32.argtypes = [ctypes.c_void_p, ctypes.c_char_p, ctypes.c_int32]
        bp.SetInt32.restype = ctypes.c_void_p
        bp.SetString.argtypes = [ctypes.c_void_p, ctypes.c_char_p,
                                 ctypes.c_char_p]
        bp.SetString.restype = ctypes.c_void_p
        bp.SetFloat.argtypes = [ctypes.c_void_p, ctypes.c_char_p, ctypes.c_float]
        bp.SetFloat.restype = ctypes.c_void_p
        bp.SetObject.argtypes = [ctypes.c_void_p, ctypes.c_char_p, ctypes.c_void_p]
        bp.SetObject.restype = ctypes.c_void_p
        bp.ToString.argtypes = [ctypes.c_void_p]
        bp.ToString.restype = ctypes.c_char_p
        # ★ 所有 AposSdk*/BinPack 调用串行化(进程级), 防 .NET 侧并发访问违例
        self._api = (_Serialized(client, _SDK_LOCK),
                     _Serialized(bp, _BP_LOCK))
        return self._api

    @staticmethod
    def _bp_copy(bp, node):
        """持 _BP_LOCK 把 binpack ToString 的缓冲复制成 bytes."""
        with _BP_LOCK:
            raw = bp.ToString(node)
            return bytes(raw) if raw else b""

    def _bp_json_bytes(self, data):
        """在 _BP_LOCK 内把回调的 binpack 复制出来.

        ★ ToString 返回的是 .NET 内部缓冲指针, 只在下一次 Binpack 调用前有效;
          在锁外 decode 会和其他线程的 binpack 调用竞争 → 读已释放内存,
          表现为 0xc0000374 堆损坏(用户 2026-12-10 发版实测)。
        """
        return self._bp_copy(self._api[1], data)

    def _on_event(self, handle, topic, _length, data):
        """SDK 线程回调：只做解析和合并，不做任何 UI/阻塞操作。"""
        # ★ 句柄校验(用户 2026-12-01): 推流会话重建后, 旧会话迟到的回调不能
        #   当成新会话的回调解析 —— 否则会读已释放的 binpack 指针 → 堆损坏。
        if (not self._accept_events or self._handle <= 0
                or int(handle) != int(self._handle)):
            return                      # 已停流/重建中/旧会话: 直接丢弃
        try:
            if not data:
                return
            name = topic.decode("utf-8", "replace") if topic else ""
            if "ServiceResponse" in name:
                with self._api_lock:
                    if not self._accept_events:
                        return
                    raw = self._bp_json_bytes(data)
                    if not raw:
                        return
                    text = raw.decode("utf-8", "replace")
                    obj = json.loads(client_mod.repair_binary_json(text))
                if not isinstance(obj, dict):
                    return
                eid = str(obj.get("event_id") or obj.get("EventId") or "")
                payload = obj.get("data", obj)
                with self._service_cond:
                    self._service_resp[eid] = payload
                    self._service_cond.notify_all()
                return
            if "PropertyUpload" not in name:
                return
            with self._api_lock:
                if not self._accept_events:
                    return
                raw = self._bp_json_bytes(data)
                if not raw:
                    return
                text = raw.decode("utf-8", "replace")
                obj = json.loads(client_mod.repair_binary_json(text))
            if not isinstance(obj, dict):
                return
            now = time.time()
            with self._lock:
                for path, value in obj.items():
                    if path == "AposTimeStamp":
                        continue
                    self._values[path] = (value, now)
                self._last_event = now
        except Exception:
            # 回调里绝不能抛异常（会穿透到 SDK 的 C++ 线程）
            pass
