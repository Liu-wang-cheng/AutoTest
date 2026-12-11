# -*- coding: utf-8 -*-
"""统一的无边框卡片弹窗(用户 2026-12-10: 后续所有弹窗都保持卡片式, 去掉外框).

新写的确认/提示弹窗请继承 `CardDialog` 或直接用 `card_message`,
不要再用系统 QMessageBox —— 那样会重新出现原生外框, 风格不一致。
"""
from PySide6.QtCore import QEvent, QObject, Qt, QTimer
from PySide6.QtWidgets import (QBoxLayout, QDialog, QHBoxLayout, QLabel,
                               QPushButton, QSizeGrip, QVBoxLayout, QWidget)


class _CardDragger(QObject):
    """无边框卡片窗口拖动: 按住卡片空白处(非按钮/输入框等交互控件)移动窗口.

    无边框后没有标题栏, 不补这个的话弹窗就完全挪不动(用户 2026-12-11)。
    """

    def __init__(self, dialog, card):
        super().__init__(card)
        self._dialog = dialog
        self._offset = None
        card.installEventFilter(self)

    def eventFilter(self, obj, ev):
        dlg = getattr(self, "_dialog", None)
        if dlg is None:
            return False
        t = ev.type()
        if t == QEvent.MouseButtonPress and ev.button() == Qt.LeftButton:
            self._offset = (ev.globalPosition().toPoint()
                            - dlg.frameGeometry().topLeft())
            return True
        if t == QEvent.MouseMove and self._offset is not None:
            if ev.buttons() & Qt.LeftButton:
                dlg.move(ev.globalPosition().toPoint() - self._offset)
            else:
                self._offset = None
            return True
        if t == QEvent.MouseButtonRelease and ev.button() == Qt.LeftButton:
            self._offset = None
            return True
        return False


class _ShowCenter(QObject):
    """弹窗第一次显示后挪到屏幕中央(无边框窗口默认会被系统随便摆)."""

    def __init__(self, dialog):
        super().__init__(dialog)
        self._dialog = dialog

    def eventFilter(self, obj, ev):
        # getattr: 对话框回收时 Python 属性可能已清空, 不能直接取(self._dialog)
        dlg = getattr(self, "_dialog", None)
        if ev.type() == QEvent.Show and dlg is not None and obj is dlg:
            dlg.removeEventFilter(self)
            QTimer.singleShot(0, self._center)
        return False

    def _center(self):
        dlg = getattr(self, "_dialog", None)
        if dlg is None:
            return
        try:
            scr = dlg.screen()
            if scr is None:
                return
            geo = dlg.frameGeometry()
            geo.moveCenter(scr.availableGeometry().center())
            dlg.move(geo.topLeft())
        except RuntimeError:
            return      # 弹窗已销毁(单次定时器还没跑), 无需居中

_CARD_QSS = """
QDialog { background: transparent; }
QWidget#cardDialogCard {
    background: #ffffff; border: 1px solid #e4e8ee; border-radius: 10px;
}
QLabel#cardDialogTitle { color: #1e293b; font-size: 16px; font-weight: 700; }
QLabel#cardDialogBody { color: #475569; font-size: 12px; }
QPushButton { background: #ffffff; border: 1px solid #d9dee6;
              border-radius: 6px; padding: 7px 18px; color: #475569; }
QPushButton:hover { border-color: #2563eb; color: #2563eb; }
QPushButton:focus { outline: none; }
QPushButton#cardPrimary { background: #2563eb; color: #ffffff;
                          border: none; font-weight: 600; }
QPushButton#cardPrimary:hover { background: #1d4fd7; }
/* 关闭 X: 淡灰底 + 深灰字, 白底上也要看得清(用户 2026-12-11) */
QPushButton#cardClose { background: #eef2f7; border: none; color: #475569;
                        font-size: 17px; font-weight: 600; padding: 0;
                        border-radius: 12px; }
QPushButton#cardClose:hover { background: #fee2e2; color: #dc2626; }
QPushButton#cardClose:pressed { background: #fecaca; color: #b91c1c; }
"""


#: 把已有 QDialog 变成"无外框卡片窗口"用的样式.
#: ★ WA_TranslucentBackground 的顶层窗口不画自己的背景 —— 写在 QDialog 上的
#:   白色背景实际是透明的(用户 2026-12-11 实测), 所以必须像 OTA 弹窗
#:   (gui/update_ui.py 的 updateCard) 那样, 在窗口里套一层内部白色卡片。
_CARD_WINDOW_QSS = """
QDialog { background: transparent; }
QWidget#cardDialogPanel { background: #ffffff; border: 1px solid #e4e8ee;
                          border-radius: 10px; }
/* 按钮样式与 OTA 更新弹窗(update_ui.update_message)保持一致 */
QPushButton { background: #ffffff; border: 1px solid #d9dee6;
              border-radius: 6px; padding: 7px 18px; color: #475569; }
QPushButton:hover { border-color: #2563eb; color: #2563eb; }
QPushButton:focus { outline: none; }
QPushButton:disabled { background: #f8fafc; border-color: #e4e8ee;
                       color: #b6bec9; }
/* 主按钮配色: 用动态属性而不是 :default —— 有些对话框有意关掉了回车默认键,
   标成默认会重新引入"回车误关窗"的老问题(见 dialogs.PreconditionEditDialog) */
QPushButton[cardPrimary="true"] { background: #2563eb; color: #ffffff;
                                  border: none; font-weight: 600; }
QPushButton[cardPrimary="true"]:hover { background: #1d4fd7; }
/* 表格行内的小按钮(编辑/删除等): 单元格只有 60px 宽, 通用 18px 内边距会把
   文字挤变形, 用紧凑内边距 */
QPushButton#tableActionBtn { padding: 3px 8px; }
"""


#: 默认按钮(蓝色主按钮)的文案 —— 老对话框不少没显式 setDefault,
#: Qt 会把第一个按钮(常是「取消」)当默认, 主按钮反而是灰的(用户 2026-12-11)
_PRIMARY_TEXTS = ("确定", "保存", "创建", "确认", "开始", "应用", "导入",
                  "升级", "更新", "安装", "生成", "添加", "保存模板")


def _mark_primary_button(dialog):
    """没有显式默认按钮时, 把肯定类按钮标成默认(→ OTA 同款蓝色).

    否则 Qt 会把第一个按钮(常常是「取消」)自动当成默认, 主按钮反而变灰。
    """
    buttons = dialog.findChildren(QPushButton)
    chosen = next((b for b in buttons if b.isDefault()), None)
    if chosen is None:
        chosen = next((b for b in buttons
                       if b.objectName() in ("primaryBtn", "runBtn")), None)
    if chosen is None:
        for text in _PRIMARY_TEXTS:
            chosen = next((b for b in buttons
                           if b.text().strip() == text), None)
            if chosen is not None:
                break
    if chosen is None:
        return
    chosen.setProperty("cardPrimary", True)
    chosen.style().unpolish(chosen)
    chosen.style().polish(chosen)
    # ★ 看**主按钮自己**有没有被关掉 autoDefault(不能看任意按钮: 对话框里
    #   的「＋ 添加…」默认是 autoDefault=True, 会把守卫绕过, 回车就关窗)
    if not chosen.autoDefault() and not chosen.isDefault():
        return      # 对话框有意关掉了回车默认键: 只改配色, 不改键盘行为
    chosen.setDefault(True)
    for btn in buttons:
        if btn is not chosen:
            btn.setAutoDefault(False)   # 防止 Qt 把「取消」当默认键/蓝色


def make_card_dialog(dialog, close=True, grip=False):
    """把已有 QDialog 改成无边框卡片, 供历史对话框统一风格.

    做法: 窗口本身透明无边框, 原有布局整体搬进内部白色卡片
    QWidget#cardDialogPanel(样式与 OTA 更新弹窗一致)。
    ★ 关闭 X 放进**布局里的顶部一行**, 不再用浮层绝对定位 —— 浮层会压住
      对话框自己的顶部控件(选择地图区域的「清空选择」就被压过, 用户 2026-12-11)。
    close=False: 对话框自带取消/关闭按钮, 不加 X;
    grip=True: 底部额外放缩放手柄(默认关, 避免压住确定按钮)。
    """
    dialog.setWindowFlags(Qt.FramelessWindowHint | Qt.Dialog)
    dialog.setAttribute(Qt.WA_TranslucentBackground, True)
    extra = _CARD_WINDOW_QSS + """
QPushButton#cardClose { background: #eef2f7; border: none; color: #475569;
                        font-size: 17px; font-weight: 600; padding: 0;
                        border-radius: 12px; }
QPushButton#cardClose:hover { background: #fee2e2; color: #dc2626; }
QPushButton#cardClose:pressed { background: #fecaca; color: #b91c1c; }
"""
    dialog.setStyleSheet((dialog.styleSheet() or "") + extra)

    lay = dialog.layout()
    if lay is None:
        lay = QVBoxLayout(dialog)
    card = QWidget(dialog)
    card.setObjectName("cardDialogPanel")
    # ★ 卡片内布局要沿用原布局方向: 原来直接套 QVBoxLayout, 横向布局的
    #   裁剪模板弹窗(左截图/右编辑)被改成了上下堆叠(用户 2026-12-11)
    if (isinstance(lay, QBoxLayout)
            and lay.direction() in (QBoxLayout.LeftToRight,
                                    QBoxLayout.RightToLeft)):
        inner = QHBoxLayout(card)
    else:
        inner = QVBoxLayout(card)
    # 原布局的内边距/行距移到卡片里, 卡片自身贴满整个透明窗口;
    # 内边距统一不低于 18/14, 与 OTA 弹窗(20,18,20,16)接近, 老弹窗的默认
    # 9px 贴边太紧(用户 2026-12-11 要求布局美观)
    m = lay.contentsMargins()
    inner.setContentsMargins(max(m.left(), 18), max(m.top(), 14),
                             max(m.right(), 18), max(m.bottom(), 14))
    inner.setSpacing(max(lay.spacing(), 10))
    while lay.count():
        stretch = lay.stretch(0) if isinstance(lay, QBoxLayout) else 0
        item = lay.takeAt(0)
        if item is None:
            continue
        idx = inner.count()
        w = item.widget()
        sub = item.layout()
        if w is not None:
            w.setParent(card)          # 控件搬进卡片, 才能被卡片背景衬托
            inner.addWidget(w)
        elif sub is not None:
            inner.addLayout(sub)       # 子布局一并挂到卡片上(内部控件跟着走)
        else:
            inner.addItem(item)        # 弹簧 spacer
        if stretch:
            inner.setStretch(idx, stretch)   # 保留原来的伸缩比例
    lay.setContentsMargins(0, 0, 0, 0)
    lay.setSpacing(0)
    lay.addWidget(card, 1)

    if close:
        row = QHBoxLayout()
        row.setContentsMargins(0, 0, 0, 0)
        row.addStretch(1)
        btn = QPushButton("×", card)
        btn.setObjectName("cardClose")
        btn.setFixedSize(24, 24)
        btn.setToolTip("关闭")
        btn.clicked.connect(dialog.reject)
        row.addWidget(btn)
        if isinstance(inner, QVBoxLayout):
            inner.insertLayout(0, row)
        else:       # 横向布局: X 竖排放在最右端, 不破坏左右结构
            col = QVBoxLayout()
            col.setContentsMargins(0, 0, 0, 0)
            col.addLayout(row)
            col.addStretch(1)
            inner.addLayout(col)
    if grip:
        inner.addWidget(QSizeGrip(card), 0, Qt.AlignRight)
    _mark_primary_button(dialog)
    dialog._card_drag = _CardDragger(dialog, card)   # 按住空白处可拖动
    dialog._card_center = _ShowCenter(dialog)   # 持有引用, 防止被回收
    dialog.installEventFilter(dialog._card_center)
    return dialog


class CardDialog(QDialog):
    """无系统外框, 只显示内部圆角卡片; 子类往 self.body 里加内容即可."""

    def __init__(self, parent=None, title="", width=440):
        super().__init__(parent)
        self.setWindowTitle(title or "提示")
        self.setWindowFlags(Qt.FramelessWindowHint | Qt.Dialog)
        self.setAttribute(Qt.WA_TranslucentBackground, True)
        self.setFixedWidth(int(width))
        self.setStyleSheet(_CARD_QSS)
        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        self.card = QWidget()
        self.card.setObjectName("cardDialogCard")
        root.addWidget(self.card)
        self.body = QVBoxLayout(self.card)
        self.body.setContentsMargins(22, 18, 22, 16)
        self.body.setSpacing(10)
        self._close_btn = None
        self._dragger = _CardDragger(self, self.card)   # 按住空白处可拖动

    def add_close_button(self):
        """创建关闭 X 按钮(调用方把它放进标题行, 与 OTA 弹窗一致)."""
        if self._close_btn is None:
            self._close_btn = QPushButton("×", self.card)
            self._close_btn.setObjectName("cardClose")
            self._close_btn.setFixedSize(24, 24)
            self._close_btn.setToolTip("关闭")
            self._close_btn.clicked.connect(self.reject)
        return self._close_btn

    def center(self):
        scr = self.screen()
        if scr is None:
            return
        geo = self.frameGeometry()
        geo.moveCenter(scr.availableGeometry().center())
        self.move(geo.topLeft())

    def exec(self):
        QTimer.singleShot(0, self.center)
        return super().exec()


def card_message(parent, heading, body="", buttons=None, default=0,
                 title="提示", width=460):
    """卡片式提示/确认框; 返回被点击按钮文本(关窗返回 "")."""
    dialog = CardDialog(parent, title=title, width=width)
    head = QHBoxLayout()
    label = QLabel(str(heading or "提示"))
    label.setObjectName("cardDialogTitle")
    label.setWordWrap(True)
    head.addWidget(label, 1)
    head.addWidget(dialog.add_close_button(), 0, Qt.AlignTop)
    dialog.body.addLayout(head)
    text = QLabel(str(body or ""))
    text.setObjectName("cardDialogBody")
    text.setTextFormat(Qt.PlainText)      # 错误详情里可能有 <...>, 不当富文本解析
    text.setWordWrap(True)
    text.setTextInteractionFlags(Qt.TextSelectableByMouse)
    dialog.body.addWidget(text)
    row = QHBoxLayout()
    row.addStretch(1)
    picked = {"value": ""}
    for i, name in enumerate(list(buttons or ["确定"])):
        btn = QPushButton(str(name))
        if i == default:
            btn.setObjectName("cardPrimary")
            btn.setDefault(True)
        btn.clicked.connect(
            lambda _c=False, txt=str(name): (picked.update(value=txt),
                                             dialog.accept()))
        row.addWidget(btn)
    dialog.body.addLayout(row)
    dialog.exec()
    return picked["value"]
