# -*- coding: utf-8 -*-
"""与界面主题一致的更新弹窗（从 main_window 拆出，控制主窗口行数）。"""

def setup_update_check(win):
    """初始化 OTA 定时器(登录成功后主窗口才创建, 所以这里可以直接启用)."""
    from PySide6.QtCore import QTimer
    from core import updater
    # 通过主窗口模块取 load_config: 测试会 monkeypatch gui.main_window.load_config
    from gui import main_window as _mw

    try:
        conf = updater.load_update_config(_mw.load_config())
        hours = float(conf.get("check_interval_hours")
                      or updater.CHECK_INTERVAL_HOURS)
    except Exception:
        hours = float(updater.CHECK_INTERVAL_HOURS)
    win._update_thread = None
    win._update_manual = False
    win._update_prompt_open = False
    win._ready_prompted_version = ""
    win._local_pkg_prompted_version = ""      # 本地更新包提示的去重键(与正常 OTA 分开)
    win._update_enabled = True
    win._update_timer = QTimer(win)
    win._update_timer.setInterval(max(1, int(hours * 3600 * 1000)))
    win._update_timer.timeout.connect(win._check_update_now)
    win._update_timer.start()
    win._first_check_timer = QTimer(win)
    win._first_check_timer.setSingleShot(True)
    win._first_check_timer.setInterval(3000)
    win._first_check_timer.timeout.connect(win._check_update_now)
    win._first_check_timer.start()
    win._setup_backup_cleanup()


def _visible_parent(parent):
    """父窗口已隐藏时返回 None, 让弹窗成为独立顶层窗口.

    ★ 主界面在 OTA 下载期间是隐藏的; 若弹窗仍挂在隐藏的父窗口下, Qt 不会把它
      画出来(UIA 能找到, 用户看不到), 更新就绪/进度提示就"消失"了(2026-12-11 实测)。
    """
    try:
        if parent is not None and parent.isVisible():
            return parent
    except Exception:
        pass
    return None


class UpdateProgressDialog:
    """OTA 下载/解压进度卡片(无系统外框, 只保留卡片).

    非模态: 下载线程继续跑, 进度经 signal 推过来; 完成后由调用方 close。
    """

    def __init__(self, parent, version=""):
        from PySide6.QtCore import Qt
        from PySide6.QtWidgets import (QDialog, QHBoxLayout, QLabel,
                                       QProgressBar, QVBoxLayout, QWidget)
        self.dialog = QDialog(_visible_parent(parent))
        self.dialog.setWindowTitle("更新进度")
        self.dialog.setWindowFlags(Qt.FramelessWindowHint | Qt.Dialog)
        self.dialog.setAttribute(Qt.WA_TranslucentBackground, True)
        self.dialog.setFixedWidth(470)
        self.dialog.setStyleSheet("""
            QDialog { background: transparent; }
            QWidget#progCard { background: #ffffff; border: 1px solid #e4e8ee;
                               border-radius: 10px; }
            QLabel#progTitle { color: #1e293b; font-size: 16px;
                               font-weight: 700; }
            QLabel#progStatus { color: #475569; font-size: 12px; }
            QLabel#progDetail { color: #64748b; font-size: 12px; }
            QProgressBar { border: none; background: #eef2f7; border-radius: 5px;
                           height: 10px; text-align: center; }
            QProgressBar::chunk { background: #2563eb; border-radius: 5px; }
        """)
        root = QVBoxLayout(self.dialog)
        root.setContentsMargins(0, 0, 0, 0)
        card = QWidget()
        card.setObjectName("progCard")
        root.addWidget(card)
        lay = QVBoxLayout(card)
        lay.setContentsMargins(22, 18, 22, 18)
        lay.setSpacing(10)

        head = QHBoxLayout()
        title = QLabel(f"正在更新 v{version}" if version else "正在更新")
        title.setObjectName("progTitle")
        head.addWidget(title, 1)
        lay.addLayout(head)
        self.status = QLabel("准备下载…")
        self.status.setObjectName("progStatus")
        lay.addWidget(self.status)
        self.bar = QProgressBar()
        self.bar.setTextVisible(False)
        self.bar.setFixedHeight(10)
        self.bar.setRange(0, 0)             # 未知总大小时滚动
        lay.addWidget(self.bar)
        self.detail = QLabel("")
        self.detail.setObjectName("progDetail")
        lay.addWidget(self.detail)

        from PySide6.QtCore import QTimer
        QTimer.singleShot(0, self._center)

    def _center(self):
        scr = self.dialog.screen()
        if scr is None:
            return
        geo = self.dialog.frameGeometry()
        geo.moveCenter(scr.availableGeometry().center())
        self.dialog.move(geo.topLeft())

    def show(self):
        self.dialog.show()
        self.dialog.raise_()

    def update(self, got, total, speed):
        """下载/解压进度: total>0 显示百分比, 否则进度条滚动."""
        if total and total > 0:
            pct = max(0, min(100, got * 100 // total))
            self.bar.setRange(0, 100)
            self.bar.setValue(pct)
            self.status.setText("正在下载更新包…")
            self.detail.setText(f"{pct}% · {speed}".strip())
        else:
            self.bar.setRange(0, 0)
            self.status.setText(str(speed or "处理中…"))
            self.detail.setText("")

    def close(self):
        try:
            self.dialog.close()
            self.dialog.deleteLater()
        except Exception:
            pass


def start_progress(win, version="", subtitle=""):
    """开始显示 OTA 进度卡片(同一时间只保留一个)."""
    finish_progress(win)
    dlg = UpdateProgressDialog(win, version)
    win._update_progress = dlg
    if subtitle:
        dlg.status.setText(subtitle)
    dlg.show()
    return dlg


def update_progress(win, got, total, speed):
    dlg = getattr(win, "_update_progress", None)
    if dlg is not None:
        dlg.update(got, total, speed)


def finish_progress(win):
    dlg = getattr(win, "_update_progress", None)
    if dlg is not None:
        win._update_progress = None
        dlg.close()


def postpone_if_busy(win, bat_path="", err=""):
    """正在跑用例时不要弹更新提示/进度结果, 统一按「稍后」处理.

    下载完成的结果先记在 win 上, 这轮测试结束后下次检查再提示。
    返回 True = 已拦下, 调用方不要再弹窗。
    """
    if not getattr(win, "worker", None):
        return False
    from core.logger import get_logger
    if not err and bat_path:
        win._update_bat_path = bat_path
        win._update_ready_version = getattr(win, "_update_target_version", "")
    if err:
        # 失败结果不能静默吞掉: 记下来, 这轮测试结束后用户/日志还能看到
        win._update_deferred_error = str(err)
        from core.logger import get_logger as _gl
        _gl().warning("[更新] 用例执行中, 更新失败(延后提示): %s", err)
    if win.isHidden():
        # 下载期间主界面是隐藏的; 既然这轮测试还在跑, 先把界面还给用户
        leave_ota_only(win)
    get_logger().info("[更新] 用例执行中, 本次更新提示延后(不打断测试)")
    return True


def pause_for_test(win):
    """点「执行测试」时收起 OTA 进度卡片; 下载线程继续, 不打断测试."""
    finish_progress(win)


def enter_ota_only(win):
    """OTA 下载期间只保留进度卡片: 隐藏主界面.

    ★ 必须同时关掉 quitOnLastWindowClosed: 主界面隐藏后, 进度卡片关闭的瞬间
      若被当成"最后一个窗口关闭", Qt 会直接退出, 更新就绪弹窗还没出来。
    """
    from PySide6.QtWidgets import QApplication
    win.hide()
    app = QApplication.instance()
    if app is not None:
        app.setQuitOnLastWindowClosed(False)


def leave_ota_only(win):
    """恢复主界面, 并恢复"最后一个窗口关闭即退出"的默认行为."""
    from PySide6.QtWidgets import QApplication
    win.show()
    win.raise_()
    win.activateWindow()
    app = QApplication.instance()
    if app is not None:
        app.setQuitOnLastWindowClosed(True)


def update_message(parent, heading, body="", kind="info", buttons=None,
                   default=0):
    """主题化更新/提示弹窗(AP 上位机风格); 返回被点击按钮的文本."""
    from PySide6.QtCore import Qt
    from PySide6.QtWidgets import (QDialog, QHBoxLayout, QLabel, QPushButton,
                                   QTextBrowser, QVBoxLayout, QWidget)

    dialog = QDialog(_visible_parent(parent))
    # 本地已下载包的提示与正常在线更新分开标题, 避免用户误以为是同一次检查结果
    dialog.setWindowTitle("本地更新包" if kind == "local" else "检查更新")
    # 无系统外框, 只保留内部卡片(与登录界面一致, 用户 2026-12-10)
    dialog.setWindowFlags(Qt.FramelessWindowHint | Qt.Dialog)
    dialog.setAttribute(Qt.WA_TranslucentBackground, True)
    dialog.setMinimumWidth(480)
    dialog.setMaximumWidth(620)
    dialog.setStyleSheet("""
        QDialog { background: transparent; }
        QWidget#updateCard { background: #ffffff; border: 1px solid #e4e8ee;
                             border-radius: 10px; }
        QPushButton#updateClose { background: #eef2f7; border: none;
                                  color: #475569; font-size: 17px;
                                  font-weight: 600; padding: 0;
                                  border-radius: 12px; }
        QPushButton#updateClose:hover { background: #fee2e2; color: #dc2626; }
        QPushButton#updateClose:pressed { background: #fecaca; color: #b91c1c; }
        QLabel#updateTitle { color: #1e293b; font-size: 16px;
                             font-weight: 700; }
        QLabel#updateAccent { font-size: 20px; }
        QTextBrowser { background: #f8fafc; border: 1px solid #e4e8ee;
                       border-radius: 6px; color: #475569; font-size: 12px;
                       padding: 6px; }
        QPushButton { background: #ffffff; border: 1px solid #d9dee6;
                      border-radius: 6px; padding: 7px 18px; color: #475569; }
        QPushButton:hover { border-color: #2563eb; color: #2563eb; }
        QPushButton:focus { outline: none; }
        QPushButton#primaryBtn { background: #2563eb; color: #ffffff;
                                 border: none; font-weight: 600; }
        QPushButton#primaryBtn:hover { background: #1d4fd7; }
    """)
    root = QVBoxLayout(dialog)
    root.setContentsMargins(0, 0, 0, 0)   # 无外框: 卡片就是整个窗口
    card = QWidget()
    card.setObjectName("updateCard")
    root.addWidget(card)
    lay = QVBoxLayout(card)
    lay.setContentsMargins(20, 18, 20, 16)
    lay.setSpacing(10)

    head = QHBoxLayout()
    accent = QLabel({"info": "🔔", "warn": "⚠", "error": "⛔",
                     "local": "📦"}.get(kind, "🔔"))
    accent.setObjectName("updateAccent")
    head.addWidget(accent)
    title = QLabel(str(heading or "提示"))
    title.setObjectName("updateTitle")
    title.setWordWrap(True)
    head.addWidget(title, 1)
    # 关闭按钮放卡片内部的右上角(无系统外框, 不占额外一条标题栏)
    close_btn = QPushButton("×")
    close_btn.setObjectName("updateClose")
    close_btn.setFixedSize(24, 24)
    close_btn.setToolTip("关闭")
    close_btn.clicked.connect(dialog.reject)
    head.addWidget(close_btn)
    lay.addLayout(head)

    text = QTextBrowser()
    text.setReadOnly(True)
    text.setOpenExternalLinks(False)
    text.setFrameShape(QTextBrowser.NoFrame)
    text.setHtml(_body_html(body))
    text.setMinimumHeight(72)
    text.setMaximumHeight(260)
    lay.addWidget(text)

    row = QHBoxLayout()
    row.addStretch(1)
    texts = list(buttons or ["知道了"])
    made = []
    for i, t in enumerate(texts):
        b = QPushButton(str(t))
        if i == default:
            b.setObjectName("primaryBtn")
            b.setDefault(True)
        b.clicked.connect(lambda _c=False, txt=str(t): _done(txt))
        row.addWidget(b)
        made.append(b)
    lay.addLayout(row)

    picked = {"value": ""}

    def _done(value):
        picked["value"] = value
        dialog.accept()

    dialog.raise_()
    dialog.activateWindow()
    from PySide6.QtCore import QTimer

    def _center():
        scr = dialog.screen()
        if scr is None:
            return
        geo = dialog.frameGeometry()
        geo.moveCenter(scr.availableGeometry().center())
        dialog.move(geo.topLeft())

    QTimer.singleShot(0, _center)
    dialog.exec()
    return picked["value"]


def _body_html(body):
    import html
    lines = [ln.strip() for ln in str(body or "").splitlines()]
    parts = []
    for line in lines:
        if not line:
            parts.append("<br>")
        elif line.startswith("- "):
            parts.append("• " + html.escape(line[2:]) + "<br>")
        elif line.endswith("：") or line.endswith(":"):
            parts.append("<b>" + html.escape(line) + "</b><br>")
        else:
            parts.append(html.escape(line) + "<br>")
    return "".join(parts) or "&nbsp;"
