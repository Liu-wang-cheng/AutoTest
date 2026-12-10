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


def update_message(parent, heading, body="", kind="info", buttons=None,
                   default=0):
    """主题化更新/提示弹窗(AP 上位机风格); 返回被点击按钮的文本."""
    from PySide6.QtWidgets import (QDialog, QHBoxLayout, QLabel, QPushButton,
                                   QTextBrowser, QVBoxLayout, QWidget)

    dialog = QDialog(parent)
    dialog.setWindowTitle("检查更新")
    dialog.setMinimumWidth(480)
    dialog.setMaximumWidth(620)
    dialog.setStyleSheet("""
        QDialog { background: #f4f6f9; }
        QWidget#updateCard { background: #ffffff; border: 1px solid #e4e8ee;
                             border-radius: 10px; }
        QLabel#updateTitle { color: #1e293b; font-size: 16px;
                             font-weight: 700; }
        QLabel#updateAccent { font-size: 20px; }
        QTextBrowser { background: #f8fafc; border: 1px solid #e4e8ee;
                       border-radius: 6px; color: #475569; font-size: 12px;
                       padding: 6px; }
        QPushButton { background: #ffffff; border: 1px solid #d9dee6;
                      border-radius: 6px; padding: 7px 18px; color: #475569; }
        QPushButton:hover { border-color: #2563eb; color: #2563eb; }
        QPushButton#primaryBtn { background: #2563eb; color: #ffffff;
                                 border: none; font-weight: 600; }
        QPushButton#primaryBtn:hover { background: #1d4fd7; }
    """)
    root = QVBoxLayout(dialog)
    root.setContentsMargins(14, 14, 14, 14)
    card = QWidget()
    card.setObjectName("updateCard")
    root.addWidget(card)
    lay = QVBoxLayout(card)
    lay.setContentsMargins(20, 18, 20, 16)
    lay.setSpacing(10)

    head = QHBoxLayout()
    accent = QLabel({"info": "🔔", "warn": "⚠", "error": "⛔"}.get(kind, "🔔"))
    accent.setObjectName("updateAccent")
    head.addWidget(accent)
    title = QLabel(str(heading or "提示"))
    title.setObjectName("updateTitle")
    title.setWordWrap(True)
    head.addWidget(title, 1)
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
