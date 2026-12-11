# -*- coding: utf-8 -*-
"""回充测试页: 点位示意图 + 30 个用例(10 点位 x 前/左/右)。

点位图是固定 3x5m 环境示意图(不依赖机器人地图): 基站在 5m 墙中央,
每个点位 3 个机器人图标(左/前/右), 颜色按该朝向的回充结果更新。
"""
import math
import os
import threading
import time
from collections import deque

from PySide6.QtCore import (QPointF, QRectF, Qt, QThread, QTimer, QUrl,
                            Signal)
from PySide6.QtGui import (QColor, QDesktopServices, QFont, QPainter,
                           QPalette, QPen, QPolygonF)
from PySide6.QtWidgets import (QHBoxLayout, QHeaderView, QLabel,
                               QPlainTextEdit, QPushButton,
                               QSpinBox, QSplitter, QTableWidget,
                               QTableWidgetItem, QVBoxLayout, QWidget)
from gui.card_messagebox import QMessageBox

from core.apos.status import CHARGING_STATUSES
from core.driver import BASE_DIR, REPORT_SUBDIRS
from core.apos.test_runtime import pick_shared_io
from core.recharge import (ANGLES, COLLI_PATHS, DISTS, IR_DATA_PATHS,
                           ORIENTS, TIMEOUT_REASON, run_recharge_test)

ROOM_W, ROOM_H = 5.0, 3.0              # m
PASS_COLOR = QColor("#22c55e")
FAIL_COLOR = QColor("#ef4444")
WAIT_COLOR = QColor("#cbd5e1")
RUN_COLOR = QColor("#f59e0b")       # 测试中: 黄色(与 ORANGE 一致)
ORANGE = QColor("#f59e0b")
TXT = QColor("#1e293b")
SUB = QColor("#64748b")

class BaseLightStatus:
    """点位图/红外图共用的基站灯状态: 灰=未测试, 黄=测试中, 绿=充电."""

    def __init__(self):
        self.charging = False
        self.testing = False

    def set(self, charging=None, testing=None):
        changed = False
        if charging is not None and bool(charging) != self.charging:
            self.charging = bool(charging)
            changed = True
        if testing is not None and bool(testing) != self.testing:
            self.testing = bool(testing)
            changed = True
        return changed

    def color(self):
        if self.testing:
            return ORANGE
        return PASS_COLOR if self.charging else WAIT_COLOR

#: 回充红外 8 路接收头的 data 是 **CDB 信号位图**, 不是信号强度。
#: 位定义来自 AutopackDebugger 的 WPFCommonHelp.IrSignalDisplay 构造函数
#: (2026-12-02 反编译确认): data = CDB 位或运算结果, 可同时有多个方向。
IR_DIRECTION_BITS = (
    (0x01, "中近"),
    (0x02, "右中"),
    (0x04, "左中"),
    (0x08, "右"),
    (0x10, "左"),
    (0x20, "最近"),
    (0x40, "集尘桶"),
    (0x80, "远近"),
)

#: 8 路红外接收头路径从 core.recharge 复用


def decode_ir_direction(value):
    """把 /IrRecv*/Data 的 8 位 CDB 位图翻译成 AP 的中文方向名。

    例: 0x82 = 右中|远近 -> "右中·远近"; 0x00/None -> ""。
    """
    if value is None:
        return ""
    try:
        mask = int(value) & 0xFF
    except (TypeError, ValueError):
        return ""
    return "·".join(name for bit, name in IR_DIRECTION_BITS if mask & bit)


def case_key(angle, dist, orient):
    return (float(angle), float(dist), str(orient))


class RechargeMapView(QWidget):
    """3x5m 环境点位示意图(每点 3 个朝向, 实时着色)."""

    def __init__(self, parent=None, base_light=None):
        super().__init__(parent)
        self.base_light = base_light or BaseLightStatus()
        self._status = {}          # key -> None/True/False/"run"
        self._current = None
        self.setMinimumSize(420, 300)

    def is_testing(self):
        return (self._current is not None
                or any(s == "run" for s in self._status.values()))

    def _sync_testing(self):
        self.base_light.set(testing=self.is_testing())

    def set_status(self, angle, dist, orient, status):
        self._status[case_key(angle, dist, orient)] = status
        self._sync_testing()
        self.update()

    def set_current(self, angle, dist, orient):
        self._current = case_key(angle, dist, orient)
        self.update()

    def clear_current(self):
        self._current = None
        self.update()
        self._sync_testing()
        self.update()

    def clear(self):
        self._status = {}
        self._current = None
        self._sync_testing()
        self.update()

    def _point_xy(self, angle, dist, ox, oy, scale, wall_inset=0.0):
        # 基站画在顶部、机器人朝下(房间内), 机器人左侧=画面右侧:
        # 所以 0° 在右、180° 在左, 与 0=基站左侧 / 180=基站右侧一致
        rad = math.radians(angle)
        y = oy + math.sin(rad) * dist * scale
        if angle in (0, 180):
            # 0°/180° 本身和基站同一水平线, 只留出图标半径, 尽量贴墙
            y += wall_inset
        return QPointF(ox + 2.5 * scale + math.cos(rad) * dist * scale, y)

    def paintEvent(self, ev):
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        w, h = self.width(), self.height()

        top_pad = 30
        bottom_pad = 6
        # 尽量用满左右空间(用户 2026-12-02: 点位图还能再放大)
        scale = min((w - 24) / ROOM_W, (h - top_pad - bottom_pad) / ROOM_H)
        scale = max(40.0, scale)
        room_w, room_h = ROOM_W * scale, ROOM_H * scale
        # 房间靠右贴住信号图, 左侧余量放图例/汇总, 不再留一条大空白
        ox = max(12.0, w - room_w - 14.0)
        # 宽高比受宽度限制时, 房间在卡片内垂直居中, 避免底部大片留白
        oy = top_pad + max(0.0, (h - top_pad - bottom_pad - room_h) / 2.0)
        dock = QPointF(ox + room_w / 2, oy)

        # 卡片铺满点位图面板, 避免和右侧信号图之间出现一条很宽的空白
        p.setPen(QPen(QColor("#e2e8f0"), 1))
        p.setBrush(QColor("#ffffff"))
        p.drawRoundedRect(QRectF(0.5, 0.5, w - 1, h - 1), 8, 8)

        # 房间与 5m 墙
        p.setPen(QPen(QColor("#cbd5e1"), 1.5))
        p.setBrush(QColor("#ffffff"))
        p.drawRoundedRect(QRectF(ox, oy, room_w, room_h), 6, 6)
        p.setPen(Qt.NoPen)
        p.setBrush(QColor("#e2e8f0"))
        p.drawRect(QRectF(ox, oy - 10, room_w, 10))
        f = QFont("Microsoft YaHei UI")
        f.setPixelSize(10)
        p.setFont(f)
        p.setPen(SUB)
        p.drawText(QRectF(ox, oy - 28, room_w, 18),
                   Qt.AlignLeft | Qt.AlignVCenter, "5 m 墙（基站居中）")

        # 图例/汇总: 房间右侧贴信号图后, 左侧余量用来放图例和统计
        fm = p.fontMetrics()
        items = (("通过", PASS_COLOR), ("未通过", FAIL_COLOR),
                 ("未测", WAIT_COLOR))
        tested = [s for s in self._status.values()
                  if s is not None and s != "run"]
        passed = sum(1 for s in tested if s is True)
        failed = sum(1 for s in tested if s is False)
        total = len(ANGLES) * len(DISTS) * len(ORIENTS)
        if ox >= 80:
            lx0, ly0 = 20, oy + 8
            for i, (txt, col) in enumerate(items):
                y = ly0 + i * 20
                p.setBrush(col)
                p.setPen(Qt.NoPen)
                p.drawEllipse(QPointF(lx0, y), 4, 4)
                p.setPen(SUB)
                p.drawText(QRectF(lx0 + 10, y - 8, 64, 16),
                           Qt.AlignLeft | Qt.AlignVCenter, txt)
            sy = ly0 + len(items) * 20 + 8
            p.setPen(SUB)
            p.drawText(QRectF(lx0 - 4, sy, 80, 14),
                       Qt.AlignLeft | Qt.AlignVCenter,
                       "已测 %d/%d" % (len(tested), total))
            p.setPen(PASS_COLOR)
            p.drawText(QRectF(lx0 - 4, sy + 18, 80, 14),
                       Qt.AlignLeft | Qt.AlignVCenter, "通过 %d" % passed)
            p.setPen(FAIL_COLOR)
            p.drawText(QRectF(lx0 - 4, sy + 36, 80, 14),
                       Qt.AlignLeft | Qt.AlignVCenter, "未通过 %d" % failed)
        else:
            widths = [12 + fm.horizontalAdvance(txt) for txt, _ in items]
            gap = 12
            lx = ox + room_w - (sum(widths) + gap * (len(items) - 1))
            ly = oy - 20
            for (txt, col), iw in zip(items, widths):
                p.setBrush(col)
                p.setPen(Qt.NoPen)
                p.drawEllipse(QPointF(lx + 4, ly), 4, 4)
                p.setPen(SUB)
                p.drawText(QRectF(lx + 10, ly - 8, iw, 16),
                           Qt.AlignLeft | Qt.AlignVCenter, txt)
                lx += iw + gap

        # 点位图上的扫地机图标等比例放大(用户 2026-12-02)
        r = max(9.5, min(18.0, scale * 0.088))
        compact = scale < 130
        wall_inset = r + 2

        # 先画点位虚线; 基站随后绘制, 盖在虚线上方, 不被线挡住
        for angle in ANGLES:
            for dist in DISTS:
                pos = self._point_xy(angle, dist, ox, oy, scale,
                                     wall_inset=wall_inset)
                p.setPen(QPen(QColor(148, 163, 184, 150), 1, Qt.DashLine))
                p.drawLine(dock, pos)

        # 基站
        dw, dh = 64, 20
        p.setPen(Qt.NoPen)
        p.setBrush(QColor("#334155"))
        p.drawRoundedRect(QRectF(dock.x() - dw / 2, dock.y() - dh / 2,
                                 dw, dh), 5, 5)
        # 基站灯: 灰=未测试, 黄=测试中, 绿=充电; 白边让颜色在深色基站上更清楚
        p.setPen(QPen(QColor("#ffffff"), 1))
        p.setBrush(self.base_light.color())
        p.drawEllipse(QPointF(dock.x() - 22, dock.y()), 4, 4)
        p.drawEllipse(QPointF(dock.x() + 22, dock.y()), 4, 4)
        p.setPen(QColor("#ffffff"))
        p.drawText(QRectF(dock.x() - dw / 2, dock.y() - dh / 2, dw, dh),
                   Qt.AlignCenter, "基站")

        # 点位图上的扫地机图标等比例放大(用户 2026-12-02)
        ref = QPointF(dock.x(), dock.y() + r + 14)
        self._robot(p, WAIT_COLOR, None, ref, math.pi / 2, r)
        p.setPen(SUB)
        p.drawText(QRectF(ref.x() - 40, ref.y() + r + 2, 80, 14),
                   Qt.AlignHCenter, "在桩机器人")

        for angle in ANGLES:
            for dist in DISTS:
                pos = self._point_xy(angle, dist, ox, oy, scale,
                                     wall_inset=wall_inset)
                statuses = [self._status.get(case_key(angle, dist, o))
                            for o, _ in ORIENTS]
                tested = [s for s in statuses if s is not None]
                agg = sum(1 for s in tested if s is True)
                testing_pt = (
                    any(self._current == case_key(angle, dist, o)
                        for o, _ in ORIENTS)
                    or any(s == "run" for s in statuses))
                for i, (orient, delta) in enumerate(ORIENTS):
                    cx = pos.x() + (i - 1) * (r * 2 + 3)
                    is_current = self._current == case_key(angle, dist, orient)
                    self._robot(
                        p, ORANGE if is_current else self._color(statuses[i]),
                        "run" if is_current else statuses[i],
                        QPointF(cx, pos.y()),
                        math.pi / 2 + math.radians(delta), r)
                    if is_current:
                        p.setBrush(Qt.NoBrush)
                        p.setPen(QPen(RUN_COLOR, 1.5))
                        p.drawEllipse(QPointF(cx, pos.y()), r + 4, r + 4)
                    if not compact:
                        p.setPen(SUB)
                        p.drawText(QRectF(cx - 10, pos.y() + r + 1, 20, 11),
                                   Qt.AlignHCenter, orient)
                label = "%d° %.0fm" % (angle, dist)
                ly = pos.y() + r + (3 if compact else 13)
                if testing_pt:
                    color = ORANGE
                    text = "%s · 测试中" % label
                elif tested:
                    color = (PASS_COLOR if agg == len(tested) == 3
                             else FAIL_COLOR if agg == 0 else ORANGE)
                    text = "%s · %d/3" % (label, agg)
                else:
                    color = SUB
                    text = label
                p.setPen(color)
                p.drawText(QRectF(pos.x() - 60, ly, 120, 14),
                           Qt.AlignHCenter, text)

        p.end()

    @staticmethod
    def _color(status):
        if status == "run":
            return RUN_COLOR
        return {True: PASS_COLOR, False: FAIL_COLOR}.get(status, WAIT_COLOR)

    @staticmethod
    def _robot(p, c, status, center, heading, r):
        tested = status not in (None,)
        body = QColor("#ffffff") if status is None else c
        edge = c if status is not None else QColor("#94a3b8")
        p.setBrush(body)
        p.setPen(QPen(edge, 1.2))
        p.drawEllipse(center, r, r)
        qt_deg = -math.degrees(heading)
        arc_r = max(1.0, r - 1.0)
        p.setBrush(Qt.NoBrush)
        p.setPen(QPen(QColor("#ffffff") if tested else QColor("#334155"),
                      1.6, Qt.SolidLine, Qt.RoundCap))
        p.drawArc(QRectF(center.x() - arc_r, center.y() - arc_r,
                         2 * arc_r, 2 * arc_r),
                  int((qt_deg - 42) * 16), int(84 * 16))
        p.setBrush(QColor("#ffffff"))
        p.setPen(QPen(edge, 0.8))
        p.drawEllipse(center, max(2.0, r * 0.34), max(2.0, r * 0.34))
        ux, uy = math.cos(heading), math.sin(heading)
        px, py = -uy, ux
        tip = QPointF(center.x() + ux * (r + 2.6),
                      center.y() + uy * (r + 2.6))
        b1 = QPointF(center.x() + ux * r + px * 2.6,
                     center.y() + uy * r + py * 2.6)
        b2 = QPointF(center.x() + ux * r - px * 2.6,
                     center.y() + uy * r - py * 2.6)
        p.setBrush(QColor("#ffffff") if tested else QColor("#94a3b8"))
        p.setPen(QPen(edge, 0.6) if not tested else Qt.NoPen)
        p.drawPolygon(QPolygonF([tip, b1, b2]))


class SignalChart(QWidget):
    """小型双通道实时信号图(滚动窗口): 红外对桩 / 碰撞触发。

    执行流程每次读到信号就 add_sample(左, 右); 为空时显示等待提示。
    """

    MAXLEN = 180

    def __init__(self, title, y_max, colors, parent=None):
        super().__init__(parent)
        self.title = title
        self.y_max = float(y_max)
        self.colors = colors
        self.samples = deque(maxlen=self.MAXLEN)
        self.setMinimumSize(200, 110)

    def add_sample(self, left, right):
        try:
            self.samples.append((float(left), float(right)))
        except (TypeError, ValueError):
            return
        self.update()

    def clear(self):
        self.samples.clear()
        self.update()

    def _value_text(self, v):
        if self.y_max <= 1.0:
            return "触发" if v >= 0.5 else "未触发"
        return "%d" % round(v)

    def _xy(self, plot, idx, value):
        ratio = idx / float(self.MAXLEN - 1)
        v = min(max(float(value), 0.0), self.y_max)
        return (plot.left() + plot.width() * ratio,
                plot.bottom() - plot.height() * v / self.y_max)

    def paintEvent(self, ev):
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        w, h = self.width(), self.height()
        p.setPen(QPen(QColor("#e2e8f0"), 1))
        p.setBrush(QColor("#ffffff"))
        p.drawRoundedRect(QRectF(0.5, 0.5, w - 1, h - 1), 8, 8)

        f = QFont("Microsoft YaHei UI")
        f.setPixelSize(11)
        p.setFont(f)
        p.setPen(TXT)
        p.drawText(QRectF(12, 7, w - 24, 18),
                   Qt.AlignLeft | Qt.AlignVCenter, self.title)

        # 右上角: 图例 + 当前值
        lf = QFont("Microsoft YaHei UI")
        lf.setPixelSize(9)
        p.setFont(lf)
        fm = p.fontMetrics()
        names = ("左", "右")
        vals = self.samples[-1] if self.samples else (None, None)
        parts = []
        for i, name in enumerate(names):
            txt = name + (" %s" % self._value_text(vals[i])
                          if vals[i] is not None else "")
            parts.append((name, txt))
        widths = [8 + fm.horizontalAdvance(t) for _n, t in parts]
        x = w - 12 - (sum(widths) + 10)
        for i, (_n, txt) in enumerate(parts):
            p.setBrush(self.colors[i])
            p.setPen(Qt.NoPen)
            p.drawEllipse(QPointF(x + 3, 16), 3, 3)
            p.setPen(SUB)
            p.drawText(QRectF(x + 8, 8, widths[i], 16),
                       Qt.AlignLeft | Qt.AlignVCenter, txt)
            x += widths[i] + 10

        plot = QRectF(14, 30, w - 28, h - 42)
        if plot.width() <= 0 or plot.height() <= 0:
            p.end()
            return
        p.setPen(QPen(QColor(148, 163, 184, 70), 1, Qt.DashLine))
        for i in range(1, 4):
            y = plot.top() + plot.height() * i / 4.0
            p.drawLine(QPointF(plot.left(), y), QPointF(plot.right(), y))
        if self.y_max > 1.0:
            p.setPen(SUB)
            p.drawText(QRectF(plot.left(), plot.top() - 1, 30, 12),
                       Qt.AlignLeft, "%d" % int(self.y_max))
            p.drawText(QRectF(plot.left(), plot.bottom() - 12, 20, 12),
                       Qt.AlignLeft, "0")

        if not self.samples:
            p.setPen(SUB)
            p.drawText(plot, Qt.AlignCenter, "等待测试数据…")
            p.end()
            return

        for i, color in enumerate(self.colors):
            p.setPen(QPen(color, 1.6))
            last = None
            for idx, sample in enumerate(self.samples):
                x, y = self._xy(plot, idx, sample[i])
                if last is not None:
                    if self.y_max <= 1.0:
                        # 0/1 信号画成阶梯线, 触发时刻更直观
                        p.drawLine(QPointF(last[0], last[1]), QPointF(x, last[1]))
                        p.drawLine(QPointF(x, last[1]), QPointF(x, y))
                    else:
                        p.drawLine(QPointF(last[0], last[1]), QPointF(x, y))
                last = (x, y)
        p.end()


def draw_robot_icon(p, cx, cy, R, front_away=False):
    """统一的扫地机俯视图标: 圆盘 + 前保险杠 + LDS 雷达 + 车头箭头."""
    p.setPen(QPen(QColor("#cbd5e1"), 1.5))
    p.setBrush(QColor("#ffffff"))
    p.drawEllipse(QPointF(cx, cy), R - 5, R - 5)
    p.save()
    p.translate(cx, cy)
    if front_away:
        p.rotate(180)
    br = max(10.0, R - 10)
    p.setPen(QPen(QColor("#475569"), max(3.0, R * 0.075),
                  Qt.SolidLine, Qt.RoundCap))
    p.setBrush(Qt.NoBrush)
    p.drawArc(QRectF(-br, -br, 2 * br, 2 * br), 30 * 16, 120 * 16)
    # LDS 激光雷达在机体正中央
    p.setPen(Qt.NoPen)
    p.setBrush(QColor("#334155"))
    p.drawEllipse(QPointF(0, 0), R * 0.20, R * 0.20)
    p.setBrush(QColor("#94a3b8"))
    p.drawEllipse(QPointF(0, 0), R * 0.10, R * 0.10)
    p.setBrush(QColor("#334155"))
    p.drawPolygon(QPolygonF([
        QPointF(0, -R * 0.64), QPointF(-R * 0.16, -R * 0.36),
        QPointF(R * 0.16, -R * 0.36)]))
    p.restore()


class RechargeIrView(QWidget):
    """红外对桩信号示意图: 机器人前四/后二/侧二共 8 路接收头(实时).

    前方从左到右: 左 / 左中 / 右中 / 右; 后方: 左后 / 右后;
    另有左2/右2(第二组接收). 数据来自 /IrRecv*/Data。
    """

    title = "红外对桩信号"
    #: 与 set_signals 参数顺序一致
    #: APOS 全部 8 路 IrRecv* (机器人暂时收不到时为 0, 不代表没有)
    NAMES = ("前左", "左中", "右中", "前右",
             "后左", "后右", "左2", "右2")

    def __init__(self, parent=None, base_light=None):
        super().__init__(parent)
        self.base_light = base_light or BaseLightStatus()
        self.values = (None,) * 8
        self.active_mask = 0          # 当前收到的 8 位 CDB 方向位图
        self.front_away = False       # True = 车尾朝基站(后回充)
        self._phase = 0.0
        self._timer = QTimer(self)
        self._timer.setInterval(120)
        self._timer.timeout.connect(self._tick)
        self.setMinimumSize(200, 180)

    def set_signals(self, left=None, front_left=None, front_right=None,
                    right=None, back_left=None, back_right=None,
                    left_two=None, right_two=None):
        self.values = tuple(None if v is None else float(v)
                            for v in (left, front_left, front_right, right,
                                      back_left, back_right,
                                      left_two, right_two))
        self._update_mask()
        self._sync_timer()
        self.update()

    def _update_mask(self):
        """前回充用前四路、后回充用后两路, 取并集作为 8 位方向灯。"""
        def masks(idxs):
            out = []
            for i in idxs:
                v = self.values[i]
                if v is not None and v > 0:
                    try:
                        out.append(int(v) & 0xFF)
                    except (TypeError, ValueError):
                        pass
            return out

        front = masks(range(0, 4))
        rear = masks((4, 5))
        second = masks((6, 7))
        if front and not rear:
            self.front_away = False
            self.active_mask = self._or(front)
        elif rear and not front:
            self.front_away = True
            self.active_mask = self._or(rear)
        elif front and rear:
            # 过渡瞬间两边都收到: 选接收头更多的一侧; 一样则保持当前朝向
            if len(front) > len(rear):
                self.front_away = False
                self.active_mask = self._or(front)
            elif len(rear) > len(front):
                self.front_away = True
                self.active_mask = self._or(rear)
            else:
                self.active_mask = self._or(
                    front if not self.front_away else rear)
        elif second:
            self.active_mask = self._or(second)
        else:
            self.active_mask = 0

    @staticmethod
    def _or(values):
        out = 0
        for v in values:
            out |= int(v) & 0xFF
        return out

    def set_front_away(self, front_away):
        """显式指定朝向: True=车尾朝基站(后回充), False=车头朝基站."""
        self.front_away = bool(front_away)
        self.update()

    def clear(self):
        self.values = (None,) * 8
        self.active_mask = 0
        self.front_away = False
        self._timer.stop()
        self.update()

    def _sync_timer(self):
        if self.active_mask:
            if not self._timer.isActive():
                self._timer.start()
        else:
            self._timer.stop()

    def _tick(self):
        self._phase = (self._phase + 3.0) % 100.0
        self.update()

    #: 只有 4 个是真正的方位灯: (位值, 名称, 角度, 颜色); 角度 0°=右, 90°=上
    DIR_RING = (
        (0x10, "左", 170, QColor("#2563eb")),
        (0x04, "左中", 120, QColor("#2563eb")),
        (0x02, "右中", 60, QColor("#f59e0b")),
        (0x08, "右", 10, QColor("#f59e0b")),
    )
    #: 距离/功能信号不是方位, 放在扫地机旁边: (位值, 名称, 颜色)
    STATUS = (
        (0x01, "中近", QColor("#10b981")),
        (0x20, "最近", QColor("#10b981")),
        (0x80, "远近", QColor("#10b981")),
        (0x40, "集尘桶", QColor("#8b5cf6")),
    )
    #: 基站→扫地机双通道 4 段色灯: 只表示非方位信号
    #: (左/左中/右中/右 由扫地机上的 4 个方位灯表示)
    BAR_BITS = (
        (0x01, QColor("#10b981")),   # 中近
        (0x20, QColor("#10b981")),   # 最近
        (0x80, QColor("#10b981")),   # 远近
        (0x40, QColor("#8b5cf6")),   # 集尘桶
    )

    def _channel_masks(self):
        """双通道原始位图: 后回充取后左/后右, 前回充按左两路/右两路合并."""
        def m(i):
            v = self.values[i]
            try:
                return int(v) & 0xFF if v is not None and v > 0 else 0
            except (TypeError, ValueError):
                return 0

        if self.front_away:
            return m(4), m(5)
        left = m(0) | m(1)
        right = m(2) | m(3)
        if left or right:
            return left, right
        return m(6), m(7)

    def paintEvent(self, ev):
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        w, h = self.width(), self.height()
        p.setPen(QPen(QColor("#e2e8f0"), 1))
        p.setBrush(QColor("#ffffff"))
        p.drawRoundedRect(QRectF(0.5, 0.5, w - 1, h - 1), 8, 8)

        f = QFont("Microsoft YaHei UI")
        f.setPixelSize(11)
        p.setFont(f)
        p.setPen(TXT)
        p.drawText(QRectF(12, 7, w - 24, 18),
                   Qt.AlignLeft | Qt.AlignVCenter, self.title)

        # 基站固定在上方; 机器人图标在下方, 后回充时自动转 180°
        bx, by = w * 0.40, 38
        cx = bx
        # 扫地机图标再放大(用户 2026-12-02), 同时给右侧状态灯留空间
        # 保持原有面板尺寸, 只把面板内的内容尽量放大
        R = max(28.0, min(64.0, w * 0.18, (h - 64) * 0.36))
        # 基站/扫地机整体下移, 避开标题"红外对桩信号"
        cy = max(R + 60.0, h - R - 4.0)

        # 基站→扫地机: 双通道 8 段色灯(替代原来的虚线)
        left_mask, right_mask = self._channel_masks()
        bar_top = by + 12
        bar_bottom = cy - R + 1
        span = max(12.0, bar_bottom - bar_top)
        gap = 2.0
        seg_h = max(2.0, (span - gap * (len(self.BAR_BITS) - 1))
                    / float(len(self.BAR_BITS)))
        # 两条灯道再往中间靠
        for lane_x, mask in ((cx - 8, left_mask), (cx + 8, right_mask)):
            p.setPen(QPen(QColor("#e2e8f0"), 1))
            p.setBrush(QColor("#f8fafc"))
            p.drawRoundedRect(QRectF(lane_x - 4, bar_top - 1,
                                     8, span + 2), 3, 3)
            y = bar_top
            for bit, color in self.BAR_BITS:
                on = bool(mask & bit)
                p.setPen(Qt.NoPen)
                p.setBrush(color if on else QColor("#e2e8f0"))
                p.drawRoundedRect(QRectF(lane_x - 3, y, 6, seg_h), 1.5, 1.5)
                y += seg_h + gap

        # 基站
        bw, bh = 72, 22
        p.setPen(Qt.NoPen)
        p.setBrush(QColor("#334155"))
        p.drawRoundedRect(QRectF(bx - bw / 2, by - bh / 2, bw, bh), 5, 5)
        p.setPen(QColor("#ffffff"))
        p.drawText(QRectF(bx - bw / 2, by - bh / 2, bw, bh),
                   Qt.AlignCenter, "基站")
        # 基站灯与回充点位图一致: 灰=未测试, 黄=测试中, 绿=充电
        p.setPen(QPen(QColor("#ffffff"), 1))
        p.setBrush(self.base_light.color())
        p.drawEllipse(QPointF(bx - 20, by), 4, 4)
        p.drawEllipse(QPointF(bx + 20, by), 4, 4)

        # 扫地机上方只画 4 个真正的方位灯: 左 / 左中 / 右中 / 右
        ring = QRectF(cx - R, cy - R, 2 * R, 2 * R)
        lf = QFont("Microsoft YaHei UI")
        lf.setPixelSize(8)
        p.setFont(lf)
        # 先画 4 个方位文字的底色/文字, 再画灯弧 —— 灯弧显示在文字上方,
        # 不会被文字的白色底盖住(用户 2026-12-02)
        for bit, name, ang, color in self.DIR_RING:
            on = bool(self.active_mask & bit)
            rad = math.radians(ang)
            lx = cx + (R + 13) * math.cos(rad)
            ly = cy - (R + 13) * math.sin(rad)
            p.setPen(Qt.NoPen)
            p.setBrush(QColor(255, 255, 255, 225))
            p.drawRoundedRect(QRectF(lx - 15, ly - 7, 30, 14), 4, 4)
            p.setPen(color if on else SUB)
            p.drawText(QRectF(lx - 24, ly - 6, 48, 12),
                       Qt.AlignCenter, name)

        for bit, _name, ang, color in self.DIR_RING:
            on = bool(self.active_mask & bit)
            if on:
                glow = QColor(color)
                glow.setAlpha(55)
                p.setPen(QPen(glow, 9, Qt.SolidLine, Qt.FlatCap))
                p.drawArc(ring, int((ang - 13) * 16), int(26 * 16))
            p.setPen(QPen(color if on else QColor("#cbd5e1"),
                          4 if on else 3, Qt.SolidLine, Qt.FlatCap))
            p.drawArc(ring, int((ang - 13) * 16), int(26 * 16))

        # 最近/中近/远近/集尘桶不是方位, 尽量靠右放
        sx = max(w * 0.72, w - 66)
        sy = cy - 42
        for bit, name, color in self.STATUS:
            on = bool(self.active_mask & bit)
            if on:
                glow = QColor(color)
                glow.setAlpha(55)
                p.setPen(Qt.NoPen)
                p.setBrush(glow)
                p.drawEllipse(QPointF(sx, sy), 6, 6)
            p.setPen(QPen(color if on else QColor("#cbd5e1"), 1))
            p.setBrush(color if on else QColor("#ffffff"))
            p.drawEllipse(QPointF(sx, sy), 3.2, 3.2)
            p.setPen(color if on else SUB)
            p.drawText(QRectF(sx + 12, sy - 7, 72, 14),
                       Qt.AlignLeft | Qt.AlignVCenter, name)
            sy += 24

        # 扫地机图标(与碰撞页共用): 后回充自动转 180°
        draw_robot_icon(p, cx, cy, R, self.front_away)
        p.end()


class RechargeCollisionView(QWidget):
    """碰撞触发示意图: 机器人前保险杠四个方位, 触发即亮红并计次."""

    title = "碰撞触发信号"

    #: (显示名, 状态索引, 弧线起始角)
    SEGMENTS = (("左", 0, 135), ("左前", 2, 90),
                ("右前", 3, 45), ("右", 1, 0))

    def __init__(self, parent=None):
        super().__init__(parent)
        self.states = (None, None, None, None)   # 左/右/左前/右前
        self.counts = [0, 0, 0, 0]
        self._last = ""
        self._flash = [0.0, 0.0, 0.0, 0.0]
        self._timer = QTimer(self)
        self._timer.setInterval(100)
        self._timer.timeout.connect(self._tick)
        self.setMinimumSize(200, 140)

    def set_signals(self, left=None, right=None,
                    front_left=None, front_right=None):
        new = (None if left is None else bool(left),
               None if right is None else bool(right),
               None if front_left is None else bool(front_left),
               None if front_right is None else bool(front_right))
        now = time.time()
        for i, val in enumerate(new):
            if val and not self.states[i]:
                self.counts[i] += 1
                self._flash[i] = now + 0.6
                self._last = self.SEGMENTS[
                    [s[1] for s in self.SEGMENTS].index(i)][0]
        self.states = new
        self._sync_timer()
        self.update()

    def clear(self):
        self.states = (None, None, None, None)
        self.counts = [0, 0, 0, 0]
        self._last = ""
        self._flash = [0.0, 0.0, 0.0, 0.0]
        self._timer.stop()
        self.update()

    def _sync_timer(self):
        if any(self.states) or any(t > time.time() for t in self._flash):
            if not self._timer.isActive():
                self._timer.start()
        else:
            self._timer.stop()

    def _tick(self):
        self._sync_timer()
        self.update()

    def paintEvent(self, ev):
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        w, h = self.width(), self.height()
        p.setPen(QPen(QColor("#e2e8f0"), 1))
        p.setBrush(QColor("#ffffff"))
        p.drawRoundedRect(QRectF(0.5, 0.5, w - 1, h - 1), 8, 8)

        f = QFont("Microsoft YaHei UI")
        f.setPixelSize(11)
        p.setFont(f)
        p.setPen(TXT)
        p.drawText(QRectF(12, 7, w - 24, 18),
                   Qt.AlignLeft | Qt.AlignVCenter, self.title)

        red = QColor("#ef4444")
        bright = QColor("#fca5a5")
        wait = QColor("#cbd5e1")
        cx, cy = w / 2, h * 0.56
        R = max(30.0, min(52.0, w * 0.20, h * 0.26))
        rect = QRectF(cx - R, cy - R, 2 * R, 2 * R)
        now = time.time()

        lf = QFont("Microsoft YaHei UI")
        lf.setPixelSize(9)
        p.setFont(lf)
        for name, idx, start in self.SEGMENTS:
            on = bool(self.states[idx])
            flash = now < self._flash[idx]
            p.setBrush(Qt.NoBrush)
            # 四段之间留 2° 间隙 + 平头笔帽, 避免圆头在交界处叠在一起
            p.setPen(QPen(bright if (on and flash) else red if on else wait,
                          9 if on else 6, Qt.SolidLine, Qt.FlatCap))
            p.drawArc(rect, int((start + 2) * 16), int(41 * 16))
            mid = math.radians(start + 22.5)
            lx = cx + (R + 15) * math.cos(mid)
            ly = cy - (R + 15) * math.sin(mid)
            p.setPen(red if on else SUB)
            p.drawText(QRectF(lx - 18, ly - 7, 36, 14), Qt.AlignCenter, name)

        # 机器人机体: 与红外信号图使用同一个图标
        draw_robot_icon(p, cx, cy, R, False)

        # 底部汇总
        active = [name for name, idx, _s in self.SEGMENTS
                  if self.states[idx]]
        if active:
            parts = ["%s(%d)" % (name, self.counts[idx])
                     for name, idx, _s in self.SEGMENTS
                     if self.states[idx]]
            text = "触发：" + "  ".join(parts) + "  · 本轮 %d 次" % sum(
                self.counts[idx] for _n, idx, _s in self.SEGMENTS)
            p.setPen(red)
        elif all(v is None for v in self.states):
            text = "等待测试数据…"
            p.setPen(SUB)
        else:
            text = "未检测到碰撞"
            p.setPen(SUB)
        p.drawText(QRectF(0, h - 18, w, 14), Qt.AlignHCenter, text)
        p.end()


class RechargeWorker(QThread):
    """回充测试执行线程: 30 点位导航 → 回充 → 信号/碰撞统计。"""

    log_line = Signal(str)
    state = Signal(dict)
    finished_run = Signal(bool, str, str)

    def __init__(self, ip, retries=3, timeout=180.0, build_map=False,
                 peer=None, stream=None, parent=None):
        super().__init__(parent)
        self.setObjectName("RechargeWorker")
        self._ip = ip
        self._retries = int(retries)
        self._timeout = float(timeout)
        self._build_map = bool(build_map)
        self._peer = peer
        self._stream = stream
        self._stop = threading.Event()
        #: 开测前等待充电时被用户停止(不是启动失败, 不要弹错误框)
        self.stopped_by_user = False

    def stop(self):
        self._stop.set()

    def run(self):
        ok, msg, base = False, "", ""
        try:
            # ★ 不要 pause 设备页推流: 暂停后设备页 watchdog 不再保活,
            #   APOS 推送几分钟没数据就会停在旧 work_status(建图中→回充中),
            #   测试会一直以为没进充电。设备页继续跑, 测试直接复用同一条流。
            if self._peer is not None:
                try:
                    use_stream, use_mcu = self._peer.test_io(self._stream)
                except Exception:
                    use_stream, use_mcu = pick_shared_io(self._stream)
            else:
                use_stream, use_mcu = pick_shared_io(self._stream)
            result, base, _report = run_recharge_test(
                self._ip, nav_retries=self._retries,
                timeout=self._timeout, build_map=self._build_map,
                log_fn=self.log_line.emit, stop_event=self._stop,
                on_state=self.state.emit, stream=use_stream, mcu=use_mcu)
            self.stopped_by_user = (result.get("end_reason") == "用户停止")
            ok = bool(result.get("completed"))
            cases = result.get("cases") or []
            passed = sum(1 for c in cases if c.get("result") == "通过")
            msg = "完成 %d 个点位，通过 %d" % (len(cases), passed)
            if not ok:
                msg += "；未完成: %s" % (result.get("end_reason") or "异常")
        except Exception as e:
            ok, msg, base = False, "启动失败: %s" % e, ""
        # ★ 信号放在 run 的最后: 槽里会把 worker 置空, 如果这时 run() 还没
        #   返回, QThread 会在运行中被析构 → qFatal 闪退
        self.finished_run.emit(ok, msg, base)


class RechargePage(QWidget):
    """回充测试页(点位图 + 30 个用例 + 日志)。"""

    runningChanged = Signal(bool)

    def __init__(self, device=None, parent=None):
        super().__init__(parent)
        self.device = device
        self._rows = {}
        self._live_last = None
        self._report = ""
        self.worker = None
        self._build_ui()
        self._fill_table()
        # 红外实时监测: 复用设备页的 APOS 推送缓存(不能新建第二条 SDK 会话)。
        # 只读缓存, 不发指令; 未连接时什么都不做。
        self._live_timer = QTimer(self)
        self._live_timer.setInterval(150)
        self._live_timer.timeout.connect(self._poll_live_signals)
        if device is not None:
            self._live_timer.start()

    def _build_ui(self):
        root = QVBoxLayout(self)
        root.setContentsMargins(10, 8, 10, 8)
        root.setSpacing(6)

        head = QHBoxLayout()
        title = QLabel("回充测试")
        title.setStyleSheet("font-size:16px;font-weight:700;color:#1e293b;")
        head.addWidget(title)
        head.addSpacing(14)
        # 测试前建图是固定流程, 不再提供勾选(用户 2026-12-03)
        head.addSpacing(12)
        head.addWidget(QLabel("导航重试"))
        self.retry_spin = QSpinBox()
        self.retry_spin.setRange(1, 5)
        self.retry_spin.setValue(3)
        self.retry_spin.setToolTip("单个目标导航失败后的最大尝试次数")
        head.addWidget(self.retry_spin)
        head.addSpacing(12)
        head.addWidget(QLabel("回充时限"))
        self.timeout_spin = QSpinBox()
        self.timeout_spin.setRange(60, 900)
        # 用户允许的单点回充时长: 只在上桩成功后判定是否超限, 不打断回充
        self.timeout_spin.setValue(180)
        self.timeout_spin.setSuffix(" 秒")
        self.timeout_spin.setToolTip(
            "单个点位允许的回充时长；超过则结果记「回充超时」，"
            "但不会打断回充，仍等机器人真正上桩/失败")
        head.addWidget(self.timeout_spin)
        head.addSpacing(10)
        self.start_btn = QPushButton("开始测试")
        self.start_btn.setObjectName("runBtn")
        self.stop_btn = QPushButton("停止")
        self.stop_btn.setObjectName("stopBtn")
        self.stop_btn.setEnabled(False)
        head.addWidget(self.start_btn)
        head.addWidget(self.stop_btn)
        self.open_report_btn = QPushButton("打开报告")
        self.open_report_btn.setObjectName("chipBtn")
        self.open_report_btn.setToolTip("打开回充测试报告目录")
        self.open_report_btn.clicked.connect(self._open_report)
        head.addSpacing(6)
        head.addWidget(self.open_report_btn)
        head.addStretch(1)
        root.addLayout(head)

        split = QSplitter(Qt.Vertical)
        # 左侧点位图 + 右侧红外/碰撞信号图(点位图靠左, 右侧利用空白)
        top = QWidget()
        hl = QHBoxLayout(top)
        hl.setContentsMargins(0, 0, 0, 0)
        hl.setSpacing(6)
        # 点位图/红外图共用同一个基站灯状态
        self.base_light = BaseLightStatus()
        self.map_view = RechargeMapView(base_light=self.base_light)
        # 右侧信号图收窄, 把宽度让给点位图(用户 2026-12-02)
        hl.addWidget(self.map_view, 5)
        sig_box = QWidget()
        sl = QVBoxLayout(sig_box)
        sl.setContentsMargins(0, 0, 0, 0)
        sl.setSpacing(6)
        self.ir_view = RechargeIrView(base_light=self.base_light)
        self.colli_view = RechargeCollisionView()
        sl.addWidget(self.ir_view, 1)
        sl.addWidget(self.colli_view, 1)
        hl.addWidget(sig_box, 2)
        split.addWidget(top)

        bottom = QWidget()
        bl = QVBoxLayout(bottom)
        bl.setContentsMargins(0, 0, 0, 0)
        bl.setSpacing(4)
        table_box = QWidget()
        tl = QVBoxLayout(table_box)
        tl.setContentsMargins(0, 0, 0, 0)
        tl.setSpacing(4)
        t_title = QLabel("测试点位（30）")
        t_title.setStyleSheet(
            "color:#2563eb;font-weight:bold;font-size:13px;")
        tl.addWidget(t_title)
        self.table = QTableWidget(0, 9)
        self.table.setHorizontalHeaderLabels(
            ["#", "点位", "朝向", "导航", "回充结果", "用时(s)",
             "碰撞次数", "故障", "失败原因"])
        self.table.verticalHeader().setVisible(False)
        self.table.verticalHeader().setDefaultSectionSize(26)
        self.table.setEditTriggers(QTableWidget.NoEditTriggers)
        self.table.setSelectionBehavior(QTableWidget.SelectRows)
        hdr = self.table.horizontalHeader()
        hdr.setHighlightSections(False)
        pal = self.table.palette()
        for group in (QPalette.Active, QPalette.Inactive, QPalette.Disabled):
            pal.setColor(group, QPalette.Highlight, QColor("#ffffff"))
            pal.setColor(group, QPalette.HighlightedText, QColor("#1e293b"))
        self.table.setPalette(pal)
        self.table.setStyleSheet(
            "QTableWidget{selection-background-color:#ffffff;outline:0;}"
            "QTableWidget::item:selected{background:#ffffff;color:#1e293b;}"
            "QTableWidget::item:focus{outline:none;border:none;}")
        hdr.setSectionResizeMode(0, QHeaderView.ResizeToContents)
        hdr.setSectionResizeMode(1, QHeaderView.ResizeToContents)
        hdr.setSectionResizeMode(2, QHeaderView.ResizeToContents)
        # 导航/回充结果固定窄列, 把剩余宽度留给「失败原因」
        hdr.setSectionResizeMode(3, QHeaderView.Fixed)
        hdr.setSectionResizeMode(4, QHeaderView.Fixed)
        self.table.setColumnWidth(3, 64)
        self.table.setColumnWidth(4, 88)
        hdr.setSectionResizeMode(5, QHeaderView.ResizeToContents)
        hdr.setSectionResizeMode(6, QHeaderView.ResizeToContents)
        hdr.setSectionResizeMode(7, QHeaderView.ResizeToContents)
        hdr.setSectionResizeMode(8, QHeaderView.Stretch)
        self.table.setMinimumHeight(120)
        tl.addWidget(self.table, 1)
        bl.addWidget(table_box, 3)

        log_box = QWidget()
        ll = QVBoxLayout(log_box)
        ll.setContentsMargins(0, 0, 0, 0)
        ll.setSpacing(4)
        l_title = QLabel("运行日志")
        l_title.setStyleSheet(
            "color:#2563eb;font-weight:bold;font-size:13px;")
        ll.addWidget(l_title)
        self.log = QPlainTextEdit()
        self.log.setReadOnly(True)
        self.log.setMaximumBlockCount(3000)
        self.log.setStyleSheet(
            "font-family:Consolas,'Microsoft YaHei';font-size:11px;")
        ll.addWidget(self.log, 1)
        bl.addWidget(log_box, 1)

        split.addWidget(bottom)
        split.setStretchFactor(0, 7)
        split.setStretchFactor(1, 2)
        split.setSizes([520, 200])
        root.addWidget(split, 1)

        self.start_btn.clicked.connect(self._on_start)
        self.stop_btn.clicked.connect(self._on_stop)

    def _open_report(self):
        path = os.path.join(BASE_DIR, "reports",
                            REPORT_SUBDIRS.get("recharge", "回充测试报告"))
        try:
            os.makedirs(path, exist_ok=True)
            QDesktopServices.openUrl(QUrl.fromLocalFile(path))
        except Exception as e:
            self._append("[错误] 打开报告目录失败: %s" % e)

    def _fill_table(self):
        self.table.setRowCount(0)
        self._rows = {}
        row = 0
        for angle in ANGLES:
            for dist in DISTS:
                for orient, _ in ORIENTS:
                    self.table.insertRow(row)
                    vals = [str(row + 1), "%d° %.0fm" % (angle, dist),
                            orient, "—", "—", "—", "0", "", ""]
                    for col, text in enumerate(vals):
                        item = QTableWidgetItem(text)
                        item.setTextAlignment(Qt.AlignCenter)
                        self.table.setItem(row, col, item)
                    self._rows[case_key(angle, dist, orient)] = row
                    row += 1

    def _on_start(self):
        if self.is_running():
            return
        dev = self.device
        ip = ""
        if dev is not None:
            ip = str(getattr(dev, "connected_ip", "") or "").strip()
            if not ip:
                try:
                    ip = str(dev._selected_ip() or "").strip()
                except Exception:
                    ip = ""
        if not ip:
            QMessageBox.warning(self, "未填写 IP",
                                "请先在设备页连接或选择扫地机 IP。")
            return
        if dev is not None and not getattr(dev, "connected", False):
            if QMessageBox.question(
                    self, "未连接扫地机",
                    "当前还没有连接扫地机（只填了 IP）。\n"
                    "开始后会自行尝试连接该 IP，是否继续？") \
                    != QMessageBox.Yes:
                return
        self._report = ""
        self._fill_table()
        # 不 disable 表格: 禁用后滚轮/滚动条也失效, 测试中无法查看点位进度
        self.start_btn.setEnabled(False)
        self.stop_btn.setEnabled(True)
        self.map_view.clear()
        self.ir_view.clear()
        self.colli_view.clear()
        self._append("[启动] 回充测试: %s，%d 个点位"
                     % (ip, len(ANGLES) * len(DISTS) * len(ORIENTS)))
        self.worker = RechargeWorker(
            ip, retries=self.retry_spin.value(),
            timeout=float(self.timeout_spin.value()),
            build_map=True, peer=dev,
            stream=(dev.shared_stream() if dev is not None else None))
        self.worker.log_line.connect(self._append)
        self.worker.state.connect(self._on_state)
        self.worker.finished_run.connect(self._on_finished)
        self.worker.finished.connect(self._on_worker_thread_finished)
        self.worker.start()
        self.runningChanged.emit(True)

    def _on_stop(self):
        if not self.is_running():
            return
        if QMessageBox.question(
                self, "确认停止",
                "确定要停止当前回充测试？") != QMessageBox.Yes:
            return
        self._append("[停止] 正在结束当前测试…")
        self.stop_btn.setEnabled(False)
        self.worker.stop()

    def is_running(self):
        return self.worker is not None and self.worker.isRunning()

    def shutdown(self):
        """关窗前停止并等待回充 worker, 避免析构运行中的 QThread."""
        if self.worker is not None:
            self.worker.stop()
            self.worker.wait(10000)
            if self.worker is not None and self.worker.isRunning():
                self.worker.wait()

    def _on_state(self, s):
        kind = s.get("kind")
        if kind == "ir":
            vals = s.get("values") or []
            if vals:
                self.update_ir_signals(*vals)
            return
        if kind == "colli":
            vals = s.get("values") or {}
            self.update_collision_signals(
                left=vals.get("左"), right=vals.get("右"),
                front_left=vals.get("左前"), front_right=vals.get("右前"))
            return
        if kind != "point":
            return
        row = s.get("row") or {}
        idx = int(s.get("index") or 0)
        row_idx = idx
        angle = row.get("angle")
        dist = row.get("dist")
        orient = row.get("orient")
        if s.get("phase") == "run":
            self.map_view.set_current(angle, dist, orient)
            self.map_view.set_status(angle, dist, orient, "run")
            self._set_cell(row_idx, 3, "进行中", RUN_COLOR)
            self._set_cell(row_idx, 4, "测试中", RUN_COLOR)
            self.clear_signals()
        else:
            ok = row.get("result") == "通过"
            nav = row.get("nav") or ("通过" if ok else "失败")
            self._set_row(row_idx, ok, row.get("seconds") or 0.0,
                          row.get("colli_cnt") or 0,
                          row.get("reason") or "", nav_text=nav,
                          fault_text=row.get("fault_text") or "")
            self.map_view.set_status(angle, dist, orient, ok)
            self.map_view.clear_current()

    def _set_cell(self, row, col, text, color=None):
        item = QTableWidgetItem(str(text))
        item.setTextAlignment(Qt.AlignCenter)
        if color is not None:
            item.setForeground(color)
        self.table.setItem(row, col, item)

    def _on_finished(self, ok, message, base):
        self._last_run_ok = bool(ok)
        self._last_run_message = message
        self._last_run_base = base or ""
        self._report = base or ""
        self.start_btn.setEnabled(True)
        self.stop_btn.setEnabled(False)
        self.map_view.clear_current()
        self._append("[结束] %s %s" % ("完成" if ok else "未完成", message))
        if base:
            self._append("[报告] %s" % base)
        # worker 引用等 QThread.finished 后再清, 避免线程运行中被析构
        self.runningChanged.emit(False)

    def _on_worker_thread_finished(self):
        worker = self.worker
        self.worker = None
        if (not getattr(self, "_last_run_ok", True)
                and not getattr(self, "_last_run_base", "")
                and not getattr(worker, "stopped_by_user", False)):
            QMessageBox.critical(
                self, "回充测试启动失败",
                getattr(self, "_last_run_message", ""))

    def _set_row(self, row, ok, seconds, colli_cnt, reason="",
                 nav_text=None, fault_text=""):
        nav = QTableWidgetItem(nav_text or ("通过" if ok else "失败"))
        # 超时不是导航失败, 结果列要直接显示「回充超时」(用户 2026-12-01)
        res_text = "通过" if ok else (TIMEOUT_REASON if reason == TIMEOUT_REASON
                                      else "失败")
        res = QTableWidgetItem(res_text)
        res.setForeground(PASS_COLOR if ok else FAIL_COLOR)
        for col, item in ((3, nav), (4, res),
                          (5, QTableWidgetItem("%.1f" % seconds)),
                          (6, QTableWidgetItem(str(colli_cnt))),
                          (7, QTableWidgetItem(fault_text)),
                          (8, QTableWidgetItem(reason))):
            item.setTextAlignment(Qt.AlignCenter)
            self.table.setItem(row, col, item)

    def _poll_live_signals(self):
        """从设备页的 APOS 推送缓存读 8 路红外, 实时刷新示意图.

        /IrRecv*/Data 是 8 位 CDB 信号位图(不是强度), 位定义与 AP 的
        「红外传感器方向」一致, 见 decode_ir_direction()。
        """
        device = getattr(self, "device", None)
        if device is None or not getattr(device, "connected", False):
            if self.base_light.set(charging=False,
                                   testing=self.map_view.is_testing()):
                self.map_view.update()
                self.ir_view.update()
            return
        service = getattr(device, "_service", None)
        if service is None:
            return
        try:
            snapshot = service.latest()
        except Exception:
            return
        ok = snapshot.get("ok", {}) if isinstance(snapshot, dict) else {}
        status = ok.get("/CleanTask/CleanAppStatus")
        if isinstance(status, dict):
            status = status.get("CleanAppStatus")
        charging = (str(status) in CHARGING_STATUSES if status
                    else self.base_light.charging)
        # 点位图和红外图共用同一个基站灯状态(灰/黄/绿)
        if self.base_light.set(charging=charging,
                               testing=self.map_view.is_testing()):
            self.map_view.update()
            self.ir_view.update()
        vals = []
        for path in IR_DATA_PATHS:
            value = ok.get(path)
            if value is None:
                vals.append(None)
                continue
            try:
                vals.append(int(str(value).strip()))
            except (TypeError, ValueError):
                vals.append(None)
        if not all(v is None for v in vals):
            tup = tuple(vals)
            if tup != self._live_last:
                self._live_last = tup
                self.update_ir_signals(*vals)
        colli = {}
        for name, path in COLLI_PATHS:
            value = ok.get(path)
            if isinstance(value, dict):
                value = value.get("WorkState")
            try:
                colli[name] = int(value) if value is not None else None
            except (TypeError, ValueError):
                colli[name] = None
        if any(v is not None for v in colli.values()):
            self.update_collision_signals(
                left=colli.get("左"), right=colli.get("右"),
                front_left=colli.get("左前"), front_right=colli.get("右前"))

    def update_ir_signals(self, left=None, front_left=None, front_right=None,
                          right=None, back_left=None, back_right=None,
                          left_two=None, right_two=None):
        """执行流程读到 8 路 IrRecv* 时调用(0 表示暂时未收到, 仍显示)."""
        self.ir_view.set_signals(left, front_left, front_right, right,
                                 back_left, back_right, left_two, right_two)

    def update_collision_signals(self, left=None, right=None,
                                 front_left=None, front_right=None):
        """执行流程读到碰撞触发信号时调用(左/右/左前/右前, 0/1)。"""
        self.colli_view.set_signals(left, right, front_left, front_right)

    def clear_signals(self):
        """每个点位开始时清空上一轮的信号显示与碰撞计数。"""
        self.ir_view.clear()
        self.colli_view.clear()

    def _append(self, text):
        self.log.appendPlainText(
            "[%s] %s" % (time.strftime("%H:%M:%S"), str(text)))
