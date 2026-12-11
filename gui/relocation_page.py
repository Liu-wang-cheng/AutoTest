# -*- coding: utf-8 -*-
"""重定位测试页：自动生成的目标点位地图(点位可编辑), 结果用标记颜色表示。"""
import os
import threading
import time

from PySide6.QtCore import (QEvent, QObject, QPointF, QRectF, Qt, QThread,
                            QTimer, QUrl, Signal)
from PySide6.QtGui import (QBrush, QColor, QDesktopServices, QFont, QPainter,
                           QPen, QPixmap, QPolygonF)
from PySide6.QtWidgets import (QGraphicsEllipseItem, QGraphicsItem,
                               QGraphicsPolygonItem, QGraphicsScene,
                               QGraphicsView, QHBoxLayout, QLabel,
                               QPlainTextEdit, QPushButton,
                               QSizePolicy, QSpinBox, QSplitter,
                               QVBoxLayout, QWidget)
from gui.card_messagebox import QMessageBox

from core import driver
from core.apos.map_data import (NO_MAP_MESSAGE, fetch_map_isolated,
                                map_token)
from core.apos.test_runtime import pick_shared_io
from core.endurance import _acquire_lock, _release_lock
from core.relocation import (NAV_RETRIES, NAV_TIMEOUT_S, POINT_COUNT,
                             POSE_TOL_M, _charger_mm, plan_points,
                             run_relocation_test)
from gui.map_picker import ChargerItem, render_base, render_rooms


class _RelocMarker(QGraphicsEllipseItem):
    """可拖动的点位标记; 拖动后回调 view.pointMoved。"""

    def __init__(self, index, radius, view):
        super().__init__(-radius, -radius, radius * 2, radius * 2)
        self.index = index
        self._view = view
        self.setPen(QPen(QColor("#ffffff"), 1.0))
        self.setBrush(QBrush(QColor("#94a3b8")))
        self.setFlag(QGraphicsItem.GraphicsItemFlag.ItemIsMovable, True)
        self.setFlag(QGraphicsItem.GraphicsItemFlag.ItemSendsGeometryChanges,
                     True)
        self.setCursor(Qt.SizeAllCursor)
        self.setZValue(10)

    def itemChange(self, change, value):
        if change == QGraphicsItem.GraphicsItemChange.ItemPositionHasChanged:
            self._view._marker_moved(self.index)
        return super().itemChange(change, value)


class RelocMapView(QWidget):
    """地图：底图 + 目标点序号标记(颜色 = 结果), 标记可拖动调整。"""

    pointMoved = Signal(int, int, int)      # 序号(从0), x_mm, y_mm

    def __init__(self, parent=None):
        super().__init__(parent)
        self.view = QGraphicsView(self)
        self.scene = QGraphicsScene(self)
        self.view.setScene(self.scene)
        self.view.setRenderHint(QPainter.Antialiasing, True)
        self.view.setRenderHint(QPainter.TextAntialiasing, True)
        self.view.setBackgroundBrush(QColor("#0f172a"))
        # ★ QGraphicsView 的 sizeHint 会随场景内容变成 600x554, 读图失败/清空
        #   场景后仍保持这个大尺寸, 把页面撑大(用户 2026-12-08)。忽略它的
        #   sizeHint, 让视图始终填满布局给的空间, 界面尺寸不随读图结果变化。
        self.view.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Ignored)
        self.view.setMinimumSize(240, 160)
        lay = QVBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.addWidget(self.view)
        self._markers = {}
        self._rect = QRectF()
        self._editable = False
        self._w = self._h = 0
        self._res = 0.05
        self._x0 = self._y0 = 0.0

    def set_map(self, data, points, editable=True):
        self.scene.clear()
        self._markers = {}
        self._editable = bool(editable)
        if not data:
            # 清空场景时把坐标系也复位, 视图尺寸由布局决定(不跟着内容膨胀)
            self._rect = QRectF()
            self._w = self._h = 0
            self.scene.setSceneRect(QRectF())
            self.view.resetTransform()
            return
        img = self._decorate_map(data, render_base(data))
        # ★ 3 倍高分辨率底图(用户 2026-12-01: 地图糊): 原来 1 格 1 像素的位图
        #   被视图放大 ~2 倍显示, 格子糊; 放大 3 倍后设置 devicePixelRatio,
        #   图元逻辑尺寸仍是 w×h、点位坐标不用换算, 显示时按高清图采样。
        dpr = 3
        img = img.scaled(img.width() * dpr, img.height() * dpr,
                         Qt.IgnoreAspectRatio, Qt.FastTransformation)
        pix = QPixmap.fromImage(img)
        pix.setDevicePixelRatio(float(dpr))
        self.scene.addPixmap(pix)
        self.view.setRenderHint(QPainter.SmoothPixmapTransform, True)
        w, h = int(data["width"]), int(data["height"])
        res = float(data["resolution"])
        x0, y0 = float(data["x_min"]), float(data["y_min"])
        self._w, self._h, self._res, self._x0, self._y0 = w, h, res, x0, y0
        # 充电桩禁区(公共 map_data 已算好) + 闪电标志
        zone = data.get("charger_zone") or []
        if len(zone) >= 3:
            poly = QPolygonF([self._mm_to_scene(x, y) for x, y in zone])
            zi = QGraphicsPolygonItem(poly)
            zi.setPen(QPen(QColor(13, 148, 136, 230), 0.6))
            zi.setBrush(QBrush(QColor(13, 148, 136, 55)))
            zi.setZValue(1)
            self.scene.addItem(zi)
        cp = _charger_mm(data.get("charger_pose"))
        if cp:
            p = self._mm_to_scene(cp[0], cp[1])
            self.scene.addItem(ChargerItem(p.x(), p.y(), r=3))
        for i, (x, y) in enumerate(points or []):
            it = _RelocMarker(i, 6, self)
            it.setZValue(10)
            it.setPos(self._mm_to_scene(x, y))
            it.setFlag(QGraphicsItem.GraphicsItemFlag.ItemIsMovable,
                       self._editable)
            self.scene.addItem(it)
            txt = self.scene.addSimpleText(str(i + 1),
                                           QFont("Microsoft YaHei", 7))
            txt.setBrush(QColor("#ffffff"))
            txt.setZValue(11)
            br = txt.boundingRect()
            txt.setPos(it.pos().x() - br.width() / 2,
                       it.pos().y() - br.height() / 2)
            self._markers[i] = (it, txt)
        self._rect = QRectF(0, 0, w, h)
        self.scene.setSceneRect(self._rect)
        self._fit()
        self._schedule_fit()

    @staticmethod
    def _decorate_map(data, img):
        """在占用栅格底图上叠加房间分区(分割图)和禁区(area_info)。

        用户 2026-12-01: 地图要显示完整地图, 带分区和禁区。
        """
        sm = data.get("segment_meta") or {}
        rooms = render_rooms(data) if sm else None
        if rooms is not None:
            painter = QPainter(img)
            try:
                sres = float(sm.get("resolution") or 0)
                gres = float(data.get("resolution") or 0.05)
                if sres <= 0:
                    sres = gres
                # 栅格图左上角在分割图坐标系里的偏移 → 反过来就是
                # 分割图左上角在栅格图(底图)坐标系里的位置(取负)
                ox = (data["x_min"] - sm["x_min"]) / sres
                oy = ((sm["y_min"] + sm["height"] * sres)
                      - (data["y_min"] + data["height"] * gres)) / sres
                painter.translate(-ox, -oy)
                if abs(sres - gres) > 1e-6:
                    painter.scale(sres / gres, sres / gres)
                painter.drawImage(0, 0, rooms)
            finally:
                painter.end()
        areas = (data.get("areas") or {}).get("forbidAreaValue") or []
        if areas:
            res = float(data.get("resolution") or 0.05)
            x0 = float(data.get("x_min") or 0)
            y0 = float(data.get("y_min") or 0)
            h = int(data.get("height") or 0)
            painter = QPainter(img)
            try:
                painter.setRenderHint(QPainter.Antialiasing, True)
                painter.setPen(QPen(QColor(220, 38, 38, 230), 0.8))
                painter.setBrush(QBrush(QColor(220, 38, 38, 70)))
                for area in areas:
                    vs = [v for v in (area.get("vertexs") or [])
                          if len(v) >= 2]
                    if len(vs) < 3:
                        continue
                    poly = QPolygonF([
                        QPointF((float(vx) / 1000.0 - x0) / res,
                                h - 1 - (float(vy) / 1000.0 - y0) / res)
                        for vx, vy in vs])
                    painter.drawPolygon(poly)
            finally:
                painter.end()
        # 充电桩禁区/图标在 set_map 里按场景坐标绘制(随缩放保持清晰)
        return img

    # ── 坐标换算/拖动 ─────────────────────────────────────────────
    def _mm_to_scene(self, x_mm, y_mm):
        col = (float(x_mm) / 1000.0 - self._x0) / self._res
        row = (float(y_mm) / 1000.0 - self._y0) / self._res
        return QPointF(col, self._h - 1 - row)

    def _scene_to_mm(self, pt):
        x_mm = int(round((pt.x() * self._res + self._x0) * 1000.0))
        y_mm = int(round(((self._h - 1 - pt.y()) * self._res
                          + self._y0) * 1000.0))
        return x_mm, y_mm

    def _marker_moved(self, index):
        marker = self._markers.get(index)
        if marker is None:
            return
        item, txt = marker
        br = txt.boundingRect()
        txt.setPos(item.pos().x() - br.width() / 2,
                   item.pos().y() - br.height() / 2)
        x_mm, y_mm = self._scene_to_mm(item.pos())
        self.pointMoved.emit(index, x_mm, y_mm)

    def set_editable(self, editable):
        self._editable = bool(editable)
        flag = QGraphicsItem.GraphicsItemFlag.ItemIsMovable
        for item, _txt in self._markers.values():
            item.setFlag(flag, self._editable)
            item.setCursor(Qt.SizeAllCursor if self._editable
                           else Qt.ArrowCursor)

    def move_marker(self, index, xy_mm):
        """换点后把标记移到新坐标(测试中同步显示最终点位)。"""
        marker = self._markers.get(index)
        if marker is None:
            return
        item, _txt = marker
        item.setPos(self._mm_to_scene(int(xy_mm[0]), int(xy_mm[1])))

    def set_state(self, index, result):
        color = {"成功": "#16a34a", "失败": "#dc2626",
                 "跳过": "#d97706", "运行": "#2563eb"}.get(result, "#94a3b8")
        item = self._markers.get(index)
        if item is not None:
            item[0].setBrush(QBrush(QColor(color)))

    def _fit(self):
        if self._rect.isValid() and not self._rect.isEmpty():
            self.view.fitInView(self._rect, Qt.KeepAspectRatio)

    def _schedule_fit(self):
        # ★ 布局/显示完成后视图尺寸才最终生效; resizeEvent 里立即 fitInView
        #   拿到的还是旧 viewport(页面隐藏时 100x30) → 地图显示得很小。
        #   延迟到事件循环下一轮再适配(用户 2026-12-01: 打开后地图缩小的根因)。
        QTimer.singleShot(0, self._fit)

    def resizeEvent(self, ev):
        super().resizeEvent(ev)
        self._schedule_fit()

    def showEvent(self, ev):
        super().showEvent(ev)
        self._schedule_fit()


class RelocWorker(QThread):
    log_line = Signal(str)
    state = Signal(dict)
    finished_run = Signal(bool, str, str)      # 完成/摘要/结果目录

    def __init__(self, ip, count, pose_tol, nav_timeout, nav_retries,
                 parent=None, peer=None, targets=None, stream=None):
        super().__init__(parent)
        self._ip = ip
        self._count = count
        self._tol = pose_tol
        self._nav_timeout = nav_timeout
        self._retries = nav_retries
        self._peer = peer
        self._targets = ([(int(x), int(y)) for x, y in targets]
                         if targets else None)
        self._stream = stream
        self._stop = threading.Event()

    def stop(self):
        self._stop.set()

    def run(self):
        lock = None
        peer_paused = False
        try:
            lock = _acquire_lock(self._ip)
            # ★ 统一设备通道(用户 2026-12-01): 设备页推送流活着就直接复用,
            #   不再暂停/另开 libapos 会话; 没有共享流时才暂停设备页并自建。
            # 测试期间挂起设备页服务(只停它的轮询/看门狗, 不断流), 避免两边
            # 抢同一条推送会话; 推流活着就复用同一个句柄, 不另开会话。
            if self._peer is not None:
                try:
                    peer_paused = bool(self._peer.pause_param_stream())
                except Exception:
                    peer_paused = False
            if self._peer is not None:
                try:
                    use_stream, use_mcu = self._peer.test_io(self._stream)
                except Exception:
                    use_stream, use_mcu = pick_shared_io(self._stream)
            else:
                use_stream, use_mcu = pick_shared_io(self._stream)
            result, base, _report = run_relocation_test(
                self._ip, count=self._count, pose_tol=self._tol,
                nav_timeout=self._nav_timeout, nav_retries=self._retries,
                log_fn=self.log_line.emit, stop_event=self._stop,
                on_state=self.state.emit, targets=self._targets,
                stream=use_stream, mcu=use_mcu)
            summary = ("通过 %s / 失败 %s / 跳过 %s，通过率 %.1f%%"
                       % (result.get("passed", 0), result.get("failed", 0),
                          result.get("skipped", 0),
                          float(result.get("pass_rate") or 0) * 100))
            self.finished_run.emit(bool(result.get("completed")), summary, base)
        except Exception as e:
            self.finished_run.emit(False, "启动失败: %s" % e, "")
        finally:
            if peer_paused:
                try:
                    self._peer.resume_param_stream()
                except Exception:
                    pass
            if lock is not None:
                try:
                    _release_lock(lock)
                except Exception:
                    pass


class RelocMapWorker(QThread):
    """读取机器人当前地图(完整地图: 栅格 + 房间分区 + 禁区)。"""

    loaded = Signal(dict)
    unchanged = Signal(dict)     # 轻量 token 未变, 不重复下载整包
    failed = Signal(str)

    def __init__(self, ip, parent=None, peer=None, stream=None,
                 prev_token=None):
        super().__init__(parent)
        self._ip = ip
        self._peer = peer
        self._shared = stream
        self._prev_token = prev_token

    def run(self):
        try:
            # ★ token 也要在工作线程算(用户 2026-12-09 审核): map_token 里有
            #   GetMapInfo 服务调用和多次读文件, 放 UI 线程会卡住界面。
            token = None
            if self._shared is not None:
                try:
                    token = map_token(self._shared)
                except Exception:
                    token = None
            if self._prev_token and token and token == self._prev_token:
                self.unchanged.emit({"token": token})
                return
            # ★ 用户 2026-12-01 闪退排查: 统一走 fetch_map_isolated ——
            #   跨页面串行读取; 有共享推流时直接复用它(不再停流/另开会话),
            #   最近一次结果在 TTL 内复用, 不会和回调线程并发。
            map_data = fetch_map_isolated(self._ip, peer=self._peer,
                                          stream=self._shared)
            areas = (map_data or {}).get("areas") or {}
            meta = (map_data or {}).get("meta") or {}
            mapid = str(areas.get("mapId") or meta.get("map_id")
                        or meta.get("mapID") or "")
            self.loaded.emit({"map": map_data, "mapid": mapid, "token": token})
        except Exception as e:
            self.failed.emit(str(e))


class RelocationPage(QWidget):
    """只显示地图(自动生成的目标点位) + 运行日志; 点位数可编辑, 默认 30。"""

    runningChanged = Signal(bool)

    def __init__(self, device=None, parent=None):
        super().__init__(parent)
        self.device = device if device is not None else parent
        self.worker = None
        root = QVBoxLayout(self)
        root.setContentsMargins(10, 8, 10, 8)
        root.setSpacing(6)

        head = QHBoxLayout()
        title = QLabel("重定位测试")
        title.setStyleSheet("font-size:16px;font-weight:700;color:#1e293b;")
        head.addWidget(title)
        head.addSpacing(14)
        head.addWidget(QLabel("重定位点位"))
        self.count_spin = QSpinBox()
        self.count_spin.setRange(1, 100)
        self.count_spin.setValue(POINT_COUNT)
        self.count_spin.valueChanged.connect(self._on_count_changed)
        head.addWidget(self.count_spin)
        self.plan_btn = QPushButton("生成点位")
        self.plan_btn.setObjectName("chipBtn")
        self.plan_btn.setToolTip("读取当前地图并自动生成目标点位，"
                                 "可在地图上拖动调整，开始测试按最终点位执行")
        self.plan_btn.clicked.connect(self.plan_map)
        head.addWidget(self.plan_btn)
        head.addSpacing(8)
        self.start_btn = QPushButton("开始测试")
        self.start_btn.setObjectName("runBtn")
        self.start_btn.clicked.connect(self.start)
        self.stop_btn = QPushButton("停止")
        self.stop_btn.setObjectName("chipBtn")
        self.stop_btn.setEnabled(False)
        self.stop_btn.clicked.connect(self.stop)
        self.report_btn = QPushButton("打开测试报告目录")
        self.report_btn.setObjectName("chipBtn")
        self.report_btn.setToolTip("打开重定位测试报告目录")
        self.report_btn.clicked.connect(self._open_report_dir)
        head.addSpacing(10)
        head.addWidget(self.start_btn)
        head.addWidget(self.stop_btn)
        head.addSpacing(6)
        head.addWidget(self.report_btn)
        self.status = QLabel("")
        self.status.setStyleSheet("color:#475569;font-size:11px;")
        # ★ 读图失败时错误信息很长, QLabel 不换行会把整页/窗口撑得比屏幕还宽
        #   (用户 2026-12-08)。让状态栏在剩余宽度内换行, 不参与最小宽度计算。
        self.status.setWordWrap(True)
        self.status.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        self.status.setMinimumWidth(0)
        head.addWidget(self.status, 1)
        root.addLayout(head)

        # 主区域: 地图(自动生成的 30 个目标点位, 颜色=结果) + 运行日志
        self.map_view = RelocMapView()
        self.log_view = QPlainTextEdit()
        self.log_view.setReadOnly(True)
        self.log_view.setMaximumBlockCount(2000)
        self.log_view.setStyleSheet(
            "font-family:Consolas,'Microsoft YaHei';font-size:11px;")
        split = QSplitter(Qt.Vertical)
        split.addWidget(self.map_view)
        split.addWidget(self.log_view)
        split.setStretchFactor(0, 6)
        split.setStretchFactor(1, 1)
        split.setSizes([720, 120])
        root.addWidget(split, 1)
        self.map_view.pointMoved.connect(self._on_point_moved)
        self._points = []
        self._map_data = None
        self._map_ip = ""
        self._map_mapid = ""      # 当前显示地图的 mapID(变化时清旧点位)
        self._loading_ip = ""
        self._map_token = None    # 轻量地图标识: 没变化就不重复加载整包
        self._last_report_dir = ""   # 最近一次重定位测试的报告目录
        self._pending_points = False
        self._plan_user = False
        self.plan_worker = None
        if self.device is not None and hasattr(self.device,
                                               "connect_finished"):
            try:
                self.device.connect_finished.connect(
                    self._on_device_connected)
            except Exception:
                pass

    def showEvent(self, ev):
        """进入页面就刷新当前地图。

        ★ 用户 2026-12-08: 机器人重新建图/换图后, 页面不能一直用旧图。
          fetch_map_isolated 用 mapID/尺寸 token 判断是否变化 —— 地图没变
          时直接复用缓存, 不会重复拉整包。
        ★ 执行重定位测试期间不读图/不检测更新, 避免干扰正在跑的测试。
        """
        super().showEvent(ev)
        if self._ip() and not self.is_running():
            QTimer.singleShot(150, self.load_map)

    # ── 设备 ──
    def _ip(self):
        dev = self.device
        if dev is not None:
            ip = str(getattr(dev, "connected_ip", "") or "").strip()
            if ip:
                return ip
            try:
                ip = str(dev._selected_ip() or "").strip()
            except Exception:
                ip = ""
            if ip:
                return ip
        return ""

    def is_running(self):
        return self.worker is not None and self.worker.isRunning()

    # ── 运行 ──
    def start(self):
        if self.is_running():
            return
        ip = self._ip()
        if not ip:
            QMessageBox.warning(self, "未填写 IP",
                                "请先在右上角选择扫地机 IP。")
            return
        # ★ 只有点位确实属于当前这台设备的地图时才用它: 切换设备后地图
        #   还没读完(或读失败)时用旧点位, 会把上一台设备的坐标发给新机器人。
        targets = (list(self._points)
                   if (self._points and self._map_ip == ip) else None)
        self.log_view.clear()
        self.start_btn.setEnabled(False)
        self.stop_btn.setEnabled(True)
        self.plan_btn.setEnabled(False)
        self.count_spin.setEnabled(False)
        self.map_view.set_editable(False)
        self.status.setText("准备中…")
        shared = None
        try:
            if self.device is not None:
                shared = self.device.shared_stream()
        except Exception:
            shared = None
        self.worker = RelocWorker(
            ip, len(targets) if targets else self.count_spin.value(),
            POSE_TOL_M, NAV_TIMEOUT_S, NAV_RETRIES, parent=self,
            peer=self.device, targets=targets, stream=shared)
        self.worker.log_line.connect(self._append_log)
        self.worker.state.connect(self._on_state)
        self.worker.finished_run.connect(self._on_done)
        self.runningChanged.emit(True)
        self.worker.start()

    def stop(self):
        if self.worker is not None and self.worker.isRunning():
            self.worker.stop()
            self.stop_btn.setEnabled(False)
            self.status.setText("正在停止…")

    def shutdown(self):
        self.stop()
        from gui.qthread_safe import detach_running_thread
        for attr in ("worker", "plan_worker", "_map_thread"):
            t = getattr(self, attr, None)
            if t is not None and t.isRunning():
                # 卡在 SSH/网络超时时不再干等(以前关窗会无响应几十秒)
                detach_running_thread(t, 1500)

    def _append_log(self, msg):
        self.log_view.appendPlainText(
            "[%s] %s" % (time.strftime("%H:%M:%S"), str(msg)))

    def _on_state(self, ev):
        kind = ev.get("kind")
        if kind == "map":
            # 地图 + 最终目标点位(手动调整过的点原样回显)
            self._map_data = ev.get("map")
            # 这张地图是测试 worker 从它自己的 IP 读出来的
            self._map_ip = (getattr(self.worker, "_ip", "") or self._ip())
            self._points = [(int(x), int(y))
                            for x, y in (ev.get("points") or [])]
            self.map_view.set_map(self._map_data, self._points,
                                  editable=not self.is_running())
        elif kind == "point":
            # 结果只反映在地图标记颜色上(绿=通过/红=不通过/黄=跳过);
            # 区域不可达/跳过换点时, 标记跟着移到新的可达点位坐标
            idx = int(ev.get("index", 0))
            row = ev.get("row") or {}
            if (row.get("x") is not None and row.get("y") is not None
                    and 0 <= idx < len(self._points)):
                new_xy = (int(row["x"]), int(row["y"]))
                if new_xy != self._points[idx]:
                    self._points[idx] = new_xy
                    self.map_view.move_marker(idx, new_xy)
            self.map_view.set_state(idx, row.get("result") or "运行")
        elif kind == "status":
            self.status.setText(str(ev.get("text") or ""))

    # ── 地图/点位 ──
    def load_map(self, with_points=False, user=False):
        """读取机器人当前地图(完整地图+分区+禁区); 完成后按需生成点位。"""
        if self.is_running():
            return
        if self.plan_worker is not None and self.plan_worker.isRunning():
            return
        ip = self._ip()
        if not ip:
            self.status.setText("未连接扫地机，无法读取地图")
            return
        shared = None
        try:
            if self.device is not None:
                shared = self.device.shared_stream()
        except Exception:
            shared = None
        # ★ 地图没更新就不重复下载整包(用户 2026-12-08): token 在工作线程里比,
        #   UI 线程不再同步调 map_token(2026-12-09 审核)。
        self._plan_user = bool(user)
        self._pending_points = bool(with_points)
        self._loading_ip = ip
        self.plan_btn.setEnabled(False)
        self.status.setText("正在读取地图…")
        self.plan_worker = RelocMapWorker(ip, parent=self, peer=self.device,
                                          stream=shared,
                                          prev_token=self._map_token)
        self.plan_worker.loaded.connect(self._on_map_loaded)
        self.plan_worker.unchanged.connect(self._on_map_unchanged)
        self.plan_worker.failed.connect(self._on_plan_failed)
        self.plan_worker.finished.connect(self._on_plan_done)
        self.plan_worker.start()

    def _on_map_unchanged(self, _ev):
        """地图 token 没变: 不重读整包, 需要时按现有地图重新生成点位."""
        if getattr(self, "_pending_points", False):
            self._generate_points()
        else:
            self.status.setText("地图未变化，沿用当前地图")

    def plan_map(self):
        """生成点位: 先重读地图(带 token 缓存), 再按当前地图生成点位."""
        if self.is_running():
            return
        # ★ 用户 2026-12-08: 机器人地图可能已变, 不能直接拿页面里的旧图
        self.load_map(with_points=True, user=True)

    def _on_map_loaded(self, ev):
        new_mapid = str(ev.get("mapid") or "")
        old_mapid = str(getattr(self, "_map_mapid", "") or "")
        changed = bool(old_mapid and new_mapid and old_mapid != new_mapid)
        self._map_data = ev.get("map")
        self._map_ip = self._loading_ip or self._ip()
        self._map_mapid = new_mapid or old_mapid
        # token 由工作线程算好带回, 这里不再同步访问设备
        self._map_token = ev.get("token")
        self._append_log("[地图] 已加载 mapID %s (%sx%s)"
                         % (ev.get("mapid") or "?",
                            (self._map_data or {}).get("width"),
                            (self._map_data or {}).get("height")))
        if changed:
            self._points = []
            self._append_log("[地图] 地图已变化(mapID %s → %s)，旧点位已清空"
                             % (old_mapid, new_mapid))
        if self._pending_points:
            self._generate_points()
        elif self._points and not changed:
            # 地图没变: 保留用户拖好的点位, 只刷新底图
            self.map_view.set_map(self._map_data, self._points, editable=False)
            self.status.setText("地图已刷新")
        else:
            self._points = []
            self.map_view.set_map(self._map_data, [], editable=False)
            self.status.setText("地图已加载，点「生成点位」生成目标点位")

    def _generate_points(self):
        """按当前地图自动生成点位(不重新读地图)。"""
        if not self._map_data:
            return
        self._points = [(int(x), int(y)) for x, y in plan_points(
            self._map_data, self.count_spin.value())]
        if not self._points:
            self.status.setText(
                "地图里没有可用的房间自由点(请确认已建图/分区)")
            return
        self.map_view.set_map(self._map_data, self._points, editable=True)
        self.status.setText("已生成 %d 个点位，可拖动调整"
                            % len(self._points))
        self._append_log("[点位] 已生成 %d 个目标点位，可拖动调整"
                         % len(self._points))

    def _on_plan_failed(self, msg):
        # 读失败/地图被删: 清 token, 下次进入页面要重新尝试
        self._map_token = None
        if str(msg or "").strip() == NO_MAP_MESSAGE:
            self.status.setText(NO_MAP_MESSAGE)
            if self._plan_user:
                QMessageBox.information(
                    self, NO_MAP_MESSAGE,
                    "机器人当前没有可用地图，请先建图。")
            return
        self.status.setText("读取地图失败: %s" % msg)
        if self._plan_user:
            QMessageBox.warning(self, "读取地图失败", msg)

    def _on_plan_done(self):
        self.plan_btn.setEnabled(True)

    def _on_device_connected(self, ok, ip, err=""):
        if not ok or self.is_running():
            return
        if self._map_ip and self._map_ip != ip:
            # ★ 换了设备: 旧设备的点位/地图立即作废, 避免地图还没读完
            #   (或读失败)时点「开始」把旧坐标发给新机器人。
            self._points = []
            self._map_data = None
            self._map_mapid = ""
            self._map_token = None
            self.map_view.set_map(None, [])
        # ★ 同一台设备重连后地图也可能已变(重新建图): 一律刷新
        self.load_map()

    def _on_count_changed(self, _value):
        """改点位数后重新生成(仅在已经生成过点位时)。"""
        if self.is_running() or self._map_data is None or not self._points:
            return
        self._generate_points()

    def _on_point_moved(self, idx, x_mm, y_mm):
        """拖动点位后更新最终点位(开始测试按这份点位执行)。"""
        if self.is_running() or not (0 <= idx < len(self._points)):
            return
        self._points[idx] = (int(x_mm), int(y_mm))
        self.status.setText("点 %d 已调整: (%d, %d)mm"
                            % (idx + 1, x_mm, y_mm))

    def _report_dir(self):
        """最近一次报告目录; 还没跑过就用重定位报告根目录."""
        if self._last_report_dir and os.path.isdir(self._last_report_dir):
            return self._last_report_dir
        return os.path.join(driver.BASE_DIR, "reports",
                            driver.REPORT_SUBDIRS["reloc"])

    def _open_report_dir(self):
        """打开重定位测试报告目录(与灯显/续航页一致, 用户 2026-12-09)."""
        d = self._report_dir()
        try:
            os.makedirs(d, exist_ok=True)
        except OSError:
            pass
        if os.path.isdir(d):
            QDesktopServices.openUrl(QUrl.fromLocalFile(d))
            self._append_log("[报告] 已打开目录: %s" % d)
        else:
            self._append_log("[提示] 报告目录不存在: %s" % d)

    def _on_done(self, ok, summary, base):
        # 测试可能换过/重存过地图, 清掉跨页面地图缓存, 下次预览读最新的
        try:
            from core.apos.map_data import invalidate_shared_map
            invalidate_shared_map(self._ip())
        except Exception:
            pass
        self.start_btn.setEnabled(True)
        self.stop_btn.setEnabled(False)
        self.plan_btn.setEnabled(True)
        self.count_spin.setEnabled(True)
        self.map_view.set_editable(True)
        self.status.setText(summary)
        self.runningChanged.emit(False)
        if base:
            self._last_report_dir = base
            self._append_log("[报告] %s" % base)


class RelocCloseFilter(QObject):
    """关窗时如果重定位测试在跑，先确认并正常停止线程。"""

    def __init__(self, page, parent=None):
        super().__init__(parent)
        self.page = page

    def eventFilter(self, obj, event):
        if (event.type() == QEvent.Close and self.page.is_running()
                and obj is self.page.window()):
            if QMessageBox.question(
                    obj, "重定位测试正在运行",
                    "重定位测试正在运行，停止并退出?") != QMessageBox.Yes:
                event.ignore()
                return True
            self.page.shutdown()
        return False
