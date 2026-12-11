# -*- coding: utf-8 -*-
"""统一的无边框卡片弹窗(用户 2026-12-10: 后续所有弹窗都保持卡片式, 去掉外框).

新写的确认/提示弹窗请继承 `CardDialog` 或直接用 `card_message`,
不要再用系统 QMessageBox —— 那样会重新出现原生外框, 风格不一致。
"""
from PySide6.QtCore import QEvent, QObject, Qt, QTimer
from PySide6.QtWidgets import (QDialog, QHBoxLayout, QLabel, QPushButton,
                               QSizeGrip, QVBoxLayout, QWidget)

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
QPushButton#cardClose { background: transparent; border: none;
                        color: #94a3b8; font-size: 18px; padding: 0;
                        border-radius: 12px; }
QPushButton#cardClose:hover { background: #fee2e2; color: #dc2626; }
"""


#: 把已有 QDialog 直接变成"无外框卡片窗口"用的样式
_CARD_WINDOW_QSS = """
QDialog { background: #ffffff; border: 1px solid #e4e8ee;
          border-radius: 10px; }
"""


class _CardCloseKeeper(QObject):
    """给无外框窗口在右上角放一个关闭 X, 并跟随窗口大小定位."""

    def __init__(self, dialog):
        super().__init__(dialog)
        self.dialog = dialog
        self.btn = QPushButton("×", dialog)
        self.btn.setObjectName("cardClose")
        self.btn.setFixedSize(24, 24)
        self.btn.setToolTip("关闭")
        self.btn.clicked.connect(dialog.reject)
        self.btn.raise_()
        # 无边框窗口保留右下角缩放手柄(截图查看/模板裁剪等工具窗口需要)
        self.grip = QSizeGrip(dialog)
        self.grip.setFixedSize(16, 16)
        self.grip.raise_()
        dialog.installEventFilter(self)

    def eventFilter(self, obj, event):
        # 关闭/销毁过程中也可能收到 Resize, 此时 Python 侧属性可能已不可用
        try:
            dialog = getattr(self, "dialog", None)
            btn = getattr(self, "btn", None)
            if (dialog is obj and btn is not None
                    and event.type() == QEvent.Resize):
                btn.move(dialog.width() - 30, 8)
                btn.raise_()
                grip = getattr(self, "grip", None)
                if grip is not None:
                    grip.move(dialog.width() - 18, dialog.height() - 18)
                    grip.raise_()
        except (RuntimeError, AttributeError):
            pass
        return False


def make_card_dialog(dialog, close=True):
    """把已有 QDialog 改成无边框卡片(不改原有布局), 供历史对话框统一风格."""
    dialog.setWindowFlags(Qt.FramelessWindowHint | Qt.Dialog)
    dialog.setAttribute(Qt.WA_TranslucentBackground, True)
    extra = _CARD_WINDOW_QSS + """
QPushButton#cardClose { background: transparent; border: none;
                        color: #94a3b8; font-size: 18px; padding: 0;
                        border-radius: 12px; }
QPushButton#cardClose:hover { background: #fee2e2; color: #dc2626; }
"""
    dialog.setStyleSheet((dialog.styleSheet() or "") + extra)
    if close:
        dialog._card_close_keeper = _CardCloseKeeper(dialog)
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

    def add_close_button(self):
        """在卡片右上角放关闭 X(无标题栏时用)."""
        if self._close_btn is None:
            self._close_btn = QPushButton("×", self.card)
            self._close_btn.setObjectName("cardClose")
            self._close_btn.setFixedSize(24, 24)
            self._close_btn.setToolTip("关闭")
            self._close_btn.clicked.connect(self.reject)
            self._close_btn.raise_()
        return self._close_btn

    def resizeEvent(self, event):
        super().resizeEvent(event)
        if self._close_btn is not None:
            self._close_btn.move(self.card.width() - 30, 8)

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
    dialog.add_close_button()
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
