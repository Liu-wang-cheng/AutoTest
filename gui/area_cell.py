# -*- coding: utf-8 -*-
"""清扫区域(选区/划区)通用控件 + 机器人地图后台预取。

循环清扫页和续航测试页共用：组合表最后一列是「清扫区域」，
选区行显示「房间1 房间2」，划区行显示「区域1 区域2」，右侧按钮打开地图选择。
"""
import time

from PySide6.QtCore import QThread, QTimer, Signal
from PySide6.QtWidgets import QHBoxLayout, QPushButton, QWidget

from core.apos.map_data import (NO_MAP_MESSAGE, NoMapError,
                                fetch_map_isolated, invalidate_shared_map)
from core.loop_clean import parse_area_ids, parse_point, parse_zones

ZONE_TIP = "划区清扫：点「选择清扫区域」在机器人地图上拖出矩形区域"
POINT_TIP = "定点清扫：点「选择清扫区域」在机器人地图上点选位置"


def show_zones(edit, zones):
    """划区行显示「区域1 区域2」，矩形存控件属性里。"""
    zones = parse_zones(zones)
    edit.setText(" ".join("区域%d" % (i + 1)
                          for i in range(len(zones))) if zones else "")
    if zones:
        edit.setToolTip("划区（毫米坐标）：\n" + "\n".join(
            "区域%d. (%d, %d) → (%d, %d)"
            % (i + 1, z[0], z[1], z[2], z[3])
            for i, z in enumerate(zones)))
    else:
        edit.setToolTip(ZONE_TIP)


def rooms_text(value):
    """房间 ID → 界面显示「房间1 房间2」(按 ID 升序, 与选择顺序无关)。"""
    return " ".join("房间%d" % i for i in sorted(parse_area_ids(value)))


def zones_text(value):
    """矩形列表 → 界面显示「区域1 区域2」。"""
    return " ".join("区域%d" % (i + 1) for i in range(len(parse_zones(value))))


def point_text(value):
    """定点坐标 → 界面显示「定点(500,0)」。"""
    pt = parse_point(value)
    return "定点(%d,%d)" % tuple(pt) if pt else ""


class AreaCell(QWidget):
    """「清扫区域」单元格: 房间 ID 输入框 + 「选择清扫区域」按钮。

    按钮按该行清扫类型打开地图: 选区清扫只能选房间, 划区清扫只能画矩形
    (用户 2026-11-28)。
    """

    def __init__(self, edit, parent=None):
        super().__init__(parent)
        self.edit = edit
        lay = QHBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(4)
        lay.addWidget(edit, 1)
        self.pick_btn = QPushButton("选择清扫区域")
        self.pick_btn.setObjectName("chipBtn")
        self.pick_btn.setToolTip("在机器人地图上选择房间或画出清扫区域")
        lay.addWidget(self.pick_btn)


def map_error_text(msg):
    """地图失败提示文案: 区分"设备无地图"和真正的读取失败."""
    if str(msg or "").strip() == NO_MAP_MESSAGE:
        return (NO_MAP_MESSAGE,
                "机器人当前没有可用地图，请先建图后再选择区域。")
    return ("读取地图失败",
            "无法读取机器人地图：%s。地图优先走 APOS 读取，失败时会"
            "回退 SSH(22 端口)；两条通道都读不到时请确认 APOS 连接正常、"
            "机器人 22 端口可连，或重启机器人后再试。" % msg)


class MapFetchThread(QThread):
    """后台读取机器人地图(连接后预取, 点击选择区域时直接命中缓存)。

    ★ 用户 2026-12-01 闪退排查: 在活动推流句柄上做几百 KB 分块读, 会和 SDK
      回调线程并发调用 libapos/BinpackCLR(非线程安全), 点「选择清扫区域」
      时偶发原生崩溃。改用 fetch_map_isolated: 跨页面串行、有共享推流时
      直接复用它读(不再停流/另开会话), 最近一次结果在 TTL 内复用。
    """

    done = Signal(str, object, str)  # ip, 地图数据(失败为 None), 失败类型

    def __init__(self, ip, parent=None, stream=None, peer=None):
        super().__init__(parent)
        self.ip = ip
        self.stream = stream        # 设备页共享流(读地图前停掉它, 免得并发)
        self.peer = peer            # DevicePage: 挂起/恢复设备页服务

    def run(self):
        try:
            data = fetch_map_isolated(self.ip, peer=self.peer,
                                      stream=self.stream)
            self.done.emit(self.ip, data, "")
        except NoMapError:
            self.done.emit(self.ip, None, "no_map")
        except Exception:
            self.done.emit(self.ip, None, "error")


class MapCacheMixin:
    """页面级地图缓存：连接后后台预取; 只有重连/测试结束才重新读取。

    使用方需实现 `_ip()`，并在 __init__ 里调用 `_init_map_cache()`、连上
    device.connect_finished 调 `_on_robot_connected`。
    """

    def _init_map_cache(self):
        self._map_cache = {}          # ip -> (ts, 数据)
        self._map_thread = None
        self._map_waiters = {}        # ip -> [(ok_cb, err_cb)] 等待中的点击
        #: 当前读取被别的设备占用时, 记下要补读的 IP(否则它的点击永远等不到)
        self._map_pending_ip = ""

    def request_map(self, ip, callback, on_error=None):
        """非阻塞取地图: 缓存命中立即回调; 否则后台读取, 完成后回调。

        ★ 用户 2026-12-01: 首次点「选择清扫区域」原先是同步等预取/直接在
          GUI 线程读地图, 会卡住界面几秒(假死)。现在一律后台读, 读完再
          回调弹地图选择框, 期间界面保持可响应。
        """
        ip = str(ip or "").strip()
        if not ip:
            if on_error:
                on_error("未填写 IP")
            return
        cached = self._map_cache.get(ip)
        if cached:
            callback(cached[1])
            return
        self._map_waiters.setdefault(ip, []).append((callback, on_error))
        self._prefetch_map(ip)        # 已有读取线程在跑则忽略(不并发读)

    def _shared_stream(self):
        """设备页的全局推送流(有则复用, 避免同进程开第二个 libapos 句柄)。"""
        dev = getattr(self, "device", None)
        getter = getattr(dev, "shared_stream", None)
        if callable(getter):
            try:
                return getter()
            except Exception:
                return None
        return None

    def _on_robot_connected(self, ok, ip, _msg=""):
        if ok:
            self._map_cache.pop(ip, None)     # 重新连接 → 地图可能变了
            invalidate_shared_map(ip)
            self._prefetch_map(ip)

    def _prefetch_map(self, ip=None):
        import os
        if os.environ.get("PYTEST_CURRENT_TEST"):
            return          # 单测里不连真机
        ip = str(ip or self._ip() or "").strip()
        if not ip or ip in self._map_cache:
            return
        if self._map_thread is not None and self._map_thread.isRunning():
            # 正在读的是别的设备: 记下来, 等它读完再补读这一台,
            # 否则 request_map 注册的回调永远不会被调用(界面一直转圈)。
            self._map_pending_ip = ip
            return
        worker = MapFetchThread(ip, self, stream=self._shared_stream(),
                                peer=getattr(self, "device", None))
        worker.done.connect(self._on_map_fetched)
        self._map_thread = worker
        worker.start()

    def _on_map_fetched(self, ip, data, error_kind=""):
        if data:
            self._map_cache[ip] = (time.time(), data)
        if getattr(self, "_map_pending_ip", "") == ip:
            self._map_pending_ip = ""
        waiters = self._map_waiters.pop(ip, [])
        for cb, err in waiters:
            if data:
                cb(data)
            elif err:
                err(NO_MAP_MESSAGE if error_kind == "no_map"
                    else "无法读取机器人地图")
        if getattr(self, "_map_pending_ip", ""):
            # 当前读取线程还没真正退出, 下一轮事件循环再补读挂起的设备
            QTimer.singleShot(0, self._start_pending_map)

    def _start_pending_map(self):
        ip = getattr(self, "_map_pending_ip", "")
        self._map_pending_ip = ""
        if ip and ip not in self._map_cache:
            self._prefetch_map(ip)
        if getattr(self, "_map_pending_ip", ""):
            # 上一轮的读取线程还没真正退出: 稍后再试, 别把请求丢了
            QTimer.singleShot(10, self._start_pending_map)

    def invalidate_map(self, ip=None):
        """地图可能变化时调用(一轮测试结束/重连)。"""
        ip = str(ip or self._ip() or "").strip()
        self._map_cache.pop(ip, None)
        invalidate_shared_map(ip)
        self._prefetch_map(ip)

    def _wait_cached_map(self, ip, timeout=10.0):
        """等后台预取完成(不阻塞界面重绘), 返回缓存数据或 None。"""
        from PySide6.QtCore import QEventLoop
        from PySide6.QtWidgets import QApplication
        if ip in self._map_cache:
            return self._map_cache[ip][1]
        if self._map_thread is None:
            return None
        end = time.time() + timeout
        while (self._map_thread.isRunning() and time.time() < end
               and ip not in self._map_cache):
            QApplication.processEvents(QEventLoop.ExcludeUserInputEvents)
            time.sleep(0.05)
        cached = self._map_cache.get(ip)
        return cached[1] if cached else None
