# -*- coding: utf-8 -*-
# 由 gui/main_window.py 拆分而来(结构整理 2026-10-15):
# 通用小控件与列表: 可点击标签/框、流式布局、历史下拉、用例列表。
# ★ 拆分只为可读性 —— 这批类原先就在同一个模块里, 行为未改动。

# 只导入本模块用到的名字(结构整理 2026-10-15)
import time

from PySide6.QtCore import (QEvent, QPoint, QRect, QSize, QTimer, Qt,
                            Signal)
from PySide6.QtGui import (QAction, QColor, QFontMetrics, QKeySequence,
                           QPainter, QPen, QTextOption)
from PySide6.QtWidgets import (QAbstractButton, QAbstractItemView, QComboBox,
                                QFrame, QHBoxLayout, QLabel, QLayout, QListView,
                                QListWidget, QMenu, QSizePolicy, QSpacerItem,
                                QSpinBox, QStyle, QStyleOptionViewItem,
                                QStyledItemDelegate, QTextEdit, QToolButton,
                                QVBoxLayout, QWidget)
from core.logger import get_logger
from gui import schema
from gui.style import (CASE_CHIP_W, CASE_STATE_ROLE, _ARROW_W,
                       case_row_icon)

log = get_logger()


class NoWheelComboBox(QComboBox):
    """全局下拉框: 滚轮不切换选项(避免滚动页面时误改), 只能点开选择。"""

    def wheelEvent(self, event):
        event.ignore()


class RobotIpCombo(NoWheelComboBox):
    """机器人 IP 下拉: 自绘弹层, 右边缘与输入框对齐、show 前一次定位。

    原生 QComboBox 弹层 show 之后还会重定位/被宽度改动重排, 会"闪到
    界面左边"; 这里不用原生弹层, 直接建 Qt.Popup 列表, 位置在 show()
    **之前**定好, 之后不再移动(用户 2026-11-27 / 2026-12-11)。
    """

    def __init__(self, parent=None):
        super().__init__(parent)
        self._popup = None
        self._popup_closed_at = 0.0

    def eventFilter(self, obj, ev):
        # Qt.Popup 点击外部会自己隐藏(不经过 hidePopup), 补记关闭时间,
        # 否则紧接着的 showPopup 会把它重新打开 → 闪动(用户 2026-11-27)。
        if (obj is self._popup and ev.type() in (QEvent.Hide, QEvent.Close)
                and self._popup is not None):
            self._popup = None
            self._popup_closed_at = time.monotonic()
        return super().eventFilter(obj, ev)

    def popup_visible(self):
        """自绘弹层是否正在显示(原生 view() 永远不可见, 不能拿它判断)。"""
        return self._popup is not None and self._popup.isVisible()

    def mousePressEvent(self, ev):
        """已展开时点下拉按钮 = 关闭; 下次点击才重新打开(用户 2026-11-27)。"""
        if self._popup is not None and self._popup.isVisible():
            self._hide_custom_popup()
            ev.accept()
            return
        super().mousePressEvent(ev)

    def showPopup(self):
        # 再次点击下拉框本意是"关掉": Qt.Popup 会在点击时先自动关闭,
        # 随后又走到 showPopup —— 200ms 内刚关过就直接返回, 否则会闪一下。
        if self._popup is not None and self._popup.isVisible():
            self._hide_custom_popup()
            return
        if time.monotonic() - self._popup_closed_at < 0.2:
            return
        self._hide_custom_popup()
        n = self.count()
        if n <= 0:
            return
        pop = QFrame(None, Qt.Popup)
        pop.setObjectName("robotIpPopup")
        pop.setStyleSheet(
            "QFrame#robotIpPopup{background:#ffffff;border:1px solid #d9dee6;"
            "border-radius:6px;}"
            "QListWidget{border:none;background:#ffffff;outline:none;"
            "font-size:12px;}"
            "QListWidget::item{padding:5px 8px;}"
            "QListWidget::item:selected{background:#eef4ff;color:#2563eb;}")
        lay = QVBoxLayout(pop)
        lay.setContentsMargins(2, 2, 2, 2)
        lst = QListWidget()
        lst.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        lst.setUniformItemSizes(True)
        for i in range(n):
            lst.addItem(self.itemText(i))
        lst.setCurrentRow(max(0, self.currentIndex()))
        lay.addWidget(lst)
        fm = self.fontMetrics()
        width = max(self.width(), min(
            max(fm.horizontalAdvance(self.itemText(i)) for i in range(n)) + 24,
            620))
        rows = min(n, 12)
        height = rows * (fm.height() + 10) + 8
        lst.itemClicked.connect(lambda it: self._pick_row(lst.row(it), pop))
        lst.itemActivated.connect(lambda it: self._pick_row(lst.row(it), pop))
        pop.installEventFilter(self)
        self._popup = pop
        # ★ 必须在 show() 之前把位置和尺寸设好。以前 show 后再 move ——
        #   窗口会先在默认位置(左上)映射一帧, 再跳到最终位置。
        screen = self.screen().availableGeometry()
        x = max(screen.left() + 4, min(
            self.mapToGlobal(self.rect().topRight()).x() - width,
            screen.right() - width - 4))
        y = self.mapToGlobal(self.rect().bottomLeft()).y() + 2
        y = min(y, screen.bottom() - height - 4)     # 下方放不下就上移
        pop.setGeometry(x, y, width, height)
        pop.show()
        lst.setFocus()

    def _pick_row(self, row, pop):
        if row < 0:
            return
        self.setCurrentIndex(row)
        data = self.itemData(row)
        if data:
            self.setEditText(str(data))
        pop.close()
        self.activated.emit(row)

    def _hide_custom_popup(self):
        if self._popup is not None:
            try:
                self._popup.close()
                self._popup.deleteLater()
            except Exception:
                pass
            self._popup = None
        self._popup_closed_at = time.monotonic()

    def hidePopup(self):
        self._hide_custom_popup()


def mouse_xy(ev):
    """鼠标事件里的**整数坐标** —— Qt6 的正确写法。

    ★ 为什么要有这个小函数(2026-10-16): 老的 `ev.pos()` 在 PySide6 里已弃用,
      每次点击都刷一条 `DeprecationWarning: 'QMouseEvent.pos() const' is marked as
      deprecated` —— CI 的测试日志里攒了 26 条这种警告, 把真正的信号盖掉了。
      Qt6 的替代是 `ev.position()`(返回 QPointF, 浮点), 要整数坐标得再 `.toPoint()`。
      统一走这里: 以后再有 `ev.pos()` 一眼就能看出来(gui/ 里有守护测试盯着)。
    """
    return ev.position().toPoint()


class ClickableLabel(QLabel):
    """可点击的图片预览标签"""
    clicked = Signal()

    def mousePressEvent(self, event):
        if event.button() == Qt.LeftButton:
            self.clicked.emit()
        super().mousePressEvent(event)


class ClickableFrame(QFrame):
    """可点击的卡片头部行"""
    clicked = Signal()

    def mousePressEvent(self, event):
        if event.button() == Qt.LeftButton:
            self.clicked.emit()
        super().mousePressEvent(event)


class WrappedLineEdit(QTextEdit):
    """只读“输入框”: 长路径在框内换行显示(用户 2026-11-12)。

    保留 QLineEdit 常用的 text()/setText()/setPlaceholderText() 接口。
    """

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setReadOnly(True)
        self.setLineWrapMode(QTextEdit.WidgetWidth)
        self.setWordWrapMode(QTextOption.WrapAtWordBoundaryOrAnywhere)
        self.setVerticalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        # 让布局优先压缩它, 保证同排按钮不被挤出窗口
        self.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        self.setStyleSheet(
            "QTextEdit{border:1px solid #cbd5e1;border-radius:4px;"
            "background:#ffffff;color:#1e293b;font-size:12px;"
            "padding:2px 4px;}")
        self._adjusting = False
        self._last_h = 0
        self._adjust_height()

    def _adjust_height(self):
        """宽时一行显示, 窄时在框内换行并按行数增高(用户 2026-11-12)。"""
        if self._adjusting:
            return
        self._adjusting = True
        try:
            doc = self.document()
            doc.setTextWidth(max(80, self.viewport().width() - 4))
            h = int(doc.size().height()) + 10
            h = max(30, min(h, 110))
            if abs(h - self._last_h) >= 2:
                self._last_h = h
                self.setFixedHeight(h)
        finally:
            self._adjusting = False

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._adjust_height()

    def minimumSizeHint(self):
        # 文档宽度不应把整行顶宽; 宽度交给布局压缩, 高度按换行行数
        return QSize(80, self.height())

    def text(self):
        return self.toPlainText()

    def setText(self, text):
        self.setPlainText(str(text or ""))
        self._adjust_height()


class WrappedCombo(NoWheelComboBox):
    """可编辑下拉框: 当前项太长时在框内换行显示(用户 2026-11-13)。

    仍是标准 QComboBox: 手动输入关键字、候选弹窗、下拉选择都不变。
    只在"没有编辑"时用一个多行 QLabel 盖住单行输入区, 按内容换行并把
    下拉框撑高; 点击文字即进入编辑/搜索, 右侧箭头仍点开下拉列表。
    """

    _ARROW = 28            # 右侧箭头区域, 换行文字不能盖住它
    _MAX_LINES = 3         # 最多三行, 避免极端长名把整行撑得过高

    wrapHeightChanged = Signal()

    def __init__(self, parent=None):
        super().__init__(parent)
        self._wrap_busy = False
        self._base_h = 0
        self.setEditable(True)
        self._wrap = QLabel(self)
        self._wrap.setWordWrap(True)
        self._wrap.setAlignment(Qt.AlignLeft | Qt.AlignVCenter)
        self._wrap.setStyleSheet(
            "QLabel{background:#ffffff;color:#1e293b;padding:0 4px;}")
        self._wrap.hide()
        self._wrap.installEventFilter(self)
        le = self.lineEdit()
        if le is not None:
            le.installEventFilter(self)
            le.textChanged.connect(self._sync_wrap)
            # 手动输入完按回车后退出编辑态, 让多行显示层出现(用户 2026-11-13)
            le.returnPressed.connect(self._finish_edit)
        self.currentIndexChanged.connect(self._sync_wrap)
        self.currentTextChanged.connect(self._sync_wrap)

    def eventFilter(self, obj, ev):
        if (obj is self._wrap and ev.type() == QEvent.MouseButtonPress
                and ev.button() == Qt.LeftButton):
            self._begin_edit()
            return True
        if obj is self.lineEdit():
            if ev.type() == QEvent.FocusIn:
                self._wrap.hide()
            elif ev.type() == QEvent.FocusOut:
                QTimer.singleShot(0, self._sync_wrap)
        return super().eventFilter(obj, ev)

    def set_text_alignment(self, align):
        """设置显示/编辑文字对齐方式(表格事件列居中用)。"""
        le = self.lineEdit()
        if le is not None:
            le.setAlignment(align)
        self._wrap.setAlignment(align | Qt.AlignVCenter)
        self._fit_wrap()

    def _finish_edit(self):
        le = self.lineEdit()
        if le is not None:
            le.clearFocus()
        self.clearFocus()
        self._wrap.show()
        self._wrap.raise_()
        QTimer.singleShot(0, self._sync_wrap)

    def _begin_edit(self):
        self._wrap.hide()
        le = self.lineEdit()
        if le is not None:
            le.setFocus()
            le.selectAll()

    @staticmethod
    def _breakable(text):
        """给长英文标识符加零宽断点, QLabel 才能按字符换行(用户 2026-11-13)。

        QLabel 只在单词边界换行, error_xxx 这种没有空格的长串会超出框宽;
        在 _ / - / ( 等位置插入 U+200B(不可见) 提供断点。
        """
        marks = set("_-/()（）[]【】")
        out = []
        for ch in str(text or ""):
            out.append(ch)
            if ch in marks:
                out.append("​")
        return "".join(out)

    def _tooltip_text(self):
        """选中项优先用 ToolTipRole(如事件中文名), 否则用显示文本。"""
        try:
            tip = self.itemData(self.currentIndex(), Qt.ToolTipRole)
        except Exception:
            tip = None
        return str(tip or self.currentText())

    def _sync_wrap(self, *_):
        try:
            text = self.currentText()
            tip = self._tooltip_text()
            self._wrap.setText(self._breakable(text))
            self._wrap.setToolTip(tip)
            self.setToolTip(tip)
            le = self.lineEdit()
            if le is not None and le.hasFocus():
                return
            self._fit_wrap()
        except RuntimeError:
            # 表格重建/关窗时旧下拉可能已析构, 延迟定时器不应再访问它
            pass

    def _fit_wrap(self):
        if self._wrap_busy:
            return
        self._wrap_busy = True
        try:
            try:
                text = self.currentText()
                tip = self._tooltip_text()
                self._wrap.setText(self._breakable(text))
                self._wrap.setToolTip(tip)
                self.setToolTip(tip)
                if not self.isVisible() or not text.strip():
                    self._wrap.hide()
                    return
                if not self._base_h:
                    # 只取自然高度; 不能用 self.height(), 否则第一次撑高后
                    # 再也不会缩回去(文字变短时底部会露出单行输入框的重影)
                    self._base_h = max(28, self.sizeHint().height())
                w = max(40, self.width() - self._ARROW)
                self._wrap.setFixedWidth(w)
                fm = self.fontMetrics()
                h = max(fm.height() + 6, self._wrap.heightForWidth(w))
                h = min(h, fm.lineSpacing() * self._MAX_LINES + 8)
                target = max(self._base_h, h)
                # 覆盖整个输入区高度, 否则底部会露出 QLineEdit 的文字。
                # ★ 内缩 2px: 原来贴边 1px, 白色覆盖层把下拉框 1px 的边框
                #   盖住了 —— 左/上/下边框看起来"缺失"(用户 2026-12-11)
                pad = 2
                self._wrap.setGeometry(pad, pad, max(10, w - pad),
                                       max(1, target - pad * 2))
                self._wrap.show()
                self._wrap.raise_()
                if self.height() != target:
                    self.setFixedHeight(target)
                    self.wrapHeightChanged.emit()
            except RuntimeError:
                pass
        finally:
            self._wrap_busy = False

    def resizeEvent(self, ev):
        super().resizeEvent(ev)
        QTimer.singleShot(0, self._fit_wrap)

    def showEvent(self, ev):
        super().showEvent(ev)
        QTimer.singleShot(0, self._fit_wrap)

    def sizeHint(self):
        # 放进表格单元格时, 行高要跟着多行输入框一起变高
        s = super().sizeHint()
        if self._base_h and self.height() > s.height():
            return QSize(s.width(), self.height())
        return s


class FlowLayout(QLayout):
    """流式布局: 窗口变窄时控件自动换行,顶部横条不再顶死最小宽度"""

    def __init__(self, parent=None, margin=6, spacing=6):
        super().__init__(parent)
        self.setContentsMargins(margin, margin, margin, margin)
        self.setSpacing(spacing)
        self._items = []

    def addItem(self, item):
        self._items.append(item)

    def addStretch(self, stretch=1):
        """插入可伸缩间隔: 其后的控件靠右对齐; 窗口窄了会整体换行(不会撑宽窗口)。"""
        self.addItem(QSpacerItem(0, 0, QSizePolicy.Expanding, QSizePolicy.Minimum))

    @staticmethod
    def _is_stretch(item):
        return (item.spacerItem() is not None
                and bool(item.expandingDirections() & Qt.Horizontal))

    def count(self):
        return len(self._items)

    def itemAt(self, i):
        return self._items[i] if 0 <= i < len(self._items) else None

    def takeAt(self, i):
        return self._items.pop(i) if 0 <= i < len(self._items) else None

    def expandingDirections(self):
        return Qt.Orientations(Qt.Orientation(0))

    def hasHeightForWidth(self):
        return True

    def heightForWidth(self, width):
        return self._do_layout(QRect(0, 0, width, 0), True)

    def setGeometry(self, rect):
        super().setGeometry(rect)
        self._do_layout(rect, False)

    def sizeHint(self):
        return self.minimumSize()

    @staticmethod
    def _skipped(item):
        """显式 hide() 的控件不占位。

        ★ 这里必须用 isHidden(), 不能用 isVisible():
          父页面被 QStackedWidget 隐藏时, 子控件的 isVisible() 全是 False,
          用 isVisible() 会让整条流式布局在隐藏期间塌成 0 高(实测: 在「设备
          参数」页滚动后切回「自动化测试」, APP设备那一行整行消失), 而且切回
          来不一定会重新布局。isHidden() 只反映"自己有没有被 hide()"。
        """
        wid = item.widget()
        return wid is not None and wid.isHidden()

    def minimumSize(self):
        size = QSize()
        for item in self._items:
            if self._skipped(item):
                continue  # 显式隐藏的控件不占位
            size = size.expandedTo(item.minimumSize())
        m = self.contentsMargins()
        return size + QSize(m.left() + m.right(), m.top() + m.bottom())

    def _do_layout(self, rect, test_only):
        """两遍扫描: 先分行并记录行高,再把行内控件按垂直居中放置(跳过显式隐藏控件)"""
        m = self.contentsMargins()
        left = rect.x() + m.left()
        max_right = rect.right() - m.right()
        spacing = self.spacing()

        # 第一遍: 分行
        lines, cur, cur_h, row_x = [], [], 0, left
        for item in self._items:
            if self._skipped(item):
                continue
            if self._is_stretch(item):
                cur.append((item, 0, 0, True))   # 伸缩间隔不占固定宽度
                continue
            w, h = item.sizeHint().width(), item.sizeHint().height()
            if cur and row_x + w > max_right:  # 放不下 → 换行
                lines.append((cur, cur_h))
                cur, cur_h, row_x = [], 0, left
            cur.append((item, w, h, False))
            cur_h = max(cur_h, h)
            row_x += w + spacing
        if cur:
            lines.append((cur, cur_h))

        # 第二遍: 行内垂直居中; 有伸缩间隔时把剩余宽度给它(其后的控件靠右)
        y = rect.y() + m.top()
        available = max_right - left + 1
        for row, row_h in lines:
            fixed = sum(w for (_i, w, _h, sp) in row if not sp)
            count = sum(1 for (_i, _w, _h, sp) in row if not sp)
            has_stretch = any(sp for (_i, _w, _h, sp) in row)
            gaps = spacing * max(0, count - 1)
            spacer_w = max(0, available - fixed - gaps) if has_stretch else 0
            x = left
            for item, w, h, is_stretch in row:
                if is_stretch:
                    x += spacer_w
                    continue
                if not test_only:
                    item.setGeometry(QRect(QPoint(x, y + (row_h - h) // 2), QSize(w, h)))
                x += w + spacing
            y += row_h + spacing
        return y - spacing + m.bottom() - rect.y()


def make_action_menu(parent, on_pick):
    """按分类构造动作选择菜单:一级=分类,二级=该分类下的动作。

    不做平铺长列表 —— 25+ 项一次展开会超出屏幕(用户反馈)。
    on_pick(action_key) 在选中动作时回调。
    """
    menu = QMenu(parent)
    for cat in schema.CATEGORY_ORDER:
        acts = [a for a in schema.ACTIONS if a["category"] == cat]
        if not acts:
            continue
        sub = QMenu(cat, menu)
        for a in acts:
            act = QAction(a["label"], sub)
            act.triggered.connect(lambda _, k=a["key"]: on_pick(k))
            sub.addAction(act)
        menu.addMenu(sub)
    sub = QMenu("其他", menu)
    wait_act = QAction("延时等待", sub)
    wait_act.triggered.connect(lambda: on_pick("sleep"))
    sub.addAction(wait_act)
    menu.addMenu(sub)
    return menu


class EnableButton(QToolButton):
    """启用/不启用 状态按钮, 替代原生 QCheckBox。

    ★ 为什么(用户 2026-12-08): Windows 11 默认的 Qt `windows11` 样式下,
      原生勾选框的勾被画成白色/透明(Qt 6.11 + 全局 QSS 可复现), 用户看不到
      是否勾选。改成可切换按钮: 启用=绿色, 不启用=灰色。
    · 外观与用例步骤头部的「启用/停用」按钮一致(用户要求): 绿字浅绿底 /
      灰字浅灰底, 紧凑高度;
    · 保留 QCheckBox 的常用接口(isChecked/setChecked/toggled/blockSignals),
      调用方基本不用改;
    · 按钮文字同时带选项名和状态, 如「只看变化：启用」（用户要求显示文字）。
    """

    _ON_QSS = (
        "QToolButton { color:#16a34a; background:#f0fdf4;"
        " border:1px solid #bbf7d0; border-radius:4px;"
        " padding:0 8px; font-size:11px; }")
    _OFF_QSS = (
        "QToolButton { color:#94a3b8; background:#f8fafc;"
        " border:1px solid #e2e8f0; border-radius:4px;"
        " padding:0 8px; font-size:11px; }")

    def __init__(self, text="", parent=None):
        super().__init__(parent)
        self._base_text = str(text or "")
        self.setCheckable(True)
        self.setFixedHeight(22)
        self.setCursor(Qt.PointingHandCursor)
        self.setFocusPolicy(Qt.NoFocus)
        self.toggled.connect(self._refresh)
        self._refresh(False)

    def set_label(self, text):
        """换选项名(状态不变)。"""
        self._base_text = str(text or "")
        self._refresh(self.isChecked())

    def setChecked(self, checked):
        # blockSignals 时会吞掉 toggled, 这里显式刷新文字/颜色
        super().setChecked(bool(checked))
        self._refresh(self.isChecked())

    def _refresh(self, checked):
        state = "启用" if checked else "不启用"
        self.setText(f"{self._base_text}：{state}"
                     if self._base_text else state)
        self.setStyleSheet(self._ON_QSS if checked else self._OFF_QSS)


class StaticCheckBox(QAbstractButton):
    """**全工具统一**的自绘勾选框: 指示器与文字在一次 paintEvent 里整块画完。

    ★ 为什么要有它(用户 2026-11-03 电量监测弹窗, 后推广到所有独立勾选框):
      原生勾选框走 Qt 状态机 —— 悬停 / 焦点 / 按下 / 勾选 每个状态切换都触发
      一次局部重绘, 在 1.5x DPI 的屏幕上重绘区域的取整会"裁掉"指示器右/下边
      一帧, 人眼就是边缘闪动(真机抓屏实测过悬停态只剩左/上边)。逐个关状态
      (旧 _FormCheckBox: 关 hover、关焦点)修不干净 —— "按下→勾选切换"那两次
      重绘仍在。这里换思路: 不走样式引擎, 每次 paint 把方框+勾+文字**全部**
      重画一遍 —— 无论状态怎么变, 像素都是整块一致输出, 没有任何"部分边缘"可闪。
      (用例列表的勾选不闪, 正是因为整行由 delegate 一次画完 —— 同理。)

    · 仿原生观感: 未选=白底圆角方框, 选中=蓝底白勾(与工具主题色一致); 禁用置灰;
    · 命中区 = 框 + 文字(见 hitButton): 旧教训 —— 只认指示器会"点不动",
      整块可点又"点旁边空白也选中"; 控件保持自然大小, 框+文字就是全部内容;
    · 点击 = 每次物理点击恰好切换一次(见 mouseDoubleClickEvent, 连续快击不丢击);
    · NoFocus: 点击不抢焦点(勾选框无键盘需求)。

    ⚠ 离屏平台不执行真实绘制, **测不出**这类裁切/悬停态问题, 必须真机抓屏。
    """

    _BOX = 16                                   # 指示器边长(逻辑像素)
    _PAD = 8                                    # 指示器与文字的间距

    def __init__(self, text="", parent=None):
        super().__init__(parent)
        self.setCheckable(True)
        self.setCursor(Qt.PointingHandCursor)
        self.setFocusPolicy(Qt.NoFocus)
        if text:
            self.setText(text)

    def sizeHint(self):
        fm = QFontMetrics(self.font())
        w = self._BOX + self._PAD + fm.horizontalAdvance(self.text()) + 4
        return QSize(w, max(self._BOX, fm.height()) + 6)

    def hitButton(self, pos):
        """框 + 文字可点, 控件右侧空白不可点(旧教训: 点旁边空白也选中)。"""
        if not self.rect().contains(pos):
            return False
        fm = QFontMetrics(self.font())
        text_w = fm.horizontalAdvance(self.text())
        return pos.x() <= self._BOX + self._PAD + text_w + 2

    def mouseDoubleClickEvent(self, ev):
        """连续快速点击: 第二击被 Qt 派发成双击(QAbstractButton 不处理双击,
        会吞掉那一击) —— 就地补一次切换, 每次物理点击恰好切换一次。"""
        if ev.button() == Qt.LeftButton:
            self.setChecked(not self.isChecked())
            ev.accept()
            return
        super().mouseDoubleClickEvent(ev)

    def paintEvent(self, _ev):
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        checked = self.isChecked()
        enabled = self.isEnabled()
        d = self._BOX
        r = QRect(1, (self.height() - d) // 2, d, d)
        # 方框: 选中=蓝底白勾, 未选=白底灰框; 禁用整体置灰(主题蓝 #2563eb)
        if checked:
            border, fill = "#2563eb", "#2563eb"
            mark = QColor("#ffffff" if enabled else "#c7d7fe")
        else:
            border, fill = (("#c9d4e4", "#ffffff") if enabled
                            else ("#d5dde8", "#f1f5f9"))
            mark = None
        p.setPen(QPen(QColor(border), 1.4))
        p.setBrush(QColor(fill))
        p.drawRoundedRect(r, 4, 4)
        if mark is not None:
            p.setPen(QPen(mark, 2.2, Qt.SolidLine, Qt.RoundCap, Qt.RoundJoin))
            x0, y0, x1, y1 = r.left(), r.top(), r.right(), r.bottom()
            p.drawPolyline([QPoint(x0 + 3, y0 + d // 2),
                            QPoint(x0 + d * 5 // 12, y1 - 3),
                            QPoint(x1 - 3, y0 + 3)])
        # 文字: 指示器右侧, 垂直居中(原生观感); 禁用灰字
        p.setPen(QColor("#94a3b8" if not enabled else "#1e293b"))
        p.setFont(self.font())
        p.drawText(QRect(d + self._PAD, 0, self.width() - d - self._PAD,
                         self.height()),
                   int(Qt.AlignVCenter | Qt.AlignLeft), self.text())


class CompactSpin(QSpinBox):
    """窄宽度数字框(如「测试次数」): 右侧按钮区的点击重定向到**文本末尾**。

    ★ 问题(用户 2026-11-03): QSpinBox 右侧那条 20px 是上下按钮的预留区(全局 QSS
      给按钮留位), 它不属于文本编辑区 —— 点那里光标不动, 看起来"点了没反应"。
    ★ 修法: 任何点击都把光标放到数字末尾(数字很短, 末尾即自然位置), 整个框
      点哪儿都有反应; 上下按钮的点击行为不受影响(在 super() 之后仅补光标)。
    """

    def mousePressEvent(self, ev):
        super().mousePressEvent(ev)
        le = self.lineEdit()
        le.setCursorPosition(len(le.text()))
        le.deselect()

    def mouseDoubleClickEvent(self, ev):
        """双击默认会全选 —— 数字框没有"全选替换"的场景, 保持与单击一致(光标到末尾)。"""
        super().mouseDoubleClickEvent(ev)
        le = self.lineEdit()
        le.setCursorPosition(len(le.text()))
        le.deselect()


class _HistComboDelegate(QStyledItemDelegate):
    """历史下拉项 delegate: 每项右侧绘制 ✕, 点击即删除该条历史(用户要求)。"""

    _W = 20                    # ✕ 命中区宽度(与 _HistCombo 共用命中判定)

    def paint(self, painter, option, index):
        super().paint(painter, option, index)   # 先画原生文本
        rect = option.rect
        painter.save()
        f = painter.font()
        f.setPixelSize(12)
        painter.setFont(f)
        hovered = bool(option.state & QStyle.State_MouseOver)
        painter.setPen(QColor("#dc2626" if hovered else "#b6c0cc"))
        painter.drawText(QRect(rect.right() - self._W, rect.top(),
                               self._W - 4, rect.height()),
                         Qt.AlignCenter, "\u2715")
        painter.restore()


class _FitCombo(NoWheelComboBox):
    """内容自适应的下拉框基类(带/不带历史删除功能的下拉都用它)。

    ★ 解决三个 Qt 坑(2026-09-23 逐个实测):
      1. editable combo 的 AdjustToContents 不随输入变化 → fit_width() 自算
      2. popup 宽度不采用 view.sizeHint/maxWidth → showPopup 后 setFixedSize
      3. sizeHintForRow 在 clear+addItems 后返回 -1 → 高度用首行高×行数
    """

    _POPUP_PAD = 48        # ✕/内边距/安全余量

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setView(_FitListView(self))

    def _font_metrics(self):
        """取用于测量的字体: 可输入下拉用 lineEdit, 只读下拉用自身"""
        le = self.lineEdit()
        return (le or self).fontMetrics()

    def longest_item_width(self):
        fm = self._font_metrics()
        return max([fm.horizontalAdvance(self.itemText(i))
                    for i in range(self.count())] or [0])

    def fit_width(self):
        """宽度 = max(当前值, 最长项) —— 输入型下拉(测试APP/设备名称)。

        ★ 取最长项: 这样输入框与弹出的历史列表**等宽**, 且长条目也能显示完整
        (用户要求: 两者长度一致; 之前按当前值算, 删除后输入框缩短而列表仍宽,
        出现"一个长一个短")
        """
        fm = self._font_metrics()
        w = max(fm.horizontalAdvance(self.currentText()),
                self.longest_item_width()) + 60
        self.setFixedWidth(max(70, min(w, 420)))

    def fit_width_to_items(self):
        """宽度按「最长项」自适应(选择型下拉: 模板/基准图/APP组)"""
        w = self.longest_item_width() + 60
        self.setFixedWidth(max(70, min(w, 420)))

    def _row_height(self):
        """列表行高(px)。

        ★ 不能用 fontMetrics().height()+8 估算: 真机行高由 delegate 的
        sizeHint 决定(约 24px, 受 QSS 字体与 DPI 影响), 比字体高多 4~8px;
        低估会让 popup 高度不足 → 出现滚动条(用户实测: 需要滑动才能看完)。
        """
        view = self.view()
        model = view.model()
        if model is None or model.rowCount() == 0:
            return view.fontMetrics().height() + 8
        # ① 首选「已布局后的真实行高」—— 含 QSS 内边距/DPI 缩放, 最准
        rect = view.visualRect(model.index(0, 0))
        if rect.height() > 0:
            return rect.height()
        # ② 退而求其次: Qt 按实际渲染算的行高
        h = view.sizeHintForRow(0)
        if h > 0:
            return h
        # ③ 最后: delegate.sizeHint(可能不含 QSS padding, 故只是兜底)
        opt = QStyleOptionViewItem()
        opt.font = view.font()
        opt.fontMetrics = QFontMetrics(opt.font)
        size = view.itemDelegate().sizeHint(opt, model.index(0, 0))
        return size.height() if size.height() > 0 else view.fontMetrics().height() + 8

    def fit_popup_now(self):
        """按内容调整 popup 宽度(仅当它正打开时)。

        ★ 只干预**宽度**, 高度交给 Qt —— QComboBoxPrivateContainer 自己会按
        view 内容算高度; 之前用 setFixedSize 连高度一起硬设, 因数不准导致
        「内容多了不变大 / 底部多一行空白」(用户真机实测)。最小干预更稳。
        """
        popup = self.view().window()
        if popup is None or not popup.isVisible():
            return
        # 高度: 先让 view 精确等于内容高, 再让 popup 自己算(含它自身的边框)。
        # ★ 直接给 popup 设"内容高"会少算 2px 边框 → view 差 2px → 出滚动条,
        #   视觉上就是底部多一条空白(用户实测)
        rows = self.count()
        if rows:
            self.view().setFixedHeight(self._row_height() * rows)
            popup.adjustSize()
        else:
            popup.setFixedHeight(30)
        # ★ 宽度必须放在 adjustSize **之后** —— adjustSize 会把宽度也算掉
        if popup.width() != self.width():
            popup.setFixedWidth(self.width())   # 与输入框等宽(用户要求)
        # 诊断日志(真机排查用): 项数 / 实际尺寸 / 行高
        log.info(f"[下拉] 项数={self.count()} 输入框宽={self.width()} "
                 f"popup={popup.width()}x{popup.height()} "
                 f"view={self.view().width()}x{self.view().height()} "
                 f"行高={self._row_height()} "
                 f"滚动条={self.view().verticalScrollBar().maximum()} "
                 f"可见={popup.isVisible()}")

    def set_refresh(self, cb):
        """登记一个"下拉每次打开前"的回调(内容会变的下拉用, 如模板目录)"""
        self._refresh_cb = cb

    def hidePopup(self):
        import time as _t
        dt = (_t.monotonic() - getattr(self, "_shown_at", 0)) * 1000
        if dt < 400:
            from core.logger import get_logger
            get_logger().info(f"[下拉] 展开后 {dt:.0f}ms 就被关闭了(疑似被抢焦点/重建)")
        super().hidePopup()

    def showPopup(self):
        # ★ 打开/关闭都记一笔(带毫秒): 用户反馈过"概率性点一下就收起", 而 offscreen
        #   复现不出来 —— 有这行日志就能看出是 show 之后极短时间内被 hide(自己关的),
        #   还是压根没 show 成功(被别处抢了焦点/重建了控件)。
        import time as _t
        self._shown_at = _t.monotonic()
        from core.logger import get_logger
        get_logger().debug(f"[下拉] showPopup (可见={self.view().isVisible()})")
        cb = getattr(self, "_refresh_cb", None)
        if cb:
            try:
                cb()
            except Exception as e:      # 刷新失败不能挡住下拉
                from core.logger import get_logger
                get_logger().debug(f"[ui] 下拉刷新失败(忽略): {e}")
        super().showPopup()
        self.fit_popup_now()


class _FitListView(QListView):
    """弹出列表: sizeHint 宽度按「最长项」计算。

    ★ combo 显示 popup 时是按 `view.sizeHint()` 决定宽度的, 设 minimumWidth
    无效(所以删除项后宽度不会缩) —— 必须重写 sizeHint 才真正跟随内容。
    """

    _PAD = 48      # ✕ 命中区(20) + 内边距 + 安全余量

    def sizeHint(self):
        s = super().sizeHint()
        model = self.model()
        if model is None:
            return s
        fm = self.fontMetrics()
        longest = 0
        for i in range(model.rowCount()):
            txt = model.data(model.index(i, 0)) or ""
            longest = max(longest, fm.horizontalAdvance(str(txt)))
        return QSize(max(s.width(), longest + self._PAD), s.height())


class _HistCombo(_FitCombo):
    """历史下拉框: 点击项右侧 ✕ 删除该条历史(继承 _FitCombo 的自适应尺寸)。

    ★ 必须用事件过滤器而非 delegate.editorEvent —— QAbstractItemView 处理
    普通点击时**不调用** editorEvent(那只在编辑场景触发), 所以点击会走
    Qt 默认行为把该项填进输入框(用户实测: 点 ✕ 反而填入该记录)。
    在 viewport 上消费 MouseButtonRelease 才能既删除又阻止选中。
    """

    removed = Signal(int)      # 被删项行号

    def __init__(self, parent=None):
        super().__init__(parent)
        self.view().viewport().installEventFilter(self)

    def eventFilter(self, obj, ev):
        if obj is self.view().viewport() and ev.type() == QEvent.MouseButtonRelease:
            pos = mouse_xy(ev)
            idx = self.view().indexAt(pos)
            if idx.isValid():
                rect = self.view().visualRect(idx)
                if pos.x() >= rect.right() - _HistComboDelegate._W:
                    self.removed.emit(idx.row())
                    return True            # 消费事件: 不选中该项
        return super().eventFilter(obj, ev)


class CaseListWidget(QListWidget):
    """用例列表:行内 ↑↓ 箭头 = delegate 绘制 + 命中计算。

    ★ item 保持完全原生(勾选/选中/拖拽/拖拽快照全走 Qt 管线)。
    ⚠ 历史教训:setItemWidget(行内真控件)与原生管线冲突 —— 盖 indicator、
    拦截选中/拖拽、按钮点不到,四连坑(2026-09-21 实测);自定义 QDrag
    重写 startDrag 也会断 InternalMove 管线,都别再碰。
    """

    moved = Signal()

    def __init__(self):
        super().__init__()
        self.setDragEnabled(True)
        self.setAcceptDrops(True)
        self.setDragDropMode(QAbstractItemView.InternalMove)
        self.setSelectionMode(QAbstractItemView.SingleSelection)
        self.setDefaultDropAction(Qt.MoveAction)
        self._arrow_w = 44          # 右侧箭头命中区宽(↑22 + ↓22)
        self.setItemDelegate(CaseItemDelegate(self))
        # ★ 右键菜单(2026-10-19 用户要求): 复制/粘贴右键选中的用例。
        #   菜单内容由主窗口构建(item 的 UserRole/CASE_STATE_ROLE 只有它认识)。
        self.setContextMenuPolicy(Qt.CustomContextMenu)
        self.customContextMenuRequested.connect(self._on_context_menu)

    def _on_context_menu(self, pos):
        owner = getattr(self, "_owner", None)
        if owner is not None and hasattr(owner, "_show_case_context_menu"):
            owner._show_case_context_menu(pos)

    def keyPressEvent(self, event):
        """Ctrl+C / Ctrl+V 与右键菜单同源(焦点在用例列表上时生效)。"""
        owner = getattr(self, "_owner", None)
        if owner is not None and event.matches(QKeySequence.Copy):
            owner._copy_current_case()
            event.accept()
            return
        if owner is not None and event.matches(QKeySequence.Paste):
            owner._paste_current()
            event.accept()
            return
        super().keyPressEvent(event)

    def set_owner(self, win):
        self._owner = win

    def mousePressEvent(self, event):
        # 箭头命中:直接执行移动,不进基类(避免同时改选中)
        if event.button() == Qt.LeftButton and getattr(self, "_owner", None):
            pos = mouse_xy(event)
            row, delta = self.itemDelegate().arrow_hit(pos)
            if row is not None:
                item = self.item(row)
                if item is not None:
                    self.setCurrentRow(row)
                    # arrow_hit 只认组头: ↑↓ 移动的是用例组顺序
                    self._owner._move_group(
                        item.data(CASE_STATE_ROLE), delta)
                    event.accept()
                    return
            # ★ 行首「启用/不启用」状态块(用户 2026-12-08): 点击切换勾选。
            #   Win11 原生勾选标记不可见, 状态块由 delegate 画在 icon 位;
            #   这里拦下该区域, 避免同时触发原生指示器造成双切换。
            idx = self.indexAt(pos)
            if idx.isValid():
                item = self.item(idx.row())
                if (item is not None and item.data(Qt.UserRole)
                        and 0 <= pos.x() <= CASE_CHIP_W + 26):
                    checked = item.checkState() == Qt.Checked
                    self.setCurrentRow(idx.row())
                    item.setCheckState(
                        Qt.Unchecked if checked else Qt.Checked)
                    event.accept()
                    return
        super().mousePressEvent(event)

    def dropEvent(self, event):
        if event.source() is not self:
            return super().dropEvent(event)
        super().dropEvent(event)
        event.accept()
        # ★ 必须延迟到下一拍:dropEvent 内同步 clear() 重建列表会弄坏 Qt
        #   拖拽循环的内部状态(表现为只能拖一次,之后再拖无反应)
        QTimer.singleShot(0, self.moved.emit)


def apply_case_icon(case_list, item, state):
    """刷新用例行首[启用/不启用]块+状态灯。

    ★ setIcon 也会触发 itemChanged; 这里屏蔽信号, 否则与勾选槽互相递归。
    """
    case_list.blockSignals(True)
    try:
        item.setIcon(case_row_icon(item.checkState() == Qt.Checked, state))
    finally:
        case_list.blockSignals(False)


class CaseItemDelegate(QStyledItemDelegate):
    """原生 item 之上补绘右侧 ↑↓ 箭头(纯绘制,不干扰原生列表管线)。
    状态灯不在 delegate 里 —— 画在名字后面需要字体度量,中文字体下会和
    文字重叠(实测);改用 item 的 icon 位:原生布局排在勾选框后、用例名前。"""

    def __init__(self, view):
        super().__init__(view)
        self._view = view

    def paint(self, painter, option, index):
        # ★ 去掉 item 的虚线焦点框(点击勾选框/选中行后出现的那圈虚线):
        #   直接清掉 State_HasFocus, 比 QSS `outline:none` 可靠(用户 2026-11-27)。
        option = QStyleOptionViewItem(option)
        option.state &= ~QStyle.State_HasFocus
        super().paint(painter, option, index)   # 原生:勾选框 + icon(灯) + 用例名
        # ★ 只有用例组头保留 ↑↓(移动组顺序, 用户 2026-12-08);
        #   用例行改为在「排序」窗口里手动排序, 行尾箭头去掉。
        is_group = (index.data(Qt.UserRole) is None
                    and bool(index.data(CASE_STATE_ROLE)))
        if not is_group:
            return
        rect = option.rect
        painter.save()
        f = painter.font()
        f.setBold(True)
        f.setPixelSize(14)
        painter.setFont(f)
        painter.setPen(QColor("#2563eb" if option.state & QStyle.State_Selected else "#64748b"))
        w = _ARROW_W // 2
        right = rect.right() - 2
        painter.drawText(QRect(right - 2 * w, rect.top(), w, rect.height()),
                         Qt.AlignCenter, "↑")
        painter.drawText(QRect(right - w, rect.top(), w, rect.height()),
                         Qt.AlignCenter, "↓")
        painter.restore()

    def arrow_hit(self, pos):
        """pos(视口坐标)落在哪个**组头**箭头上 → (row, ±1);未命中 → (None, 0)"""
        view = self._view
        idx = view.indexAt(pos)
        row = idx.row() if idx.isValid() else -1
        if row < 0:
            return None, 0
        item = view.item(row)
        if (item is None or item.data(Qt.UserRole) is not None
                or not item.data(CASE_STATE_ROLE)):
            return None, 0
        rect = view.visualItemRect(item)
        if pos.x() < rect.right() - _ARROW_W:
            return None, 0
        mid = rect.right() - _ARROW_W // 2
        return row, (-1 if pos.x() < mid else +1)


def make_hint_label(text, color, align=Qt.AlignLeft):
    """工具栏下方提示行里的一段文字。

    ★ 水平策略 Ignored + 自动换行: 长文本(报告路径/配置长值)只在行内换行,
      不参与窗口宽度决策, 不会把窗口撑大(用户两次反馈过)。
    """
    lbl = QLabel(text)
    lbl.setStyleSheet(f"color:{color};")
    lbl.setWordWrap(True)
    lbl.setMinimumWidth(0)
    lbl.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
    lbl.setAlignment(align | Qt.AlignVCenter)
    return lbl


class _LogHintLabel(QLabel):
    """隐藏提示行的文字标签: 内容变化时写进运行日志(界面已不显示这些提示)."""

    def __init__(self, text, color, align, sink=None):
        super().__init__(text)
        self.setStyleSheet(f"color:{color};")
        self.setWordWrap(True)
        self.setMinimumWidth(0)
        self.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        self.setAlignment(align | Qt.AlignVCenter)
        self._sink = sink
        self._last = str(text or "")

    def setText(self, text):
        text = str(text or "")
        super().setText(text)
        if not text:
            self._last = ""
            return
        if text != self._last and self._sink is not None:
            self._last = text
            try:
                self._sink(text)
            except Exception:
                pass


def build_hint_row(file_text="未选中用例", status_text="就绪", on_text=None):
    """提示行: 用例状态(左) | 运行状态(中) | 环境提示(右)。

    ★ 用户 2026-12-11: 界面上不再显示这一行, 三条提示统一进运行日志 ——
      on_text 收到每次文字变化, 由调用方写日志。

    返回 (bar, file_label, status_label, env_status)。
    """
    bar = QWidget()
    lay = QHBoxLayout(bar)
    lay.setContentsMargins(0, 0, 0, 0)
    lay.setSpacing(16)
    file_label = _LogHintLabel(file_text, "#94a3b8", Qt.AlignLeft, on_text)
    status_label = _LogHintLabel(status_text, "#64748b", Qt.AlignHCenter,
                                 on_text)
    env_status = _LogHintLabel("", "#94a3b8", Qt.AlignRight, on_text)
    lay.addWidget(file_label, 2)
    lay.addWidget(status_label, 3)
    lay.addWidget(env_status, 2)
    return bar, file_label, status_label, env_status


def hide_for_close(win):
    """关窗做重清理前先藏窗口并处理一次事件。

    ★ 用户 2026-12-10: 2.0.58 关闭工具时界面短暂"无响应" —— 关窗路径要同步等
      SSH/后台线程收尾(最长几十秒), 这段时间事件循环不转, Windows 就把还可见的
      窗口标成"未响应"。先把窗口藏掉, 用户感知就是立即关闭。
    """
    try:
        from PySide6.QtWidgets import QApplication
        win.hide()
        QApplication.processEvents()
    except Exception:
        pass
