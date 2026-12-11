# -*- coding: utf-8 -*-
"""启动登录窗口: AP 同款账号密码登录(只验证身份, 不做权限限制)."""
import os
import time

from PySide6.QtCore import QSettings, QSize, QThread, QTimer, Qt, Signal
from PySide6.QtCore import QRect
from PySide6.QtGui import (QColor, QFontMetrics, QPainter, QPainterPath,
                           QPen, QPixmap)
from PySide6.QtWidgets import (QCheckBox, QDialog, QHBoxLayout, QLabel,
                               QLineEdit, QPushButton, QSizePolicy,
                               QToolButton, QVBoxLayout, QWidget)

from core import account
from core.version import __version__

_QSS = """
QDialog { background: #f4f6f9; }
QWidget#loginCard {
    background: #ffffff; border: 1px solid #e4e8ee; border-radius: 10px;
}
QLabel#brandTitle { color: #1e293b; font-size: 17px; font-weight: 700; }
QLabel#brandSub { color: #94a3b8; font-size: 12px; }
QLabel#fieldLabel { color: #475569; font-size: 12px; }
QLabel#errorText { color: #dc2626; font-size: 12px; }
QLineEdit {
    background: #ffffff; border: 1px solid #94a3b8; border-radius: 7px;
    padding: 7px 10px; color: #1e293b; font-size: 13px;
    selection-background-color: #dbeafe;
}
QLineEdit:focus { border: 1px solid #2563eb; }
QLineEdit[invalid="true"] { border: 1px solid #dc2626; }
QPushButton#primary {
    background: #2563eb; color: #ffffff; border: none; border-radius: 7px;
    padding: 9px 16px; font-size: 13px; font-weight: 600;
}
QPushButton#primary:hover { background: #1d4fd7; }
QPushButton:focus { outline: none; }
QPushButton#primary:disabled { background: #a9c4f2; }
QPushButton#link {
    background: transparent; border: none; color: #2563eb; padding: 4px 2px;
    font-size: 12px;
}
QPushButton#link:hover { color: #1d4fd7; }
QPushButton#link:disabled { color: #a8b3c2; }
QLabel#version { color: #94a3b8; font-size: 11px; }
QCheckBox { color: #475569; font-size: 12px; spacing: 6px; }
QCheckBox::indicator { width: 15px; height: 15px; }
QToolButton#eye {
    background: transparent; border: none; color: #94a3b8; padding: 2px 6px;
    font-size: 11px;
}
QToolButton#eye:hover { color: #2563eb; }
QPushButton#close {
    background: transparent; border: none; color: #94a3b8;
    font-size: 18px; border-radius: 13px;
}
QPushButton#close:hover { background: #fee2e2; color: #dc2626; }
"""


def _eye_icon(opened):
    """画一个简洁的眼睛图标(系统 emoji 字体不一定有)."""
    pix = QPixmap(18, 18)
    pix.fill(Qt.transparent)
    p = QPainter(pix)
    p.setRenderHint(QPainter.Antialiasing)
    pen = QPen(QColor("#64748b"), 1.5)
    p.setPen(pen)
    if opened:
        p.drawEllipse(2, 5, 14, 8)
        p.setBrush(QColor("#64748b"))
        p.drawEllipse(7, 7, 4, 4)
    else:
        p.drawLine(3, 9, 15, 9)
        p.drawArc(3, 4, 12, 8, 200 * 16, 140 * 16)
    p.end()
    return pix


class _CheckBox(QCheckBox):
    """自绘勾选框(圆角方框 + 白勾), 不依赖系统主题/字体."""

    SIZE = 16
    GAP = 7

    def __init__(self, text, parent=None):
        super().__init__(text, parent)
        self._hover = False
        self.setCursor(Qt.PointingHandCursor)
        self.setSizePolicy(QSizePolicy.Fixed, QSizePolicy.Fixed)

    def sizeHint(self):
        fm = QFontMetrics(self.font())
        return QSize(self.SIZE + self.GAP + fm.horizontalAdvance(self.text())
                     + 2, max(22, fm.height() + 4))

    def enterEvent(self, ev):
        self._hover = True
        self.update()
        super().enterEvent(ev)

    def leaveEvent(self, ev):
        self._hover = False
        self.update()
        super().leaveEvent(ev)

    def paintEvent(self, _ev):
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        top = (self.height() - self.SIZE) / 2
        box = QRect(0, int(top), self.SIZE, self.SIZE)
        checked = self.isChecked()
        border = QColor("#2563eb" if (checked or self._hover)
                        else "#cbd5e1")
        p.setPen(QPen(border, 1.4))
        p.setBrush(QColor("#2563eb") if checked else QColor("#ffffff"))
        p.drawRoundedRect(box, 4, 4)
        if checked:
            pen = QPen(QColor("#ffffff"), 2.0)
            pen.setCapStyle(Qt.RoundCap)
            pen.setJoinStyle(Qt.RoundJoin)
            p.setPen(pen)
            path = QPainterPath()
            path.moveTo(box.left() + 4.0, box.top() + 8.2)
            path.lineTo(box.left() + 6.8, box.top() + 11.0)
            path.lineTo(box.left() + 12.0, box.top() + 5.2)
            p.drawPath(path)
        p.setPen(QColor("#475569"))
        text_rect = QRect(self.SIZE + self.GAP, 0,
                          self.width() - self.SIZE - self.GAP, self.height())
        p.drawText(text_rect, Qt.AlignLeft | Qt.AlignVCenter, self.text())
        p.end()


class _PasswordEdit(QLineEdit):
    """密码框: 眼睛按钮嵌在输入框内部右侧."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setEchoMode(QLineEdit.Password)
        self.setTextMargins(0, 0, 28, 0)
        self.eye = QToolButton(self)
        self.eye.setObjectName("eye")
        self.eye.setIcon(_eye_icon(False))
        self.eye.setToolTip("显示密码")
        self.eye.setCursor(Qt.PointingHandCursor)
        self.eye.setFixedSize(24, 24)
        self.eye.clicked.connect(self._toggle)

    def _toggle(self):
        if self.echoMode() == QLineEdit.Password:
            self.setEchoMode(QLineEdit.Normal)
            self.eye.setIcon(_eye_icon(True))
            self.eye.setToolTip("隐藏密码")
        else:
            self.setEchoMode(QLineEdit.Password)
            self.eye.setIcon(_eye_icon(False))
            self.eye.setToolTip("显示密码")

    def showEvent(self, ev):
        super().showEvent(ev)
        QTimer.singleShot(0, self._center_on_screen)

    def _center_on_screen(self):
        from PySide6.QtWidgets import QApplication
        screen = QApplication.primaryScreen()
        if screen is None:
            return
        area = screen.availableGeometry()
        self.move(area.center().x() - self.width() // 2,
                  area.center().y() - self.height() // 2)

    def resizeEvent(self, ev):
        super().resizeEvent(ev)
        self.eye.move(self.width() - 26, (self.height() - 24) // 2)


class _LoginWorker(QThread):
    done = Signal(dict)

    def __init__(self, username, password, parent=None):
        super().__init__(parent)
        self._username = username
        self._password = password

    def run(self):
        self.done.emit(account.login(self._username, self._password))


class LoginDialog(QDialog):
    """账号/密码 + 记住密码 + 离线登录(缓存 token)."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setWindowTitle("登录 - AP自动化测试平台")
        # 无系统外框, 只保留内部登录卡片(用户 2026-12-10)
        self.setWindowFlags(Qt.FramelessWindowHint | Qt.Dialog)
        self.setAttribute(Qt.WA_TranslucentBackground, True)
        self.setFixedWidth(420)
        self.setStyleSheet(_QSS)
        self.settings = QSettings("AutoTest", "AutoTest")
        self._worker = None
        self.offline = False
        self._offline_available = False

        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(0)

        card = QWidget()
        card.setObjectName("loginCard")
        self._card = card
        root.addWidget(card)
        lay = QVBoxLayout(card)
        lay.setContentsMargins(26, 22, 26, 22)
        lay.setSpacing(0)

        # 品牌行: 图标 + 标题
        brand = QHBoxLayout()
        brand.setSpacing(10)
        logo = QLabel()
        icon_path = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                                 "assets", "app_icon.png")
        pix = QPixmap(icon_path)
        if not pix.isNull():
            logo.setPixmap(pix.scaled(QSize(34, 34), Qt.KeepAspectRatio,
                                      Qt.SmoothTransformation))
        brand.addWidget(logo)
        titles = QVBoxLayout()
        titles.setSpacing(1)
        title = QLabel("AP自动化测试平台")
        title.setObjectName("brandTitle")
        sub = QLabel("登录后开始使用")
        sub.setObjectName("brandSub")
        titles.addWidget(title)
        titles.addWidget(sub)
        brand.addLayout(titles)
        brand.addStretch(1)
        lay.addLayout(brand)

        # 关闭按钮贴在卡片右上角(不占布局, 减少内边距影响)
        self.close_btn = QPushButton("×", card)
        self.close_btn.setObjectName("close")
        self.close_btn.setFixedSize(24, 24)
        self.close_btn.setToolTip("关闭")
        self.close_btn.clicked.connect(self.reject)
        self.close_btn.raise_()

        lay.addSpacing(20)

        user_label = QLabel("账号")
        user_label.setObjectName("fieldLabel")
        lay.addWidget(user_label)
        lay.addSpacing(5)
        self.user_edit = QLineEdit()
        self.user_edit.setPlaceholderText("请输入账号")
        self.user_edit.setMinimumHeight(34)
        lay.addWidget(self.user_edit)
        lay.addSpacing(12)

        pass_label = QLabel("密码")
        pass_label.setObjectName("fieldLabel")
        lay.addWidget(pass_label)
        lay.addSpacing(5)
        self.pass_edit = _PasswordEdit()
        self.pass_edit.setPlaceholderText("请输入密码")
        self.pass_edit.setMinimumHeight(34)
        lay.addWidget(self.pass_edit)

        lay.addSpacing(8)
        row = QHBoxLayout()
        self.remember = _CheckBox("记住密码")
        self.remember.setChecked(True)
        row.addWidget(self.remember)
        row.addStretch(1)
        self.offline_btn = QPushButton("离线登录")
        self.offline_btn.setObjectName("link")
        self.offline_btn.clicked.connect(self._offline_login)
        row.addWidget(self.offline_btn)
        lay.addLayout(row)

        lay.addSpacing(4)
        self.error_label = QLabel("")
        self.error_label.setObjectName("errorText")
        self.error_label.setWordWrap(True)
        self.error_label.setMinimumHeight(18)
        lay.addWidget(self.error_label)

        lay.addSpacing(8)
        self.login_btn = QPushButton("登 录")
        self.login_btn.setObjectName("primary")
        self.login_btn.setMinimumHeight(38)
        self.login_btn.setDefault(True)
        self.login_btn.clicked.connect(self._online_login)
        lay.addWidget(self.login_btn)

        lay.addSpacing(10)
        self.version_label = QLabel("版本 v%s" % __version__)
        self.version_label.setObjectName("version")
        self.version_label.setAlignment(Qt.AlignCenter)
        lay.addWidget(self.version_label)

        self._load_saved()
        self.pass_edit.returnPressed.connect(self._online_login)
        self.user_edit.returnPressed.connect(self._online_login)

    # ── 交互 ──
    def showEvent(self, ev):
        super().showEvent(ev)
        QTimer.singleShot(0, self._center_on_screen)

    def _center_on_screen(self):
        from PySide6.QtWidgets import QApplication
        screen = QApplication.primaryScreen()
        if screen is None:
            return
        area = screen.availableGeometry()
        self.move(area.center().x() - self.width() // 2,
                  area.center().y() - self.height() // 2)

    def resizeEvent(self, ev):
        super().resizeEvent(ev)
        if getattr(self, "close_btn", None) is not None:
            self.close_btn.move(self._card.width() - 30, 8)

    def mousePressEvent(self, ev):
        if ev.button() == Qt.LeftButton and self.windowHandle() is not None:
            self.windowHandle().startSystemMove()
            return
        super().mousePressEvent(ev)

    def _mark(self, edit, invalid):
        edit.setProperty("invalid", "true" if invalid else "false")
        edit.style().unpolish(edit)
        edit.style().polish(edit)

    def _show_error(self, text):
        self.error_label.setText(str(text or ""))

    def _set_busy(self, busy):
        self.login_btn.setEnabled(not busy)
        self.login_btn.setText("登录中…" if busy else "登 录")
        self.user_edit.setEnabled(not busy)
        self.pass_edit.setEnabled(not busy)
        self.offline_btn.setEnabled(self._offline_available and not busy)
        if busy:
            self._show_error("正在登录，请稍候…")

    # ── 本地缓存 ──
    def _load_saved(self):
        user = str(self.settings.value("account/username", "") or "")
        self.user_edit.setText(user)
        enc = str(self.settings.value("account/password", "") or "")
        if enc:
            self.pass_edit.setText(account.unprotect_text(enc))
        has_token = bool(self.settings.value("account/token", ""))
        self._offline_available = bool(user and has_token)
        self.offline_btn.setEnabled(self._offline_available)

    def _save(self, result):
        username = self.user_edit.text().strip()
        self.settings.setValue("account/username", username)
        if self.remember.isChecked():
            self.settings.setValue(
                "account/password", account.protect_text(self.pass_edit.text()))
        else:
            self.settings.setValue("account/password", "")
        self.settings.setValue("account/token", result.get("token", ""))
        self.settings.setValue("account/company", result.get("company", ""))
        self.settings.setValue("account/level", result.get("level", ""))
        self.settings.setValue(
            "account/last_login", time.strftime("%Y-%m-%d %H:%M:%S"))
        self.settings.sync()

    # ── 登录 ──
    def _online_login(self):
        if self._worker is not None:
            return
        user = self.user_edit.text().strip()
        password = self.pass_edit.text()
        ok = True
        if not user:
            self._mark(self.user_edit, True)
            self._show_error("请输入账号")
            self.user_edit.setFocus()
            ok = False
        else:
            self._mark(self.user_edit, False)
        if not password:
            self._mark(self.pass_edit, True)
            if ok:
                self._show_error("请输入密码")
            self.pass_edit.setFocus()
            ok = False
        else:
            self._mark(self.pass_edit, False)
        if not ok:
            return
        self.error_label.setStyleSheet("color:#dc2626;font-size:12px;")
        self._set_busy(True)
        self._worker = _LoginWorker(user, password, self)
        self._worker.done.connect(self._on_login_done)
        self._worker.finished.connect(self._on_worker_done)
        self._worker.start()

    def _on_login_done(self, result):
        if result.get("ok"):
            self._save(result)
            self.offline = False
            self.accept()
            return
        self.error_label.setStyleSheet("color:#dc2626;font-size:12px;")
        self._show_error(str(result.get("message") or "登录失败，请重试"))
        has_token = bool(self.settings.value("account/token", ""))
        user = str(self.settings.value("account/username", "") or "")
        self._offline_available = bool(
            has_token and user == self.user_edit.text().strip())
        self.offline_btn.setEnabled(self._offline_available)

    def _on_worker_done(self):
        self._worker = None
        self._set_busy(False)

    def _offline_login(self):
        user = self.user_edit.text().strip()
        saved = str(self.settings.value("account/username", "") or "")
        token = str(self.settings.value("account/token", "") or "")
        if not (user and token and user == saved):
            self.error_label.setStyleSheet("color:#dc2626;font-size:12px;")
            self._show_error("没有可用的离线登录令牌，请先联网登录")
            return
        self.offline = True
        self.accept()
