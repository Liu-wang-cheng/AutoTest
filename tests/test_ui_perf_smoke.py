# -*- coding: utf-8 -*-
"""UI 响应性冒烟: 高频切页/搜索/开关弹窗, 主线程不能被长时间卡住.

★ 守护的是"切 IP 后界面无响应"这类回归: 根因是 UI 线程在等地图锁/网络,
  实测曾卡 50 秒。这里用事件循环心跳量最大卡顿, 阈值放得很宽(4 秒),
  CI 慢机器也不会误报, 但 50 秒级卡死一定会被抓到。
"""
import time

import pytest

pytest.importorskip("PySide6")
from PySide6.QtCore import QTimer  # noqa: E402


@pytest.fixture(scope="module")
def qapp():
    from PySide6.QtWidgets import QApplication
    return QApplication.instance() or QApplication([])


def test_rapid_ui_interactions_no_long_stall(qapp, monkeypatch, tmp_path):
    import gui.main_window as mw
    monkeypatch.setattr(mw, "CASES_DIR", str(tmp_path / "Test_cases"),
                        raising=False)
    monkeypatch.setattr(mw, "load_config", lambda: {"app": {}, "device": {}},
                        raising=False)
    monkeypatch.setattr(mw, "update_config", lambda d: None, raising=False)
    w = mw.MainWindow()
    w.resize(1100, 720)
    w.show()
    qapp.processEvents()

    stalls = []
    last = [time.perf_counter()]
    hb = QTimer()
    hb.setInterval(20)

    def _beat():
        now = time.perf_counter()
        stalls.append((now - last[0]) * 1000.0)
        last[0] = now

    hb.timeout.connect(_beat)
    hb.start()
    try:
        pages = ["test", "device", "endurance", "loop", "reloc",
                 "recharge", "fault", "real_fault", "ai"]
        for i in range(60):
            w._show_page(pages[i % len(pages)])
            qapp.processEvents()
        # 故障页搜索高频输入
        for text in ("a", "ab", "", "事件", "Q0", ""):
            w.device_page.fault_search.setText(text)
            qapp.processEvents()
        # 弹窗快速开关
        from gui.dialogs import StatusWordsDialog
        for _ in range(3):
            d = StatusWordsDialog("故障,错误", "待机")
            d.show()
            qapp.processEvents()
            d.reject()
            qapp.processEvents()
            d.deleteLater()
    finally:
        hb.stop()
        w.close()
        qapp.processEvents()

    worst = max(stalls) if stalls else 0.0
    assert worst < 4000, f"主线程卡顿 {worst:.0f}ms, 可能有 UI 线程阻塞"
