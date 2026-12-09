# -*- coding: utf-8 -*-
"""窗口几何记忆：关窗保存大小/位置/最大化，下次启动还原。

从 main_window.py 拆出来（主窗口行数有 3000 上限的守卫）。
"""
import os

from PySide6.QtCore import QEvent, QObject, QSettings, QTimer
from PySide6.QtWidgets import QApplication

_SETTINGS = ("vacuum_test", "case_studio")
_KEY = "ui/window_geometry"


def _is_pytest():
    """测试环境不读写真实设置(否则大量 GUI 测试会覆盖用户保存的尺寸)。"""
    return bool(os.environ.get("PYTEST_CURRENT_TEST"))


def restore_geometry(window):
    """还原上次窗口几何；没有记录/失败返回 False(调用方走默认尺寸)。"""
    if _is_pytest():
        return False
    try:
        geo = QSettings(*_SETTINGS).value(_KEY)
    except Exception:
        return False
    if not geo:
        return False
    try:
        return bool(window.restoreGeometry(geo))
    except Exception:
        return False


def save_geometry(window):
    """保存当前窗口几何(大小/位置/是否最大化)。"""
    if _is_pytest():
        return
    try:
        QSettings(*_SETTINGS).setValue(_KEY, window.saveGeometry())
    except Exception:
        pass


def reset_geometry():
    """清掉保存的几何(测试/排障用)。"""
    try:
        QSettings(*_SETTINGS).remove(_KEY)
    except Exception:
        pass


def clamp_to_screen(window):
    """把还原出来的窗口收进当前屏幕可用区域(换显示器/小屏时)."""
    screen = window.screen() or QApplication.primaryScreen()
    if screen is None or window.isMaximized() or window.isFullScreen():
        return
    avail = screen.availableGeometry()
    w = min(window.width(), max(640, avail.width() - 20))
    h = min(window.height(), max(480, avail.height() - 20))
    x = min(max(window.x(), avail.x()),
            avail.x() + max(0, avail.width() - w))
    y = min(max(window.y(), avail.y()),
            avail.y() + max(0, avail.height() - h))
    if (w, h, x, y) != (window.width(), window.height(),
                        window.x(), window.y()):
        window.setGeometry(x, y, w, h)


class _GeometrySaver(QObject):
    """调整窗口大小/位置后防抖保存, 强杀进程也不丢(用户 2026-12-08)."""

    def __init__(self, window):
        super().__init__(window)
        self._window = window
        self._timer = QTimer(self)
        self._timer.setSingleShot(True)
        self._timer.setInterval(600)
        self._timer.timeout.connect(lambda: save_geometry(self._window))
        window.installEventFilter(self)

    def eventFilter(self, obj, event):
        if (obj is self._window
                and event.type() in (QEvent.Resize, QEvent.Move)
                and not getattr(self._window, "_closing", False)):
            self._timer.start()
        return False


def install_autosave(window):
    """安装几何自动保存; 返回对象要由窗口持有(这里 parent 到 window)."""
    return _GeometrySaver(window)
