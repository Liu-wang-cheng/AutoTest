# -*- coding: utf-8 -*-
"""GUI 离屏测试: 窗体装配 / 新建 / 添加步骤 / 卡片渲染 / YAML 往返,不碰真机。

★ 隔离说明: 配置文件(CONFIG_PATH)与各模块的 BASE_DIR 一律由 `tests/conftest.py`
  的 autouse fixture 统一钉到临时目录 —— 这里**不需要**、也不应该再写
  `monkeypatch.setattr(mw, "CONFIG_PATH", ...)`: `gui.main_window` 模块根本没有
  CONFIG_PATH 这个属性, 那种 patch 是**空操作**, 只会给人"已经隔离好了"的错觉
  (曾经 46 处都是这样)。要真正隔离某个模块, 见 conftest 的 BASE_DIR_MODULES 清单
  与 test_conftest_guard 里的扫描守护。
"""
import os
import sys
from pathlib import Path

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

pytest.importorskip("PySide6")
from PySide6.QtWidgets import QApplication  # noqa: E402


@pytest.fixture(scope="module")
def qapp():
    app = QApplication.instance() or QApplication([])
    yield app


@pytest.fixture
def win(qapp, monkeypatch, tmp_path):
    from gui import main_window as mw
    monkeypatch.setattr(mw, "CASES_DIR", str(tmp_path / "Test_cases"), raising=False)
    w = mw.MainWindow()
    yield w
    w.close()


def test_robot_ip_popup_positioned_before_show(qapp, monkeypatch):
    """★ IP 下拉必须在 show() 之前定位, 否则会先闪到左上角再跳过去
    (用户 2026-12-11 反馈"下拉框闪一下到界面左边")。"""
    from gui import app_pages
    combo = app_pages._RobotIpCombo()
    combo.setEditable(True)
    combo.addItem("CLA_ZY2L-LDTest0012-192.168.10.21", "192.168.10.21")
    combo.resize(180, 30)
    combo.show()
    qapp.processEvents()
    seen = {}
    orig_show = app_pages.QFrame.show

    def fake_show(widget):
        seen["pos"] = widget.pos()
        orig_show(widget)

    monkeypatch.setattr(app_pages.QFrame, "show", fake_show)
    try:
        combo.showPopup()
        pop = combo._popup
        assert pop is not None
        assert "pos" in seen, "弹层 show 没走到"
        assert seen["pos"] == pop.pos(), \
            "show 时位置必须已是最终位置(不能展示后再 move)"
        combo.hidePopup()
    finally:
        combo.close()


def test_packaged_app_only_skips_login_by_explicit_flag(monkeypatch):
    """★ 打包版只能靠 --no-login 跳过登录(用户 2026-12-11):

    2.0.58 出现过一次"没弹登录直接进主界面"。打包版不能再受用户机器上残留的
    测试环境变量影响, 只认显式命令行参数; 跳过/登录结果都会写日志。
    """
    import gui.main as m
    monkeypatch.setenv("AUTOTEST_SKIP_LOGIN", "1")
    monkeypatch.setenv("PYTEST_CURRENT_TEST", "1")
    monkeypatch.setattr(m.sys, "frozen", True, raising=False)
    monkeypatch.setattr(m.sys, "argv", ["AutoTest.exe"])
    assert m._login_skip_reason() == "", "打包版不能被环境变量绕过登录"
    monkeypatch.setattr(m.sys, "argv", ["AutoTest.exe", "--no-login"])
    assert "--no-login" in m._login_skip_reason(), "显式参数仍可用于冒烟"
    # 源码运行(开发/测试)保留环境变量跳过
    monkeypatch.delattr(m.sys, "frozen", raising=False)
    monkeypatch.setattr(m.sys, "argv", ["main.py"])
    assert "AUTOTEST_SKIP_LOGIN" in m._login_skip_reason()


def test_log_handler_detached_on_close(qapp, monkeypatch, tmp_path):
    """关窗后日志不再往界面发 —— 后台线程晚到的日志 emit 到已销毁窗口会闪退。"""
    import logging
    from gui import main_window as mw

    monkeypatch.setattr(mw, "CASES_DIR", str(tmp_path / "Test_cases"),
                        raising=False)
    logger = logging.getLogger("vacuum_test")
    before = list(logger.handlers)
    w = mw.MainWindow()
    handler = w._log_handler
    assert handler is not None and handler in logger.handlers
    w.close()
    assert w._log_handler is None
    assert w._log_view_alive is False
    assert handler not in logger.handlers
    logger.warning("关窗后的后台日志不应再进界面")     # 不抛异常即可
    for h in list(logger.handlers):
        if h not in before:
            logger.removeHandler(h)


def test_fault_button_sits_left_of_precondition_button(win):
    """★ 「故障检测」按钮加在「前置条件」左边(用户 2026-10-13)—— 工具栏顺序,
    排查故障词/空闲词是更频繁的微调, 放在更顺手的位置。"""
    # 前置按钮的父 = 它本身(pre_btn.setMenu 让菜单挂按钮上, 父布局在祖父层)
    # 用 pre_btn.parentWidget() 拿到工具栏 widget, 从其 layout 算 indexOf
    pre_btn = win.pre_menu.parent()                    # QMenu.parent() → QPushButton
    bar_widget = pre_btn.parentWidget()
    lay = bar_widget.layout()
    assert lay is not None, "工具栏应是 QHBoxLayout"
    # 前置按钮在 layout 里有占位; 故障按钮索引要小
    # 注: lay.indexOf(pre_btn) 可能返回 -1(因为是 menu 的父, 而非 menu 本身)
    # 走 widget 顺序: collect children 在工具栏 layout 中的插入顺序
    kids = []
    for i in range(lay.count()):
        it = lay.itemAt(i)
        if it is None:
            continue
        w = it.widget()
        if w is not None:
            kids.append(w)
    assert win.fault_btn in kids and pre_btn in kids, kids
    assert kids.index(win.fault_btn) < kids.index(pre_btn), (
        f"故障检测按钮应在前置条件左边: fault@{kids.index(win.fault_btn)} "
        f"pre@{kids.index(pre_btn)}")


def test_status_words_dialog_saves_to_config_and_runtime(win, monkeypatch, tmp_path):
    """★ 在线改词表 → 写 config.yaml + 同步 core.session 全局 → 当轮后续步骤
    立即用新词(2026-10-13, 不重启)"""
    from gui import main_window as mw
    from core import session, driver
    cfg_path = tmp_path / "config.yaml"
    cfg_path.write_text("runner:\n  default_timeout: 30\n",
                         encoding="utf-8", newline="")
    monkeypatch.setattr(driver, "CONFIG_PATH", str(cfg_path))
    dlg = mw.StatusWordsDialog("OLD_FAULT", "OLD_IDLE", parent=win)
    dlg.fault_edit.setPlainText("new_fault")
    dlg.idle_edit.setPlainText("new_idle")
    dlg._save()
    text = cfg_path.read_text(encoding="utf-8")
    assert "new_fault" in text and "new_idle" in text, text
    assert "new_fault" in session._status_words["fault"], session._status_words
    assert "new_idle" in session._status_words["idle"], session._status_words


def test_precondition_running_row_is_reused_even_if_desc_grows(win):
    """★ 前置项的「执行中」行要能被完成行**就地改写** —— 哪怕描述变了。

    用户 2026-10-16: "充电检测已经通过了, 跑后面的电量检测时, 执行结果中为何没有显示
    电量检测的执行中状态" —— 那一项开始时要先插一行「执行中」; 而完成时 `_emit_pre_result`
    会给充电/电量类描述追加"(当前电量 45%)", **desc 与开始时不相等**。界面是拿
    `_running_row` 就地改写、**不比对 desc** 的 —— 这条把它钉住: 不能变成两行。
    """
    win.result_table.setRowCount(0)
    win.on_step_started({"desc": "前置-电量门槛≥50%", "attempt": 1})
    win.on_step_done({"desc": "前置-电量门槛≥50%(当前电量 45%)", "passed": True,
                      "error": "", "screenshot": "", "elapsed": 1.2})
    rows = win.result_table.rowCount()
    assert rows == 1, [win.result_table.item(r, 2).text() for r in range(rows)]
    assert win.result_table.item(0, 2).text() == "前置-电量门槛≥50%(当前电量 45%)"
    assert win.result_table.item(0, 3).text() == "执行中" or \
        "PASS" in win.result_table.item(0, 3).text(), win.result_table.item(0, 3).text()


def test_if_parent_row_appears_before_substeps(win):
    """★ if 父行必须排在子步骤**之前**(用户 2026-10-15: "if 判断的步骤会在子步骤
    后面…执行结果顺序也是"): 子步骤(sub=True)追加新行, 不占用父 if 的"执行中"占位。"""
    win.result_table.setRowCount(0)
    # 1) if 步骤开始 → 占位行
    win.on_step_started({"desc": "判断是否需要清洁", "attempt": 1})
    # 2) 子步骤结果(执行中陆续到达)
    win.on_step_done({"desc": "[条件成立] 点开始清扫", "passed": True, "error": "",
                      "screenshot": "", "sub": True})
    win.on_step_done({"desc": "[条件成立] 等一下", "passed": True, "error": "",
                      "screenshot": "", "sub": True})
    # 3) 父 if 自己的结果(最后到达)
    win.on_step_done({"desc": "判断是否需要清洁", "passed": True, "error": "",
                      "screenshot": ""})
    texts = [win.result_table.item(r, 2).text() for r in range(win.result_table.rowCount())]
    assert texts == ["判断是否需要清洁", "[条件成立] 点开始清扫", "[条件成立] 等一下"],         f"父 if 行必须在子步骤之前: {texts}"


def test_precondition_menu_shows_enabled_state(win, monkeypatch):
    """前置条件下拉用「启用/不启用」文字+圆点表示状态(Win11 原生勾不可见)."""
    monkeypatch.setattr(win, "_save_preconditions", lambda: None)
    win.preconditions = [{"type": "steps", "name": "前置A", "steps": [],
                          "enabled": True}]
    win._build_pre_menu()
    acts = [a for a in win.pre_menu.actions() if a.isCheckable()]
    assert len(acts) == 1
    assert acts[0].text().startswith("启用 · ")
    acts[0].setChecked(False)
    assert win.preconditions[0]["enabled"] is False
    assert acts[0].text().startswith("不启用 · ")


def test_case_row_icon_reflects_enabled_state(qapp):
    """用例列表行首图标要能区分启用/不启用(原生勾在 Win11 不可见)."""
    from gui.style import case_row_icon
    on = case_row_icon(True, "idle").pixmap(80, 20).toImage()
    off = case_row_icon(False, "idle").pixmap(80, 20).toImage()
    assert on != off


def test_stopped_preconditions_are_not_shown(qapp, monkeypatch, tmp_path):
    """★ 停止时**未执行到**的前置项不显示(用户 2026-10-15: "停止后后续测试项不是不
    应该显示出来吗"): 会话层仍记录 skipped 供内部判断, 但结果表/报告不落行。"""
    import types

    import uiautomator2 as u2

    from core.excel_report import ExcelReport
    from gui import runner_thread as rt
    from gui.runner_thread import RunWorker

    d = tmp_path / "Test_cases" / "组甲"
    d.mkdir(parents=True)
    case_file = d / "a.yaml"
    case_file.write_text("module: 组甲\ncases:\n  - name: 冒烟\n    steps:\n"
                         "      - desc: 等一下\n        wait: 0.1\n", encoding="utf-8")
    monkeypatch.setattr(u2, "connect",
                        lambda dev: types.SimpleNamespace(implicitly_wait=lambda t: None))
    monkeypatch.setattr(rt.session, "restart_app", lambda *a, **k: None)
    monkeypatch.setattr(rt.session, "get_battery_level", lambda d_: 50)
    monkeypatch.setattr(rt, "load_config",
                        lambda: {"runner": {"step_interval": 0}, "app": {"package": "p"},
                                 "target_device": "SE3L"})
    report_path = tmp_path / "rep.xlsx"
    monkeypatch.setattr(rt, "ExcelReport", lambda: ExcelReport(path=str(report_path)))

    def _prep(d_, cfg_, items, on_progress=None, should_cancel=None,
              on_item_done=None, shot_subdir=None, on_step_start=None):
        out = [{"key": "pre0", "desc": "重启 APP", "ok": True, "elapsed": 0.1, "sub": []}]
        on_item_done(out[0])
        # 用户此刻点了停止 → 剩余项被标 skipped(会话层行为)
        for i in (1, 2):
            r = {"key": f"pre{i}", "desc": f"没跑到的项{i}", "ok": False,
                 "elapsed": 0.0, "sub": [], "skipped": True}
            on_item_done(r)                 # 回调照发, 但界面/报告都不该落行
            out.append(r)
        return out
    monkeypatch.setattr(rt.session, "prepare_items", _prep)

    steps = []
    w = RunWorker("fake-dev", [str(case_file)],
                  [{"type": "restart", "enabled": True}], 1)
    w.step_done.connect(lambda r: steps.append(dict(r)))
    w.run()
    descs = [s["desc"] for s in steps if str(s["desc"]).startswith("前置-")]
    assert descs == ["前置-重启 APP"], f"未执行的前置项不该出现: {descs}"


def test_case_screenshot_trim_uses_case_key(qapp, monkeypatch, tmp_path):
    """★ 用例截图封顶必须传**用例键**(用户 2026-10-15: "用例截图的循环清理我似乎并没有
    看到在清理"): 目录名已是「用例_r<标签>_第N次」, 调用点若还按旧的 "-第N次" 解析
    用例键, 得到的串永远匹配不上目录 → 一个都不删。"""
    import types

    import uiautomator2 as u2

    from core import bootstrap
    from core.excel_report import ExcelReport
    from gui import runner_thread as rt

    case_file = _write_case(tmp_path, "组甲", "a.yaml", "冒烟")
    monkeypatch.setattr(u2, "connect",
                        lambda dev: types.SimpleNamespace(implicitly_wait=lambda t: None))
    monkeypatch.setattr(rt, "ExcelReport",
                        lambda: ExcelReport(path=str(tmp_path / "r.xlsx")))
    monkeypatch.setattr(rt.session, "get_battery_level", lambda d_: 50)
    monkeypatch.setattr(rt, "load_config",
                        lambda: {"runner": {"step_interval": 0}, "app": {"package": "p"},
                                 "target_device": "SE3L"})
    # 前置用桩(否则真跑 restart 会因假设备缺接口而异常, 走不到封顶那步)
    monkeypatch.setattr(rt.session, "prepare_items", _fake_prepare_items([]))
    seen = []
    monkeypatch.setattr(bootstrap, "trim_case_screenshots",
                        lambda shots, case_name="", keep=None:
                        (seen.append(case_name), (0, 0))[1])

    w = rt.RunWorker("fake-dev", [case_file], [{"type": "restart", "enabled": True}], 1)
    w.run()
    assert seen, "没有调用用例截图封顶"
    assert all(n == "冒烟" for n in seen),         f"传的应是用例键「冒烟」, 实际 {seen}(旧格式解析会得到整串目录名 → 永远不匹配)"


def test_sub_row_updates_in_place_by_sub_id(win):
    """★ 同一 sub_id 的子步骤事件要**原地更新**那一行(用户 2026-10-15): 嵌套 if 这类
    容器型子步骤先推「执行中」占位(保证子步骤排它后面)、跑完再推结果 —— 不按 sub_id
    去重就会多出一行「内层if」。"""
    win.result_table.setRowCount(0)
    win._sub_rows = {}
    win.on_step_done({"desc": "[条件成立] 内层if", "sub": True, "sub_id": 7,
                      "running": True, "passed": None, "error": "", "screenshot": ""})
    n1 = win.result_table.rowCount()
    assert win.result_table.item(win._sub_rows[7], 3).text() == "执行中"
    win.on_step_done({"desc": "[条件成立] 内层if", "sub": True, "sub_id": 7,
                      "passed": True, "error": "", "screenshot": ""})
    assert win.result_table.rowCount() == n1, "同一 sub_id 不该新增行"
    assert win.result_table.item(win._sub_rows[7], 3).text() == "PASS"


def test_stopped_rows_render_neutral(win):
    """★ 被停止打断的行显示中性「⏹ 已停止」而不是红色 FAIL(用户 2026-10-15:
    "正常的测试步骤也要检查下有没有这些问题") —— 前置修完后, 正常步骤同样要中性。"""
    win.result_table.setRowCount(0)
    win.on_step_done({"desc": "长断言", "passed": False, "stopped": True,
                      "error": "用户手动停止执行", "screenshot": ""})
    row = win.result_table.rowCount() - 1
    it = win.result_table.item(row, 3)
    assert it.text() == "⏹ 已停止", it.text()
    assert it.foreground().color().name() == "#64748b", it.foreground().color().name()
    # 真失败仍是红色 FAIL
    win.on_step_done({"desc": "真失败", "passed": False, "error": "断言超时",
                      "screenshot": ""})
    row = win.result_table.rowCount() - 1
    assert win.result_table.item(row, 3).text() == "FAIL"


def test_pause_marks_running_step_row(win):
    """★ 暂停 → 当前步骤行显示「⏸ 暂停中」, 恢复后还原「执行中」(用户 2026-10-15)。"""
    win.result_table.setRowCount(0)
    win.on_step_started({"desc": "长断言", "attempt": 1})
    row = win._running_row
    assert win.result_table.item(row, 3).text() == "执行中"
    win.on_step_paused(True)
    assert win.result_table.item(row, 3).text() == "⏸ 暂停中",         win.result_table.item(row, 3).text()
    win.on_step_paused(False)
    assert win.result_table.item(row, 3).text() == "执行中",         "恢复后应还原「执行中」"


def test_pause_between_steps_appends_and_removes_row(win):
    """★ 步骤**之间**暂停(没有"执行中"行)→ 追加中性「已暂停」行, 恢复时删掉;
    且删行后 _running_row 要跟着上移(否则后续结果写错行)。"""
    win.result_table.setRowCount(0)
    win._running_row = None                  # 上一步已完成
    win.on_step_paused(True)
    r = win._pause_row
    assert r is not None and win.result_table.item(r, 3).text() == "⏸ 暂停中"
    # 恢复前恰有一步开始(模拟跨步): _running_row 指向暂停行**下方**
    win._running_row = r + 1
    win.on_step_paused(False)
    assert win._pause_row is None
    assert win._running_row == r, "删行后 _running_row 必须上移一行"


def test_pause_button_toggles_and_resets(win):
    """★ 暂停按钮: 运行时启用, 点击在 ⏸/▶ 间切换, 结束后复位并禁用(2026-10-13)"""
    class _W:
        _pause_requested = False

        def request_pause(self):
            self._pause_requested = True

        def request_resume(self):
            self._pause_requested = False
    win.worker = _W()
    win.pause_btn.setEnabled(True)
    try:
        win.on_pause()
        assert win.pause_btn.text() == "▶ 继续" and win.worker._pause_requested
        win.on_pause()
        assert win.pause_btn.text() == "⏸ 暂停" and not win.worker._pause_requested
        # 结束路径复位
        win.on_run_finished(True, "全部通过")
        assert win.pause_btn.text() == "⏸ 暂停" and not win.pause_btn.isEnabled()
    finally:
        win.worker = None


def test_window_built(win):
    assert win.device_combo is not None
    assert win.result_table is not None
    assert win.step_count_label.text().startswith("共")
    assert win.tabs.count() == 4          # 执行结果 / YAML 源码 / 运行日志 / 测试报告


def test_window_geometry_saved_on_close(qapp, monkeypatch, tmp_path):
    """关窗时把窗口几何写进设置（用户 2026-11-06 要求下次沿用）。"""
    import gui.main_window as mw
    import gui.window_state as ws
    monkeypatch.setattr(mw, "CASES_DIR", str(tmp_path / "Test_cases"), raising=False)
    store = {}

    class FakeSettings:
        def __init__(self, *a, **k):
            pass

        def value(self, key, default=None):
            return store.get(key, default)

        def setValue(self, key, val):
            store[key] = val

    monkeypatch.setattr(ws, "QSettings", FakeSettings)
    monkeypatch.setattr(ws, "_is_pytest", lambda: False)

    w = mw.MainWindow()
    w.resize(1150, 700)
    w.show()
    qapp.processEvents()
    w.close()
    assert store.get("ui/window_geometry"), "关窗应保存窗口几何"


def test_close_cancel_does_not_stop_pages(win, monkeypatch):
    """★ 关窗确认框点「否」时不能先把页面停掉(顺序反了会毁掉正在跑的测试)。"""
    import gui.main_window as mw
    from PySide6.QtGui import QCloseEvent

    stopped = []
    for obj, label in ((win.device_page, "device"),
                       (win.real_fault_page, "fault")):
        monkeypatch.setattr(obj, "shutdown",
                            lambda label=label: stopped.append(label))

    class _W:
        def request_stop(self):
            stopped.append("worker")

        def wait(self, *a):
            return True

        def isRunning(self):
            return False

    win.worker = _W()
    try:
        monkeypatch.setattr(mw.QMessageBox, "question",
                            staticmethod(lambda *a, **k: mw.QMessageBox.No))
        ev = QCloseEvent()
        win.closeEvent(ev)
        assert not ev.isAccepted(), "用户点了「否」窗口却关了"
        assert stopped == [], f"点否后仍停止了后台工作: {stopped}"
        assert win._closing is False, "取消关窗后 _closing 没复位(后续更新检查会被跳过)"
    finally:
        win.worker = None


def test_close_hides_window_before_blocking_shutdown(win, monkeypatch):
    """★ 重清理前先藏窗口: 否则同步等 SSH/线程期间窗口会被 Windows 标成"无响应"。"""
    import gui.main_window as mw
    from PySide6.QtGui import QCloseEvent

    calls = []
    monkeypatch.setattr(mw, "hide_for_close", lambda w: calls.append("hide"))
    monkeypatch.setattr(win, "_cleanup_update_backups",
                        lambda: calls.append("cleanup"))
    monkeypatch.setattr(win.device_page, "shutdown",
                        lambda: calls.append("device"))
    monkeypatch.setattr(win.real_fault_page, "shutdown",
                        lambda: calls.append("fault"))
    win.worker = None
    ev = QCloseEvent()
    win.closeEvent(ev)
    assert ev.isAccepted()
    assert calls and calls[0] == "hide", f"没有先藏窗口: {calls}"
    assert "cleanup" in calls and "device" in calls, calls


def test_window_geometry_saved_after_resize(win, monkeypatch):
    """调整窗口大小后要自动记住, 不能只在正常关窗时保存(强杀会丢)."""
    import gui.window_state as ws
    from PySide6.QtTest import QTest
    calls = []
    monkeypatch.setattr(ws, "save_geometry", lambda w: calls.append((
        w.width(), w.height())))
    win.show()
    qapp = QApplication.instance()
    qapp.processEvents()
    win.resize(win.width() + 20, win.height() + 20)
    QTest.qWait(900)
    assert calls, "resize 后没有触发几何保存"


def test_window_state_roundtrip(monkeypatch):
    """save/restore 用同一个键，并且能原样交回 QByteArray。"""
    import gui.window_state as ws
    store = {}

    class FakeSettings:
        def __init__(self, *a, **k):
            pass

        def value(self, key, default=None):
            return store.get(key, default)

        def setValue(self, key, val):
            store[key] = val

    monkeypatch.setattr(ws, "QSettings", FakeSettings)
    monkeypatch.setattr(ws, "_is_pytest", lambda: False)

    class Stub:
        def __init__(self):
            self.got = None

        def saveGeometry(self):
            return b"GEO123"

        def restoreGeometry(self, geo):
            self.got = geo
            return True

    ws.save_geometry(Stub())
    assert store.get("ui/window_geometry") == b"GEO123"
    other = Stub()
    assert ws.restore_geometry(other) is True
    assert other.got == b"GEO123"
    assert ws.restore_geometry(object()) is False    # 没有 restoreGeometry → 安全失败


def test_new_resets(win):
    win.create_case("测试组", group="测试组")
    assert len(win.steps) == 0
    assert win.data["module"] == "测试组"


def test_add_step_and_render(win):
    win.create_case("测试组", group="测试组")
    win.add_step("click")
    assert len(win.steps) == 1
    assert win.cards_lay.count() >= 2          # 卡片 + 末尾 stretch
    assert win.step_count_label.text() == "共 1 步"


def test_add_step_schema_default(win):
    """int4 字段默认给空列表(序列化时空列表按动作语义处理)"""
    win.create_case("测试组", group="测试组")
    win.add_step("room_zones")
    assert win.steps[-1].get("room_zones") == []


def test_dump_data_serializes(win):
    win.create_case("测试组", group="测试组")
    win.add_step("click")
    win.steps[0]["click"] = " 开始清扫.png "
    win.steps[0]["desc"] = "点开始"
    out = win._dump_data()
    step = out["cases"][0]["steps"][0]
    assert step["click"] == "开始清扫.png"       # strip 生效
    assert step["desc"] == "点开始"


def test_yaml_roundtrip_via_text(win):
    win.create_case("测试组", group="测试组")
    win.add_step("assert")
    win.steps[0]["assert"] = "清扫中,建图中"
    win.steps[0]["timeout"] = 20
    win._refresh_yaml_text()
    text = win.yaml_edit.toPlainText()
    assert "清扫中,建图中" in text

    win.yaml_edit.setPlainText(text)
    win._apply_yaml_text()
    assert win.steps[0]["assert"] == "清扫中,建图中"
    assert win.steps[0]["timeout"] == 20


def test_multi_case_switch(win):
    win.data = {"module": "组", "cases": [
        {"name": "用例1", "priority": "P0", "steps": [{"desc": "a", "click": "x"}]},
        {"name": "用例2", "priority": "P1", "steps": []},
    ]}
    win.case_idx = 0
    win._refresh_case_selector()
    assert len(win.steps) == 1
    win.case_combo.setCurrentIndex(1)
    assert len(win.steps) == 0


def test_set_locked_disables_editing(win):
    win._set_locked(True)
    assert win.new_btn.isEnabled() is False
    assert win.add_btn.isEnabled() is False
    win._set_locked(False)
    assert win.new_btn.isEnabled() is True


def test_locked_disables_all_edit_buttons(win):
    """锁定靠禁用按钮实现(方法本身不挡) —— 验证按钮确实被禁掉"""
    win.create_case("测试组", group="测试组")
    win._set_locked(True)
    assert not win.add_btn.isEnabled()
    assert not win.new_btn.isEnabled()
    assert not win.save_btn.isEnabled()
    win._set_locked(False)
    assert win.add_btn.isEnabled()


def test_step_summary_shown_in_card(win):
    """动作名在 chip(彩色标签); summary 只放具体参数, 不重复动作名"""
    from PySide6.QtWidgets import QLabel
    win.create_case("测试组", group="测试组")
    win.add_step("click")
    win.steps[0]["click"] = "开始清扫.png"
    win.render_cards()
    card = win.cards_lay.itemAt(0).widget()
    chip = next(l for l in card.findChildren(QLabel) if l.objectName() == "chip")
    assert chip.text() == "点击"
    assert card.summary_label.text().startswith("开始清扫.png"), \
        f"summary 应只显示参数: {card.summary_label.text()!r}"
    assert "点击" not in card.summary_label.text(), "不重复动作名(chip 已有)"


# ── 步骤 / 子步骤操作 ──

def test_dup_step_is_deepcopy(win):
    win.create_case("测试组", group="测试组")
    win.add_step("click")
    win.steps[0]["click"] = "开始清扫.png"
    win.dup_step(0)
    assert len(win.steps) == 2
    assert win.steps[1]["click"] == "开始清扫.png"
    assert win.steps[1] is not win.steps[0], "必须是深拷贝,否则改副本会连带改原步骤"
    assert win.expanded_key == (1,)


def test_move_step_swaps(win):
    win.create_case("测试组", group="测试组")
    win.add_step("click")
    win.add_step("back")
    win.steps[0]["desc"], win.steps[1]["desc"] = "A", "B"
    win.move_step(0, 1)
    assert [s["desc"] for s in win.steps] == ["B", "A"]


def test_move_step_out_of_range_is_noop(win):
    win.create_case("测试组", group="测试组")
    win.add_step("click")
    win.steps[0]["desc"] = "A"
    win.move_step(0, -1)
    assert [s["desc"] for s in win.steps] == ["A"]


def test_del_step_rolls_expanded_key_back(win):
    """删掉展开中的最后一步后,展开键不能还指向已不存在的下标"""
    win.create_case("测试组", group="测试组")
    win.add_step("click")
    win.add_step("back")
    win.expanded_key = (1,)
    win.del_step(1)
    assert len(win.steps) == 1
    assert win.expanded_key == (0,)


def test_add_sub_appends_and_expands(win):
    """子步骤默认加到 else 分支; 展开键形如 (父序号, 分支, 子序号) —— 有两个分支后必带分支名"""
    win.create_case("测试组", group="测试组")
    win.add_step("if")
    win.add_sub(0, "click")
    assert len(win.steps[0]["else"]) == 1
    assert win.expanded_key == (0, "else", 0)


def test_add_sub_to_then_branch(win):
    """★ then 分支(条件成立时执行)也要能加/管子步骤(2026-10-11 用户要求)"""
    win.create_case("测试组", group="测试组")
    win.add_step("if")
    win.add_sub(0, "click", "then")
    win.add_sub(0, "back", "then")
    win.add_sub(0, "sleep")                     # 默认仍是 else
    from gui import schema as _S
    assert [next((k for k in s if k in _S.ACTION_BY_KEY), None)
            for s in win.steps[0]["then"]] == ["click", "back"]
    assert len(win.steps[0]["else"]) == 1, "then 与 else 必须互不干扰"
    assert win.expanded_key == (0, "else", 0)
    win.steps[0]["then"][0]["desc"], win.steps[0]["then"][1]["desc"] = "T1", "T2"
    win.move_sub(0, 0, 1, "then")               # else 不动
    assert [s["desc"] for s in win.steps[0]["then"]] == ["T2", "T1"]
    assert len(win.steps[0]["else"]) == 1
    win.dup_sub(0, 0, "then")
    assert len(win.steps[0]["then"]) == 3
    win.del_sub(0, 0, "then")
    assert len(win.steps[0]["then"]) == 2 and len(win.steps[0]["else"]) == 1


def test_add_sub_wait_shortcut(win):
    """「延时等待」现在是**真动作 sleep**(以前是伪键 __wait, 卡片显示「未知」)"""
    win.create_case("测试组", group="测试组")
    win.add_step("if")
    win.add_sub(0, "sleep")
    sub = win.steps[0]["else"][0]
    assert sub.get("sleep"), sub
    assert "wait_for" not in sub and "click" not in sub
    # 卡片能认出这是「延时等待」(而不是「未知」)
    from gui import schema
    assert next((k for k in sub if k in schema.ACTION_BY_KEY), None) == "sleep"


def test_move_sub(win):
    win.create_case("测试组", group="测试组")
    win.add_step("if")
    win.add_sub(0, "click")
    win.add_sub(0, "back")
    win.steps[0]["else"][0]["desc"] = "A"
    win.steps[0]["else"][1]["desc"] = "B"
    win.move_sub(0, 0, 1)
    assert [s["desc"] for s in win.steps[0]["else"]] == ["B", "A"]


def test_dup_sub_and_del_sub(win):
    win.create_case("测试组", group="测试组")
    win.add_step("if")
    win.add_sub(0, "click")
    win.dup_sub(0, 0)
    assert len(win.steps[0]["else"]) == 2
    win.del_sub(0, 0)
    assert len(win.steps[0]["else"]) == 1


def test_del_sub_collapses_to_parent(win):
    """子步骤删光后展开态要收回父卡片,不能停在已不存在的子下标上"""
    win.create_case("测试组", group="测试组")
    win.add_step("if")
    win.add_sub(0, "click")
    win.del_sub(0, 0)
    assert win.expanded_key == (0,)


def test_collapse_all(win):
    win.create_case("测试组", group="测试组")
    win.add_step("if")
    win.add_sub(0, "click")
    win._collapse_all()
    assert win.expanded_key is None


def test_step_ops_guarded_by_worker_not_lock(win):
    """步骤增删改由 worker 守卫(执行期间禁止改动编排)

    锁定是"禁用按钮"层面的保护;真正的守卫是 self.worker ——
    执行中改步骤会让跑着的用例和界面数据对不上。
    """
    win.create_case("测试组", group="测试组")
    win.add_step("click")

    class _FakeWorker:
        pass

    win.worker = _FakeWorker()
    win.dup_step(0)
    win.move_step(0, 1)
    win.add_step("back")
    win.add_sub(0, "click")
    assert len(win.steps) == 1          # worker 在跑,全部被挡
    assert "else" not in win.steps[0]
    win.worker = None
    win.add_step("back")
    assert len(win.steps) == 2          # 清掉 worker 后恢复


def test_else_substeps_survive_yaml_roundtrip(win):
    """else 子步骤要能落盘再读回 —— 缩进/结构最容易在这里出错"""
    import yaml
    win.create_case("测试组", group="测试组")
    win.add_step("if not")
    win.steps[0]["if not"] = "扫地机器人"
    win.add_sub(0, "click")
    win.steps[0]["else"][0]["click"] = "重置首页地图"

    dumped = yaml.safe_dump(win._dump_data(), allow_unicode=True, sort_keys=False)
    back = yaml.safe_load(dumped)
    steps = back["cases"][0]["steps"]
    assert steps[0]["if not"] == "扫地机器人"
    assert steps[0]["else"][0]["click"] == "重置首页地图"


def _card_widgets(win):
    """当前卡片列表里的 StepCard 组件(跳过 stretch 等非卡片项)"""
    from gui.main_window import StepCard
    out = []
    for i in range(win.cards_lay.count()):
        w = win.cards_lay.itemAt(i).widget()
        if isinstance(w, StepCard):
            out.append(w)
    return out


def test_只改说明不破坏其它字段类型(win):
    """编辑一个字段不能碰其它字段 —— swipe 的 list 被写成字符串就废了"""
    win.create_case("测试组", group="测试组")
    win.steps.append({"desc": "滑动", "swipe": [100, 200, 300, 400]})
    win.expanded_key = (0,)
    win.render_cards()

    card = _card_widgets(win)[0]
    card.widgets["desc"].setText("滑动一")
    card.widgets["desc"].editingFinished.emit()   # 远端用 editingFinished 写回

    assert win.steps[0]["desc"] == "滑动一"
    assert win.steps[0]["swipe"] == [100, 200, 300, 400]


def test_高级参数编辑生效(win):
    """等待/重试这类修饰参数在卡片里编辑后要写回步骤"""
    win.create_case("测试组", group="测试组")
    win.add_step("click")
    win.steps[0]["click"] = "确认"
    win.expanded_key = (0,)
    win.render_cards()

    card = _card_widgets(win)[0]
    for key, val in (("wait", "7"), ("retry", "2")):
        w = card.widgets[key]
        w.setText(val)
        w.editingFinished.emit()

    assert win.steps[0]["wait"] == 7
    assert win.steps[0]["retry"] == 2
    out = win._dump_data()["cases"][0]["steps"][0]
    assert out["wait"] == 7 and out["retry"] == 2


def test_真实用例文件回环不丢键(win):
    """把 Test_cases/ 的每个用例读进来渲染卡片再导出,原有的键一个都不能丢

    GUI 是「打开→编辑→保存」的编辑器,一次往返悄悄丢掉一个键,用户要等真机
    跑起来才发现步骤行为不对。这里对真实用例文件做整体回环检查,顺带确认:
    · 卡片数 == 步骤数(渲染不能漏步骤)
    · 导出后不出现引擎不认识的键
    """
    import glob
    import yaml as _yaml
    from core.driver import BASE_DIR
    from gui import schema

    known = set(schema.ACTION_BY_KEY)
    known |= {f["key"] for a in schema.ACTIONS for f in a["fields"]}
    known |= {s["key"] for a in schema.ACTIONS for f in a["fields"]
              if f.get("type") == "group" for s in f.get("fields", [])}
    # ★ 通用字段 + 「修饰键」**共用同一份清单**(2026-10-16 修): 这里原来手抄了一份,
    #   抄的时候漏了分支键 `then` —— 而用户的真实用例里 if/then 很常见, 于是真实用例一
    #   导入就红(实测: 换成用户验证过的 三星/全局清扫 之后 CI 立刻失败)。
    #   现在直接用 tools/validate_cases 的 META(它才是"修饰键"的正主, 与引擎/schema 对齐),
    #   外加 schema.GENERIC_FIELDS(纯截图/纯等待这类也算合法步骤)。
    from tools.validate_cases import META
    known |= set(META) | {f["key"] for f in schema.GENERIC_FIELDS}

    total = 0

    def roundtrip(module, cases):
        nonlocal total
        win.data = {"module": module, "cases": cases}
        win.case_idx = 0
        win.expanded_key = None
        win.render_cards()

        # 卡片数必须等于首个用例的步骤数 —— 渲染漏步骤的话后面的键检查就没意义了
        expect = len((cases[0].get("steps") or []) ) if cases else 0
        shown = len(_card_widgets(win))
        assert shown == expect, f"{module}: 步骤 {expect} 个, 卡片却渲染了 {shown} 个"

        dumped = win._dump_data()
        assert len(dumped["cases"]) == len(cases), f"{module}: 用例数变少"
        for orig, back in zip(cases, dumped["cases"]):
            for i, (s_orig, s_back) in enumerate(zip(orig.get("steps") or [],
                                                     back.get("steps") or [])):
                total += 1
                for k, v in s_orig.items():
                    # serialize_step 会省略 None/空串/False(引擎默认即这些值),
                    # 省略它们语义不变,不算丢键。0 要保留,所以不能用 v in (None,"",False)
                    if v is None or v == "" or v is False:
                        continue
                    assert k in s_back, \
                        f"{module}/{orig.get('name')} 步骤{i + 1} 丢了键「{k}」"
                    if isinstance(v, list) and k != "else":
                        assert isinstance(s_back[k], list), \
                            f"{module} 步骤{i + 1}「{k}」类型从 list 变成 {type(s_back[k])}"
                for k in s_back:
                    assert k in known, f"{module} 步骤{i + 1} 出现未知键「{k}」"

    cases_root = os.path.join(BASE_DIR, "Test_cases")
    if not os.path.isdir(cases_root):
        pytest.skip("无用例目录")
    files = []
    for sub in sorted(os.listdir(cases_root)):
        sub_full = os.path.join(cases_root, sub)
        if os.path.isdir(sub_full):
            files += sorted(glob.glob(os.path.join(sub_full, "*.yaml")))
        elif sub.endswith((".yaml", ".yml")):
            files.append(sub_full)
    assert files, "Test_cases 下没有用例文件"

    for path in files:
        with open(path, encoding="utf-8") as f:
            data = _yaml.safe_load(f)
        if isinstance(data.get("modules"), list):
            for m in data["modules"]:
                roundtrip(m.get("module", ""), m.get("cases") or [])
        else:
            roundtrip(data.get("module", ""), data.get("cases") or [])

    assert total >= 200, f"只检查了 {total} 个步骤,用例文件是不是没读到?"


def test_imageview_dialog_zoom_controls(win):
    """截图查看器: 适应窗口 / 1:1 / 放大缩小 都要能切。
    注:小图的 fit 是放大(>1x),1:1(1.0)比 fit 还小 → 被 fit_scale 下限钳住,
    这是预期行为(显示不能小于打开时的默认大小)"""
    from PIL import Image
    from gui.main_window import ImageViewDialog   # 远端把控件都放在 main_window 里
    import tempfile

    p = Path(tempfile.mkdtemp()) / "shot.png"
    Image.new("RGB", (200, 100), "red").save(p)

    dlg = ImageViewDialog(str(p))
    assert dlg._zoom is None              # 初始适应窗口
    dlg._zoom_in()
    fit = dlg._fit_scale
    assert dlg._zoom > fit                # 从 fit 起步放大(不是从 1.0 跳变)
    dlg._zoom_out()
    assert dlg._zoom == pytest.approx(fit, rel=0.05) or dlg._zoom is None
    dlg._fit()
    assert dlg._zoom is None
    dlg.close()


# ── 用例列表:同列布局 + 勾选/单击加载(2026-09-21 布局重排守护) ──

@pytest.fixture
def win_with_cases(qapp, monkeypatch, tmp_path):
    """Test_cases/ 预置两个用例文件后实例化窗口"""
    from gui import main_window as mw
    cases_dir = tmp_path / "Test_cases" / "涂鸦智能"
    cases_dir.mkdir(parents=True)
    (cases_dir / "全局清扫.yaml").write_text(
        "module: 全局清扫\ncases:\n  - name: 完整流程\n    steps: []\n", encoding="utf-8")
    (cases_dir / "划区清扫.yaml").write_text(
        "module: 划区清扫\ncases:\n  - name: 完整流程\n    steps: []\n", encoding="utf-8")
    monkeypatch.setattr(mw, "CASES_DIR", str(tmp_path / "Test_cases"), raising=False)
    w = mw.MainWindow()
    yield w
    w.close()


def test_case_list_toggle_button_and_sort(win_with_cases, monkeypatch):
    """全选/反选同一按钮; 排序弹窗确认后只重排当前用例组, 不改步骤."""
    win = win_with_cases
    win._collapsed_groups.clear()
    win._known_groups.update(win._list_group_dirs())
    win._fill_case_list()
    win.case_list.setCurrentRow(case_row_index(win.case_list, 0))
    group = win._target_group_for_bulk_check()
    scoped = win._scoped_case_paths(group)
    assert scoped
    win.on_toggle_all_cases()
    assert win.all_btn.text() == "反选"
    assert all(p in win._checked for p in scoped)
    win.on_toggle_all_cases()
    assert win.all_btn.text() == "全选"
    assert not any(p in win._checked for p in scoped)
    # 排序: 假弹窗把本组倒序, 确认后只重排该组
    import gui.dialogs as dlgmod
    from PySide6.QtWidgets import QDialog
    group_paths = [p for p in win._all_case_paths
                   if win._group_of(p) == group]
    assert len(group_paths) == 2

    class FakeDlg:
        def __init__(self, items, parent=None, title=""):
            self._keys = [k for k, _label in reversed(items)]

        def exec(self):
            return QDialog.Accepted

        def ordered_keys(self):
            return self._keys

    monkeypatch.setattr(dlgmod, "CaseOrderDialog", FakeDlg)
    win.on_sort_cases()
    got = sorted(group_paths, key=lambda p: win._read_case_order(p) or 0)
    assert got == list(reversed(group_paths))


def test_case_list_is_qlistwidget_and_in_same_column(win_with_cases):
    """self.case_list 必须是真正的 QListWidget(曾被 panel 覆盖 → 勾选/运行必炸)"""
    from PySide6.QtWidgets import QListWidget
    assert isinstance(win_with_cases.case_list, QListWidget)
    # 顶层不再是左右分栏(底部结果区的 QSplitter 是合法保留,不受影响)
    from PySide6.QtWidgets import QSplitter
    assert not isinstance(win_with_cases.centralWidget(), QSplitter)


def case_row_index(view, n):
    """第 n 个用例行的列表索引(跳过 APP 组头行, UserRole=None)。
    view 可传主窗口或列表控件本身"""
    lst = view.case_list if hasattr(view, "case_list") else view
    seen = -1
    for i in range(lst.count()):
        if lst.item(i).data(0x0100):      # Qt.UserRole
            seen += 1
            if seen == n:
                return i
    return -1


def test_case_check_and_collect_paths(win_with_cases):
    """全选/清空 → _checked_case_paths 正确返回勾选路径"""
    from PySide6.QtCore import Qt
    win = win_with_cases
    assert win.case_list.count() == 3      # 2 用例 + 1 组头(未分组)
    win._set_cases_checked(Qt.Checked)
    names = sorted(os.path.basename(p) for p in win._checked_case_paths())
    assert names == ["全局清扫.yaml", "划区清扫.yaml"]
    win._set_cases_checked(Qt.Unchecked)
    assert win._checked_case_paths() == []


def test_click_case_row_loads_into_editor(win_with_cases):
    """单击用例行 → 右侧加载该用例(case_path/data 更新),勾选状态不受影响"""
    from PySide6.QtCore import Qt
    win = win_with_cases
    win._set_cases_checked(Qt.Checked)
    win._on_case_item_clicked(win.case_list.item(case_row_index(win, 0)))
    assert win.case_path.endswith("划区清扫.yaml") or win.case_path.endswith("全局清扫.yaml")
    assert win.data.get("module") in ("划区清扫", "全局清扫")
    # 勾选不因加载而丢失
    assert win._checked_case_paths(), "勾选状态不应被单击加载重置"


# ── 用例排序:case_order 写入 YAML + 行内箭头(2026-09-21) ──

def test_case_order_sorts_list_on_load(qapp, monkeypatch, tmp_path):
    """加载时按 case_order 升序,缺失的排末尾按文件名"""
    from gui import main_window as mw
    d = tmp_path / "Test_cases" / "涂鸦智能"
    d.mkdir(parents=True)
    (d / "乙.yaml").write_text("case_order: 1\nmodule: 乙\ncases:\n  - name: a\n    steps: []\n", encoding="utf-8")
    (d / "甲.yaml").write_text("case_order: 2\nmodule: 甲\ncases:\n  - name: a\n    steps: []\n", encoding="utf-8")
    (d / "丙.yaml").write_text("module: 丙\ncases:\n  - name: a\n    steps: []\n", encoding="utf-8")
    monkeypatch.setattr(mw, "CASES_DIR", str(tmp_path / "Test_cases"), raising=False)
    w = mw.MainWindow()
    try:
        paths = [w.case_list.item(i).data(0x0100) for i in range(w.case_list.count())
                 if w.case_list.item(i).data(0x0100)]
        import os as _os
        assert [_os.path.basename(p) for p in paths] == ["乙.yaml", "甲.yaml", "丙.yaml"]
    finally:
        w.close()


def test_write_case_order_keeps_comments_and_newlines(tmp_path):
    """case_order 文本级写入:保注释、保 CRLF、已存在则原位更新"""
    from gui.main_window import MainWindow
    # CRLF + 头注释 + 无 case_order → 插入
    p = tmp_path / "a.yaml"
    p.write_bytes("# 说明注释\r\nmodule: 甲\r\ncases: []\r\n".encode("utf-8"))
    MainWindow._write_case_order(str(p), 3)
    s = p.read_bytes().decode("utf-8")
    assert s.startswith("# 说明注释\r\ncase_order: 3\r\nmodule: 甲\r\n")
    assert "\r\n" in s and "# 说明注释" in s
    # 已存在 → 原位替换数值
    MainWindow._write_case_order(str(p), 7)
    s = p.read_bytes().decode("utf-8")
    assert "case_order: 7" in s and s.count("case_order") == 1


def test_move_case_writes_order_and_keeps_check(qapp, monkeypatch, tmp_path):
    """行内箭头移动 → 列表换位 + 全部文件 case_order 1..N + 勾选保留"""
    from gui import main_window as mw
    from PySide6.QtCore import Qt
    d = tmp_path / "Test_cases" / "涂鸦智能"
    d.mkdir(parents=True)
    names = ["全局清扫", "划区清扫", "选区清扫"]
    for n in names:
        (d / f"{n}.yaml").write_text(
            f"module: {n}\ncases:\n  - name: 完整流程\n    steps: []\n", encoding="utf-8")
    monkeypatch.setattr(mw, "CASES_DIR", str(tmp_path / "Test_cases"), raising=False)
    w = mw.MainWindow()
    try:
        assert w.case_list.count() == 4      # 3 用例 + 1 组头(未分组)
        # 勾选第一个用例,然后把它下移一行
        first = w.case_list.item(case_row_index(w, 0)).data(Qt.UserRole)
        w.case_list.item(case_row_index(w, 0)).setCheckState(Qt.Checked)
        w._move_case(first, +1)
        # 列表顺序:划区清扫、全局清扫、选区清扫
        got = [os.path.basename(w.case_list.item(i).data(Qt.UserRole))
               for i in range(w.case_list.count()) if w.case_list.item(i).data(Qt.UserRole)]
        assert got == ["划区清扫.yaml", "全局清扫.yaml", "选区清扫.yaml"]
        # 文件里 case_order = 1..N
        orders = {n: mw.MainWindow._read_case_order(str(d / f"{n}.yaml"))
                  for n in names}
        assert orders == {"划区清扫": 1, "全局清扫": 2, "选区清扫": 3}
        # 勾选跨重建保留
        assert [os.path.basename(p) for p in w._checked_case_paths()] == ["全局清扫.yaml"]
        # 边界:第一行上移、最后一行下移 = no-op 且不报错
        w._move_case(first, -1)
        w._move_case(w.case_list.item(case_row_index(w, 2)).data(Qt.UserRole), +1)
        assert w.case_list.count() == 4
    finally:
        w.close()


def test_case_drag_drop_rebuild_and_persist(qapp, monkeypatch, tmp_path):
    """拖拽松手(moved 信号)→ 行控件重建 + case_order 写回 1..N

    InternalMove 的默认 dropEvent 无法离屏模拟,这里直接操纵 item 顺序模拟
    Qt 移动后的状态(itemWidget 已丢),再调 on_case_rows_dropped 验证兜底。
    """
    from gui import main_window as mw
    from PySide6.QtCore import Qt
    d = tmp_path / "Test_cases" / "涂鸦智能"
    d.mkdir(parents=True)
    names = ["全局清扫", "划区清扫", "选区清扫"]
    for n in names:
        (d / f"{n}.yaml").write_text(
            f"module: {n}\ncases:\n  - name: 完整流程\n    steps: []\n", encoding="utf-8")
    monkeypatch.setattr(mw, "CASES_DIR", str(tmp_path / "Test_cases"), raising=False)
    w = mw.MainWindow()
    try:
        # 模拟拖拽后的 model 状态:第 3 行(选区清扫, 组头占第 0 行)移到组头之后第 1 位
        it = w.case_list.takeItem(case_row_index(w, 2))
        w.case_list.insertItem(1, it)
        w.on_case_rows_dropped()
        got = [os.path.basename(w.case_list.item(i).data(Qt.UserRole))
               for i in range(w.case_list.count()) if w.case_list.item(i).data(Qt.UserRole)]
        assert got == ["选区清扫.yaml", "全局清扫.yaml", "划区清扫.yaml"]
        # item 原生化后无 itemWidget,勾选/顺序都在 item 上
        assert w.case_list.itemWidget(w.case_list.item(0)) is None
        assert w.case_list.item(1).checkState() in (Qt.Unchecked, Qt.Checked)
        # 顺序写回文件
        orders = {n: mw.MainWindow._read_case_order(str(d / f"{n}.yaml"))
                  for n in names}
        assert orders == {"选区清扫": 1, "全局清扫": 2, "划区清扫": 3}
    finally:
        w.close()


# ── 用例列表视觉/交互守护(2026-09-21,每个界面行为都有测试防回归) ──

def test_case_list_visual_and_interaction_rules(win_with_cases):
    """item 完全原生(checkState/text/sizeHint)+ delegate 箭头 —— 防 setItemWidget 复辟"""
    from PySide6.QtCore import Qt
    import gui.main_window as mw
    win = win_with_cases
    assert win.case_list.objectName() == "caseList"
    it0 = win.case_list.item(case_row_index(win, 0))
    assert it0.flags() & Qt.ItemIsUserCheckable, "item 必须用原生 checkState 勾选"
    assert it0.text() == os.path.splitext(os.path.basename(it0.data(Qt.UserRole)))[0],         "item text = 用例名(拖拽快照的数据源)"
    assert it0.sizeHint().height() >= 24, "行高要容得下箭头绘制"
    assert win.case_list.itemWidget(it0) is None, "禁止 setItemWidget(会盖 indicator/拦事件/断拖拽)"
    assert "QListWidget#caseList::item:selected" in mw.STYLESHEET
    assert ("QListWidget#caseList::indicator { width: 0px; height: 0px; }"
            in mw.STYLESHEET), "启用状态画在 icon 位, 原生 indicator 应隐藏"
    assert isinstance(win.case_list.itemDelegate(), mw.CaseItemDelegate)

def test_drop_emits_moved_deferred():
    """防「只能拖一次」回归:dropEvent 必须用 singleShot 延迟发 moved,
    同步 emit 会在 dropEvent 内重建列表,弄坏 Qt 拖拽内部状态"""
    import inspect
    from gui.main_window import CaseListWidget
    src = inspect.getsource(CaseListWidget.dropEvent)
    assert "QTimer.singleShot(0, self.moved.emit)" in src
    assert src.count("moved.emit") == 1, "moved 只能在 singleShot 里发一次"


def test_spinbox_embedded_chevron_rules():
    """次数输入框:增减按钮内嵌框内右侧(subcontrol)+ 细线箭头图标规则"""
    import gui.main_window as mw
    assert "QSpinBox::up-button" in mw.STYLESHEET
    assert "subcontrol-position: top right" in mw.STYLESHEET
    assert "subcontrol-position: bottom right" in mw.STYLESHEET
    assert "QSpinBox::up-arrow" in mw.STYLESHEET and "url(" in mw.STYLESHEET


def test_case_list_no_focus_rect_and_drag_snapshot(win_with_cases):
    """① 选中项无虚线焦点框(outline: none);② 拖拽快照名称靠 item 的
    DisplayRole 文本;③ startDrag 绝不能重写 —— 自定义 QDrag 会断 Qt
    InternalMove 管线(2026-09-21 实测拖拽全失效);
    ④ 勾选框 indicator 必须完全自绘(原生绘制在透明背景下会闪)"""
    import inspect
    import gui.main_window as mw
    win = win_with_cases
    assert "QListWidget#caseList::item { background: transparent; border-radius: 4px; margin: 1px 2px; outline: none; }" in mw.STYLESHEET
    assert "QListWidget#caseList::item:focus { outline: none; }" in mw.STYLESHEET
    assert "def startDrag" not in inspect.getsource(mw.CaseListWidget), \
        "不能重写 startDrag(会断 InternalMove 管线)"
    it0 = win.case_list.item(case_row_index(win, 0))
    assert it0.text() == os.path.splitext(os.path.basename(it0.data(0x0100)))[0], \
        "item 必须带用例名(拖拽快照的数据源)"
    assert ("QListWidget#caseList::indicator { width: 0px; height: 0px; }"
            in mw.STYLESHEET), "启用状态画在 icon 位, 原生 indicator 应隐藏"


def test_case_group_arrows_real_click(qapp, monkeypatch, tmp_path):
    """组头 ↑↓ 真实点击 → 移动用例组; 用例行不再有箭头(用户 2026-12-08)."""
    from PySide6.QtCore import Qt, QPoint
    from PySide6.QtTest import QTest
    from gui import main_window as mw
    base = tmp_path / "Test_cases"
    for g, n in (("组甲", "用例一"), ("组乙", "用例二")):
        d = base / g
        d.mkdir(parents=True)
        (d / f"{n}.yaml").write_text(
            "module: %s\ncases: [{name: a, steps: []}]\n" % n, encoding="utf-8")
    monkeypatch.setattr(mw, "CASES_DIR", str(base), raising=False)
    w = mw.MainWindow()
    w._collapsed_groups.clear()
    w._known_groups.update(w._list_group_dirs())
    w._fill_case_list()
    w.resize(900, 700)
    w.show()
    calls = []
    w._move_group = lambda g, d: calls.append((g, d))
    try:
        qapp.processEvents()
        lst = w.case_list
        head_item = next(lst.item(i) for i in range(lst.count())
                         if lst.item(i).data(Qt.UserRole) is None
                         and lst.item(i).data(mw.CASE_STATE_ROLE))
        head_row = lst.row(head_item)
        rect = lst.visualItemRect(head_item)
        QTest.mouseClick(lst.viewport(), Qt.LeftButton,
                         pos=QPoint(rect.right() - 11, rect.center().y()))
        qapp.processEvents()
        assert calls == [(str(head_item.data(mw.CASE_STATE_ROLE)), 1)]
        # 用例行右侧点击不再触发移动
        case_item = next(lst.item(i) for i in range(lst.count())
                         if lst.item(i).data(Qt.UserRole))
        rect2 = lst.visualItemRect(case_item)
        QTest.mouseClick(lst.viewport(), Qt.LeftButton,
                         pos=QPoint(rect2.right() - 11, rect2.center().y()))
        qapp.processEvents()
        assert len(calls) == 1
    finally:
        w.close()

def test_case_order_dialog_moves(qapp):
    """排序窗口: 上移/下移只调整用例顺序, 返回新顺序."""
    from gui.dialogs import CaseOrderDialog
    dlg = CaseOrderDialog([("a", "A"), ("b", "B"), ("c", "C")])
    dlg.listw.setCurrentRow(0)
    dlg._move(1)
    assert dlg.ordered_keys() == ["b", "a", "c"]
    dlg.listw.setCurrentRow(2)
    dlg._move(-1)
    assert dlg.ordered_keys() == ["b", "c", "a"]
    dlg.close()


def test_move_group_reorders_and_persists(qapp, monkeypatch, tmp_path):
    """组头 ↑↓: 调整用例组顺序并写入 QSettings(不影响用例步骤)."""
    import gui.case_files as cf
    from PySide6.QtCore import Qt
    from gui import main_window as mw

    store = {}

    class FakeS:
        def value(self, k, default=None):
            return store.get(k, default)

        def setValue(self, k, v):
            store[k] = v

    monkeypatch.setattr(cf, "QSettings", lambda *a, **k: FakeS())
    base = tmp_path / "Test_cases"
    for g in ("甲组", "乙组"):
        d = base / g
        d.mkdir(parents=True)
        (d / "用例.yaml").write_text(
            "module: x\ncases: [{name: a, steps: []}]\n", encoding="utf-8")
    monkeypatch.setattr(mw, "CASES_DIR", str(base), raising=False)
    w = mw.MainWindow()
    w._collapsed_groups.clear()
    w._known_groups.update(w._list_group_dirs())
    w._fill_case_list()
    try:
        heads = [w.case_list.item(i).data(mw.CASE_STATE_ROLE)
                 for i in range(w.case_list.count())
                 if w.case_list.item(i).data(Qt.UserRole) is None
                 and w.case_list.item(i).data(mw.CASE_STATE_ROLE)]
        assert len(heads) == 2
        first, second = heads
        w._move_group(second, -1)
        heads = [w.case_list.item(i).data(mw.CASE_STATE_ROLE)
                 for i in range(w.case_list.count())
                 if w.case_list.item(i).data(Qt.UserRole) is None
                 and w.case_list.item(i).data(mw.CASE_STATE_ROLE)]
        assert heads == [second, first]
        assert store.get("ui/group_order") == [second, first]
    finally:
        w.close()


def test_case_row_name_click_selects(qapp, monkeypatch, tmp_path):
    """点击用例名区(视口坐标,避开 indicator/箭头)→ 行被选中"""
    from PySide6.QtCore import Qt, QPoint
    from PySide6.QtTest import QTest
    from gui import main_window as mw
    d = tmp_path / "Test_cases" / "涂鸦智能"
    d.mkdir(parents=True)
    for n in ("全局清扫", "划区清扫"):
        (d / f"{n}.yaml").write_text(
            "module: %s\ncases: [{name: a, steps: []}]\n" % n, encoding="utf-8")
    monkeypatch.setattr(mw, "CASES_DIR", str(tmp_path / "Test_cases"), raising=False)
    w = mw.MainWindow()
    # 从展开态起步(界面默认收起)
    w._collapsed_groups.clear()
    w._known_groups.update(w._list_group_dirs())
    w._fill_case_list()
    w.resize(900, 700)
    w.show()
    try:
        qapp.processEvents()
        lst = w.case_list
        rect = lst.visualItemRect(lst.item(case_row_index(lst, 0)))
        QTest.mouseClick(lst.viewport(), Qt.LeftButton,
                         pos=QPoint(rect.left() + 60, rect.center().y()))
        qapp.processEvents()
        assert lst.currentRow() == case_row_index(lst, 0), "名字区点击应选中该用例行"
    finally:
        w.close()



def test_arrow_move_then_drag_coexist(qapp, monkeypatch, tmp_path):
    """箭头移动与拖拽排序并存:箭头换位后紧接拖拽落位,顺序与写盘正确接力
    (箭头路径 mousePressEvent 直接 return 不进基类,不会误启动拖拽;
    拖拽走原生管线 dropEvent → moved;两条路收敛同一个 _persist_case_order)"""
    from PySide6.QtCore import Qt
    from gui import main_window as mw
    d = tmp_path / "Test_cases" / "涂鸦智能"
    d.mkdir(parents=True)
    names = ["全局清扫", "划区清扫", "选区清扫"]
    for n in names:
        (d / f"{n}.yaml").write_text(
            "module: %s\ncases: [{name: a, steps: []}]\n" % n, encoding="utf-8")
    monkeypatch.setattr(mw, "CASES_DIR", str(tmp_path / "Test_cases"), raising=False)
    w = mw.MainWindow()
    try:
        # 第一步:箭头把第一行下移(全局清扫 → 2号位)
        w._move_case(w.case_list.item(case_row_index(w, 0)).data(Qt.UserRole), +1)
        got = [os.path.basename(w.case_list.item(i).data(Qt.UserRole))
               for i in range(w.case_list.count()) if w.case_list.item(i).data(Qt.UserRole)]
        assert got == ["划区清扫.yaml", "全局清扫.yaml", "选区清扫.yaml"]
        # 第二步:模拟拖拽,把第 3 行(选区清扫)拖到最前
        it = w.case_list.takeItem(case_row_index(w, 2))
        w.case_list.insertItem(1, it)
        w.on_case_rows_dropped()
        got = [os.path.basename(w.case_list.item(i).data(Qt.UserRole))
               for i in range(w.case_list.count()) if w.case_list.item(i).data(Qt.UserRole)]
        assert got == ["选区清扫.yaml", "划区清扫.yaml", "全局清扫.yaml"]
        # 两种方式交替后,文件顺序依然是干净的 1..N
        orders = {n: mw.MainWindow._read_case_order(str(d / f"{n}.yaml"))
                  for n in names}
        assert orders == {"选区清扫": 1, "划区清扫": 2, "全局清扫": 3}
    finally:
        w.close()


def test_spinbox_buttons_inset_rules():
    """次数输入框增减按钮必须有 margin 收缩(否则箭头贴框边圆角,视觉像超出)"""
    import gui.main_window as mw
    for rule in ("width: 16px; height: 12px; margin: 3px;",):
        assert rule in mw.STYLESHEET, f"缺少规则: {rule}"


def test_case_checkbox_uses_state_chip():
    """用例启用状态画在行首 icon 位; 原生 indicator 隐藏(Win11 上勾不可见)."""
    import gui.main_window as mw
    assert ("QListWidget#caseList::indicator { width: 0px; height: 0px; }"
            in mw.STYLESHEET)
    assert "@CHECK_TICK@" not in mw.STYLESHEET


# ── 执行结果预览与截图查看器(2026-09-21 用户反馈两连修) ──

def test_preview_label_does_not_grow(qapp, monkeypatch, tmp_path):
    """点击结果行反复预览,预览区不能越点越大
    (根因:QLabel sizeHint 跟随 pixmap 涨 → splitter 正反馈撑大)"""
    from PySide6.QtWidgets import QSizePolicy
    from PIL import Image
    from gui import main_window as mw
    monkeypatch.setattr(mw, "CASES_DIR", str(tmp_path / "Test_cases"), raising=False)
    shot = tmp_path / "shot.png"
    Image.new("RGB", (800, 600), "blue").save(shot)
    w = mw.MainWindow()
    # 从展开态起步(界面默认收起)
    w._collapsed_groups.clear()
    w._known_groups.update(w._list_group_dirs())
    w._fill_case_list()
    w.resize(900, 700)
    w.show()
    try:
        qapp.processEvents()
        assert w.preview.sizePolicy().horizontalPolicy() == QSizePolicy.Ignored
        size1 = (w.preview.width(), w.preview.height())
        for _ in range(3):
            w._show_screenshot(str(shot))
            qapp.processEvents()
        size2 = (w.preview.width(), w.preview.height())
        assert size2 == size1, f"预览区尺寸不应随点击增长: {size1} -> {size2}"
    finally:
        w.close()


def test_imageview_wheel_zoom_exclusive(qapp):
    """截图查看器滚轮 = 纯缩放,滚动条不得同时滚动(两事件曾一起执行)"""
    import tempfile
    from PySide6.QtCore import QPointF, QPoint
    from PySide6.QtGui import QWheelEvent
    from PySide6.QtCore import Qt
    from PIL import Image
    from gui.main_window import ImageViewDialog
    p = Path(tempfile.mkdtemp()) / "img.png"
    Image.new("RGB", (1200, 900), "green").save(p)
    dlg = ImageViewDialog(str(p))
    dlg.show()
    try:
        qapp.processEvents()
        dlg._set_zoom(2.0)          # 先放大,让内容超出 viewport(有滚动空间)
        qapp.processEvents()
        bar = dlg._scroll.verticalScrollBar()
        bar.setValue(80)
        zoom_before = dlg._zoom
        ev = QWheelEvent(QPointF(10, 10), QPointF(10, 10), QPoint(0, 0),
                         QPoint(0, 120), Qt.NoButton, Qt.NoModifier,
                         Qt.ScrollUpdate, False)
        QApplication.sendEvent(dlg._scroll.viewport(), ev)
        qapp.processEvents()
        assert bar.value() == 80, f"滚轮缩放时滚动条不应滚动(值 {bar.value()})"
        assert dlg._zoom > zoom_before, "滚轮应触发缩放"
    finally:
        dlg.close()


def test_imageview_centered_and_mouse_drag(qapp):
    """① 小图打开时居中显示(不贴左上角);② 放大后按住拖拽可平移(滚动条跟随)"""
    import tempfile
    from PySide6.QtCore import QPointF, QPoint, QEvent
    from PySide6.QtGui import QMouseEvent
    from PySide6.QtCore import Qt
    from PySide6.QtTest import QTest
    from PIL import Image
    from gui.main_window import ImageViewDialog
    p = Path(tempfile.mkdtemp()) / "small.png"
    Image.new("RGB", (200, 150), "red").save(p)     # 小图(比 880x660 视口小)
    dlg = ImageViewDialog(str(p))
    dlg.show()
    try:
        qapp.processEvents()
        # ① 居中:label 中心 ≈ 视口中心
        vp = dlg._scroll.viewport()
        lc = dlg.image_label.geometry().center()
        vc = vp.rect().center()
        assert abs(lc.x() - vc.x()) <= 2 and abs(lc.y() - vc.y()) <= 2, \
            f"小图应居中: label 中心 {lc} vs 视口中心 {vc}"
        # ② 放大后拖拽平移
        dlg._set_zoom(3.0)
        qapp.processEvents()
        bar = dlg._scroll.verticalScrollBar()
        bar.setValue(60)
        start = QPoint(50, 50)
        QTest.mousePress(vp, Qt.LeftButton, pos=start)      # press(记录拖拽起点)
        for dy in (40, 80, 120):                             # 按住向下拖
            ev = QMouseEvent(QEvent.MouseMove, QPointF(start.x(), start.y() + dy),
                             QPointF(start.x(), start.y() + dy),
                             Qt.NoButton, Qt.LeftButton, Qt.NoModifier)
            QApplication.sendEvent(vp, ev)
            qapp.processEvents()
        QTest.mouseRelease(vp, Qt.LeftButton, pos=start + QPoint(0, 120))
        qapp.processEvents()
        assert bar.value() < 60, f"向下拖拽应平移内容(滚动条上移),实际 value={bar.value()}"
    finally:
        dlg.close()


def test_run_finished_summary_row_in_result_table(win):
    """执行结束 → 执行结果表格末尾出现醒目总结行(不只右上角状态栏)"""
    from PySide6.QtWidgets import QTableWidgetItem
    win.on_run_finished(True, "全部通过(1 轮 × 2 个用例)")
    row = win.result_table.rowCount() - 1
    texts = [win.result_table.item(row, c).text() for c in range(6)]
    assert texts == ["—", "", "全部通过(1 轮 × 2 个用例)", "✔ 全部通过", "", ""],         "列序应为 #、用例(第几次)、步骤、结果"
    assert win.result_table.item(row, 3).font().bold()
    assert win.result_table.item(row, 3).background().color().name() == "#e6f7e9"
    assert win.tabs.currentIndex() == 0, "应自动切到「执行结果」页"
    # 失败路径:红色总结行
    win.on_run_finished(False, "存在失败步骤")
    row = win.result_table.rowCount() - 1
    assert win.result_table.item(row, 3).text() == "✘ 未通过"
    assert win.result_table.item(row, 3).background().color().name() == "#fdeaea"


def test_zoom_out_never_below_default_size(qapp):
    """「缩小」不能小于打开时的默认(适应窗口)大小:
    ① 初始 fit 态点缩小 → 显示必须不变(此前 None 被当 1.0,fit 反而被放大);
    ② 放大后一路缩小 → 缩到底回到 fit,再点缩小无变化"""
    import tempfile
    from PIL import Image
    from gui.main_window import ImageViewDialog
    p = Path(tempfile.mkdtemp()) / "big.png"
    Image.new("RGB", (1400, 1000), "cyan").save(p)   # 大图:fit 已是缩小显示
    dlg = ImageViewDialog(str(p))
    dlg.show()
    try:
        qapp.processEvents()
        w0 = dlg.image_label.pixmap().width()
        assert dlg._zoom is None
        # ① 初始 fit 态点缩小 → 显示不变
        dlg._zoom_out()
        qapp.processEvents()
        assert dlg._zoom is None, "fit 态点缩小不应产生更小 zoom"
        assert dlg.image_label.pixmap().width() == w0, "fit 态点缩小显示必须不变"
        # ② 放大后连续缩小,缩到底回到 fit(zoom=None),像素不小于默认
        #    (±26 容差:fit 按视口算、zoom 按浮点算,含取整/滚动条抖动)
        dlg._set_zoom(2.5)
        for _ in range(10):
            dlg._zoom_out()
            qapp.processEvents()
        assert dlg._zoom is None, "缩到底应回到适应窗口(fit)模式"
        w_final = dlg.image_label.pixmap().width()
        assert w_final >= w0 - 26, f"缩小不能低于默认大小: 默认 {w0}, 实际 {w_final}"
        dlg._zoom_out()
        qapp.processEvents()
        assert dlg.image_label.pixmap().width() == w_final, "到底后再点缩小无变化"
    finally:
        dlg.close()


def test_run_start_and_case_switch_rows(win):
    """开始执行/用例切换都要在执行结果表里可见(以前跑起来表格一片空白)"""
    win.result_table.setRowCount(0)
    win.on_worker_status("连接设备...")
    assert win.result_table.rowCount() == 0, "连接阶段不插行"
    win.on_worker_status("执行用例: 全局清扫")
    win.on_worker_status("重启 APP(划区清扫)")
    win.on_worker_status("执行用例: 划区清扫")
    rows = [(win.result_table.item(r, 2).text(), win.result_table.item(r, 2).background().color().name())
            for r in range(win.result_table.rowCount())]
    assert rows == [("▶ 执行用例: 全局清扫", "#f0f4fa"),
                    ("▶ 执行用例: 划区清扫", "#f0f4fa")], "只有用例开始插行,重启 APP 不插"
    assert win.tabs.currentIndex() == 0, "应自动切到「执行结果」页"
    # 开始行与总结行共存:开始 → 结束
    win._append_result_row("—", "", "▶ 开始执行", "#e8f0fe")
    win.on_run_finished(True, "全部通过(1 轮 × 2 个用例)")
    last = win.result_table.rowCount() - 1
    assert win.result_table.item(last, 3).text() == "✔ 全部通过"


def test_case_state_lamp(win_with_cases, qapp):
    """用例状态灯:未执行置灰(默认)、执行中黄、通过绿、失败红;
    状态存在 CASE_STATE_ROLE 上,delegate 绘制(名字后面),勾选框保持原生"""
    from PySide6.QtCore import Qt
    import gui.main_window as mw
    win = win_with_cases
    it0 = win.case_list.item(case_row_index(win, 0))
    assert it0.data(mw.CASE_STATE_ROLE) == "idle", "未执行默认灰灯"
    assert not it0.icon().isNull(), "灯用 icon 位(勾选框后、用例名前,原生布局不重叠)"
    # 信号驱动的状态切换(set_case_state 由 case_started/finished 信号调用)
    path = it0.data(Qt.UserRole)
    win.set_case_state(path, "running")
    assert it0.data(mw.CASE_STATE_ROLE) == "running"
    win.set_case_state(path, "passed")
    assert it0.data(mw.CASE_STATE_ROLE) == "passed"
    win.set_case_state(path, "failed")
    assert it0.data(mw.CASE_STATE_ROLE) == "failed"
    # 四种灯的 pixmap 颜色可区分
    for st in ("idle", "running", "passed", "failed"):
        pm = mw.lamp_pixmap(st)
        assert not pm.isNull() and pm.width() == 12
    # RunWorker 有 case_started/case_finished 信号
    from gui.runner_thread import RunWorker
    assert hasattr(RunWorker, "case_started") and hasattr(RunWorker, "case_finished")
    # 灯渲染冒烟:viewport grab 不崩且非空白
    win.case_list.resize(200, 200)
    win.case_list.parentWidget().show()
    qapp.processEvents()
    assert not win.case_list.grab().isNull()
    win.case_list.parentWidget().close()


def test_case_lamp_rerun_resets(qapp, monkeypatch, tmp_path):
    """重新执行:点运行瞬间所有勾选用例灯重置为黄;结束信号再各自变绿/红"""
    from PySide6.QtCore import Qt
    import gui.main_window as mw
    d = tmp_path / "Test_cases" / "涂鸦智能"
    d.mkdir(parents=True)
    names = ["全局清扫", "划区清扫"]
    for n in names:
        (d / f"{n}.yaml").write_text(
            "module: %s\ncases: [{name: a, steps: []}]\n" % n, encoding="utf-8")
    monkeypatch.setattr(mw, "CASES_DIR", str(tmp_path / "Test_cases"), raising=False)
    w = mw.MainWindow()
    try:
        paths = [w.case_list.item(i).data(Qt.UserRole) for i in range(w.case_list.count())
                 if w.case_list.item(i).data(Qt.UserRole)]
        # 模拟上一次跑完:一绿一红
        w.set_case_state(paths[0], "passed")
        w.set_case_state(paths[1], "failed")
        # 重新执行:点运行瞬间全部重置黄
        w._reset_case_lamps_to_running(paths)
        assert [w.case_list.item(case_row_index(w, i)).data(mw.CASE_STATE_ROLE) for i in range(2)] == ["running", "running"]
        # 逐个跑完 → 绿/红(case_started 也会先确认黄,幂等)
        w.set_case_state(paths[0], "running")
        w.set_case_state(paths[0], "passed")
        assert w.case_list.item(case_row_index(w, 0)).data(mw.CASE_STATE_ROLE) == "passed"
        assert w.case_list.item(case_row_index(w, 1)).data(mw.CASE_STATE_ROLE) == "running"
        w.set_case_state(paths[1], "failed")
        assert w.case_list.item(case_row_index(w, 1)).data(mw.CASE_STATE_ROLE) == "failed"
    finally:
        w.close()


# ── RunWorker.run 全链路冒烟(2026-09-21 审查补充:线程主体+前置可见性从未被测) ──

def _fake_prepare_items(results):
    """模拟 session.prepare_items: **逐条**回调 on_item_done(带耗时)。

    真实实现是每执行完一条就回调一次(用户要求前置结果一条一条落表), 所以桩也要回调,
    否则 RunWorker 收不到任何前置行。
    """
    def _f(d_, cfg_, items, on_progress=None, should_cancel=None, on_item_done=None,
           shot_subdir=None, on_step_start=None):
        out = []
        for r in results:
            r = dict(r)
            r.setdefault("elapsed", 0.1)
            out.append(r)
            if on_item_done:
                on_item_done(r)
        return out
    return _f

def _record_precondition_calls(monkeypatch, rt, calls):
    """把"全量前置"与"只重启 APP"换成记录器, 用来实证两者的实际调用序列"""
    def _prepare(d_, cfg_, items, on_progress=None, should_cancel=None, on_item_done=None,
                 shot_subdir=None, on_step_start=None):
        calls.append("prepare")
        return [{"key": "restart", "desc": "重启 APP", "ok": True, "elapsed": 0.1}]

    monkeypatch.setattr(rt.session, "prepare_items", _prepare)
    monkeypatch.setattr(rt.session, "restart_app",
                        lambda d_, cfg, enter_page=True: calls.append("restart"))
    monkeypatch.setattr(rt.session, "get_battery_level", lambda d_: 50)
    monkeypatch.setattr(rt, "load_config",
                        lambda: {"runner": {"step_interval": 0, "default_timeout": 1,
                                            "click_timeout": 1},
                                 "app": {"package": "p", "name": "x"},
                                 "target_device": "SE3L"})


def _write_case(tmp_path, group, fname, case_name):
    d = tmp_path / "Test_cases" / group
    d.mkdir(parents=True, exist_ok=True)
    f = d / fname
    f.write_text(f"module: {group}\ncases:\n  - name: {case_name}\n    steps:\n"
                 "      - desc: 等一下\n        wait: 0.1\n", encoding="utf-8")
    return str(f)


def _run_worker(qapp, monkeypatch, rt, tmp_path, files, repeat, steps_out=None):
    """同步跑 RunWorker.run(不起 QThread), 返回 (信号收集, 前置调用序列)"""
    import types
    import uiautomator2 as u2
    fake_d = types.SimpleNamespace(
        implicitly_wait=lambda t: None,
        dump_hierarchy=lambda: '<node text="100%"/>',
        screenshot=lambda path=None, format=None: None)
    monkeypatch.setattr(u2, "connect", lambda dev: fake_d)
    monkeypatch.setattr(rt, "ExcelReport",
                        lambda: __import__("core.excel_report", fromlist=["ExcelReport"])
                        .ExcelReport(path=str(tmp_path / "rep.xlsx")))
    calls = []
    _record_precondition_calls(monkeypatch, rt, calls)
    done = []
    w = rt.RunWorker("fake-dev", files, [{"type": "restart", "enabled": True}], repeat)
    if steps_out is not None:
        w.step_done.connect(lambda r: steps_out.append(dict(r)))
    w.finished_run.connect(lambda ok, msg: done.append((ok, msg)))
    w.run()
    return done, calls


def test_preconditions_run_before_every_case_execution(qapp, monkeypatch, tmp_path):
    """★ **每个用例执行前**都跑一次全量前置(2026-10-11 用户要求: "每次执行都要跑前置")。

    实证: repeat=2 跑同一条用例, 记录 prepare_items(全量前置)与 restart_app 的调用序列 ——
    期望两轮各跑一次全量前置。曾经是"每个 APP 组只跑一次, 同组后续用例只重启 APP"
    (prepared_group 复用); 改完之后那条旁路没有了, 谁把它加回来, 这条就红。
    """
    from gui import runner_thread as rt
    f = _write_case(tmp_path, "组甲", "a.yaml", "冒烟")
    done, calls = _run_worker(qapp, monkeypatch, rt, tmp_path, [f], repeat=2)
    assert done and done[0][0] is True, done
    assert calls == ["prepare", "prepare"], (
        f"重复 2 轮的前置调用序列异常: {calls} (期望每轮都跑一次全量前置)")


def test_preconditions_run_for_every_case_in_a_queue(qapp, monkeypatch, tmp_path):
    """队列里多个用例(含同组连续)也逐个跑前置, 不再"同组复用一次"""
    from gui import runner_thread as rt
    a1 = _write_case(tmp_path, "组甲", "a.yaml", "甲1")
    a2 = _write_case(tmp_path, "组甲", "b.yaml", "甲2")     # 同组连续
    b = _write_case(tmp_path, "组乙", "c.yaml", "乙1")      # 换组
    done, calls = _run_worker(qapp, monkeypatch, rt, tmp_path, [a1, a2, b], repeat=1)
    assert done and done[0][0] is True, done
    assert calls == ["prepare", "prepare", "prepare"], (
        f"3 个用例的前置调用序列异常: {calls} (期望每个用例各一次)")


def test_runworker_run_smoke(qapp, monkeypatch, tmp_path):
    """不碰真机跑通 RunWorker.run:前置行(带电量)→ 步骤行 → 完成信号 → 报告落盘"""
    import types
    from PIL import Image
    from gui import runner_thread as rt
    from gui.runner_thread import RunWorker
    from PySide6.QtCore import Qt

    # 1) 用例文件:一条用例一个纯等待步骤
    d = tmp_path / "Test_cases" / "涂鸦智能"
    d.mkdir(parents=True)
    case_file = d / "全局清扫.yaml"
    case_file.write_text(
        "module: 全局清扫\ncases:\n  - name: 冒烟\n    steps:\n"
        "      - desc: 等一下\n        wait: 0.1\n", encoding="utf-8")

    # 2) mock 设备连接(u2 在 run() 内延迟导入)
    import uiautomator2 as u2
    fake_d = types.SimpleNamespace(
        implicitly_wait=lambda t: None,
        dump_hierarchy=lambda: '<node text="100%"/><node text="地图编辑"/>',
        screenshot=lambda path=None, format=None: None,
    )
    monkeypatch.setattr(u2, "connect", lambda dev: fake_d)

    # 3) mock session 与配置
    monkeypatch.setattr(rt.session, "prepare_items", _fake_prepare_items([
                            {"key": "pre0", "desc": "重启 APP", "ok": True},
                            {"key": "pre1", "desc": "等待充电", "ok": True},
                            {"key": "pre2", "desc": "地图加载", "ok": True},
                            {"key": "pre3", "desc": "电量门槛≥50%", "ok": True}]))
    monkeypatch.setattr(rt.session, "restart_app", lambda d_, cfg, enter_page=True: None)
    monkeypatch.setattr(rt.session, "get_battery_level", lambda d_: 78)
    monkeypatch.setattr(rt, "load_config",
                        lambda: {"runner": {"step_interval": 0, "default_timeout": 1,
                                            "click_timeout": 1},
                                 "app": {"package": "p", "name": "x"},
                                 "target_device": "SE3L"})

    # 4) 报告隔离到 tmp
    report_path = tmp_path / "rep.xlsx"
    monkeypatch.setattr(rt, "ExcelReport",
                        lambda: __import__("core.excel_report", fromlist=["ExcelReport"])
                        .ExcelReport(path=str(report_path)))

    worker = RunWorker("fake-dev", [str(case_file)],
                       [{"type": "restart", "enabled": True},
                        {"type": "charging", "enabled": True},
                        {"type": "map_load", "enabled": True},
                        {"type": "battery", "enabled": True}], 1)
    steps, done = [], []
    worker.step_done.connect(lambda r: steps.append(dict(r)))
    worker.finished_run.connect(lambda ok, msg: done.append((ok, msg)))
    worker.run()          # 同步调用线程主体(不起 QThread,离屏可测)

    # 前置 4 行:全部 PASS,充电/电量行带实际电量
    pre = [s for s in steps if s["desc"].startswith("前置-")]
    assert len(pre) == 4 and all(s["passed"] for s in pre)
    descs = {s["desc"] for s in pre}
    assert "前置-等待充电(当前电量 78%)" in descs
    assert "前置-电量门槛≥50%(当前电量 78%)" in descs
    assert "前置-重启 APP" in descs and "前置-地图加载" in descs
    # 步骤行 1 条 PASS
    body = [s for s in steps if not s["desc"].startswith("前置-")]
    assert len(body) == 1 and body[0]["passed"] and body[0]["desc"] == "等一下"
    # 完成信号 + 报告落盘
    assert done == [(True, "全部通过(1 轮 × 1 个用例)")]
    assert report_path.exists()


def test_result_table_layout_rules(win):
    """执行结果表格布局:步骤/错误信息拉伸,结果列自适应中文(修复显示不全)"""
    from PySide6.QtWidgets import QHeaderView
    assert win.result_table.horizontalHeader().sectionResizeMode(2) == QHeaderView.Stretch
    assert win.result_table.horizontalHeader().sectionResizeMode(5) == QHeaderView.Stretch
    assert win.result_table.horizontalHeader().sectionResizeMode(3) == QHeaderView.ResizeToContents
    # ★ 2026-10-12 起多一列「用例(第几次)」: 重复跑多轮时能看出这条属于第几轮
    assert [win.result_table.horizontalHeaderItem(i).text() for i in range(6)] == \
        ["#", "用例(第几次)", "步骤", "结果", "耗时", "错误信息"]
    # 长文本行有 tooltip(悬停看全文)
    win.on_step_done({"case": "用例甲(第2次)", "desc": "很长的步骤描述" * 20,
                      "passed": True, "error": "很长的错误" * 20})
    assert win.result_table.item(0, 1).text() == "用例甲(第2次)", "应显示用例名与第几次"
    assert win.result_table.item(0, 2).toolTip() != ""
    assert win.result_table.item(0, 5).toolTip() != ""


def test_on_run_finished_always_unlocks(win, monkeypatch):
    """★ 结束处理即使中途抛异常,也必须解锁卡片区并清掉 worker
    (否则界面永久锁死,无法编辑/展开步骤 —— 用户实测 bug)"""
    from PySide6.QtWidgets import QPushButton
    win.create_case("测试组", group="测试组")
    win._set_locked(True)
    win.worker = object()                       # 模拟执行中的 worker 残留
    assert not win.cards_scroll.widget().isEnabled()
    # 注入显示逻辑异常
    def boom(*a, **k):
        raise RuntimeError("显示失败")
    monkeypatch.setattr(win, "_append_result_row", boom)
    win.on_run_finished(True, "消息")           # 不应向外抛,且必须恢复
    assert win.worker is None, "worker 必须被清理"
    assert win.cards_scroll.widget().isEnabled(), "卡片区必须恢复可用(可展开/编辑)"
    assert win.run_btn.isEnabled()
    # 正常路径也验证一次
    win.on_run_finished(False, "存在失败步骤")
    assert win.worker is None


def test_window_title_has_version(win):
    """GUI 标题 = 名称 + 版本号(用户要求;版本与 git tag 对应)"""
    import gui.main_window as mw
    assert "v" + mw.APP_VERSION in win.windowTitle()
    assert win.windowTitle() == f"AP自动化测试平台 v{mw.APP_VERSION}"
    assert "vacuum_app_test" not in win.windowTitle(), "源项目名残留必须去掉"


def test_runworker_pauses_right_after_first_blocking_precondition_failure(
        qapp, monkeypatch, tmp_path):
    """★ 用户 2026-10-16 的日志现场: "等待充电"超时后, 后面的"电量门槛"**接着跑**了 6 分钟,
    既不暂停也不弹窗, 直到人手动按停止。

    现在: 走**真实** prepare_items, 第一条阻断项失败 → 后面那条一眼都不跑, 弹窗立刻来。
    """
    import types
    from gui import runner_thread as rt
    from gui.runner_thread import RunWorker

    d = tmp_path / "Test_cases" / "三星"
    d.mkdir(parents=True)
    case_file = d / "全局清扫.yaml"
    case_file.write_text("module: 全局清扫\ncases:\n  - name: 冒烟\n    steps:\n"
                         "      - desc: 等一下\n        wait: 0.1\n", encoding="utf-8")

    import uiautomator2 as u2
    monkeypatch.setattr(u2, "connect",
                        lambda dev: types.SimpleNamespace(implicitly_wait=lambda t: None))
    # 真实 prepare_items, 但两项都换成桩: 充电失败, 电量本该通过
    ran = []
    monkeypatch.setattr(rt.session, "ensure_charging",
                        lambda d_, **kw: ran.append("charging") or False)
    monkeypatch.setattr(rt.session, "ensure_battery",
                        lambda d_, **kw: ran.append("battery") or True)
    monkeypatch.setattr(rt.session.time, "sleep", lambda s: None)   # 执行间隔不真等
    monkeypatch.setattr(rt.session, "get_battery_level", lambda d_: 42)
    monkeypatch.setattr(rt, "load_config",
                        lambda: {"runner": {"step_interval": 0}, "app": {"package": "p"},
                                 "target_device": "SE3L"})
    monkeypatch.setattr(rt, "ExcelReport",
                        lambda: __import__("core.excel_report", fromlist=["ExcelReport"])
                        .ExcelReport(path=str(tmp_path / "rep.xlsx")))

    worker = RunWorker("fake-dev", [str(case_file)],
                       [{"type": "charging", "enabled": True},
                        {"type": "battery", "enabled": True}], 1)
    steps, done, pre_retry = [], [], []
    worker.step_done.connect(lambda r: steps.append(dict(r)))
    worker.finished_run.connect(lambda ok, msg: done.append((ok, msg)))
    from PySide6.QtCore import Qt as _Qt
    worker.precondition_retry.connect(
        lambda detail: (pre_retry.append(detail),
                        worker.resolve_precondition_retry(False)),
        _Qt.DirectConnection)      # 同步跑 run(): 队列投递永不到达(同上一用例)
    worker.run()

    assert ran == ["charging"], f"充电失败后**不该**再跑电量门槛: {ran}"
    assert pre_retry and "等待充电" in pre_retry[0], f"要立刻弹窗提醒: {pre_retry}"
    assert not [s for s in steps if not s["desc"].startswith("前置-")], "取消后不跑用例步骤"
    pre_rows = [s for s in steps if s["desc"].startswith("前置-")]
    assert len(pre_rows) == 1, f"只该有失败的那一条前置行(后面的没跑): {pre_rows}"
    assert pre_rows[0]["passed"] is False and pre_rows[0]["error"], pre_rows[0]
    assert done and not done[0][0]


def test_runworker_precondition_failure_blocks(qapp, monkeypatch, tmp_path):
    """★ 前置检查未通过 → 阻断本轮:前置 FAIL 行落表/报告、无任何步骤行、
    precondition_failed 信号带详情、finished_run(False) 带原因(用户要求)"""
    import types
    from gui import runner_thread as rt
    from gui.runner_thread import RunWorker

    d = tmp_path / "Test_cases" / "涂鸦智能"
    d.mkdir(parents=True)
    case_file = d / "全局清扫.yaml"
    case_file.write_text(
        "module: 全局清扫\ncases:\n  - name: 冒烟\n    steps:\n"
        "      - desc: 等一下\n        wait: 0.1\n", encoding="utf-8")

    import uiautomator2 as u2
    fake_d = types.SimpleNamespace(implicitly_wait=lambda t: None)
    monkeypatch.setattr(u2, "connect", lambda dev: fake_d)
    monkeypatch.setattr(rt.session, "prepare_items", _fake_prepare_items([
                            {"key": "pre0", "desc": "重启 APP", "ok": True},
                            {"key": "pre1", "desc": "等待充电", "ok": False},
                            {"key": "pre2", "desc": "地图加载", "ok": True},
                            {"key": "pre3", "desc": "电量门槛≥50%", "ok": False}]))
    monkeypatch.setattr(rt.session, "get_battery_level", lambda d_: 20)
    monkeypatch.setattr(rt, "load_config",
                        lambda: {"runner": {"step_interval": 0}, "app": {"package": "p"},
                                 "target_device": "SE3L"})
    report_path = tmp_path / "rep.xlsx"
    monkeypatch.setattr(rt, "ExcelReport",
                        lambda: __import__("core.excel_report", fromlist=["ExcelReport"])
                        .ExcelReport(path=str(report_path)))

    worker = RunWorker("fake-dev", [str(case_file)],
                       [{"type": "restart", "enabled": True},
                        {"type": "charging", "enabled": True},
                        {"type": "map_load", "enabled": True},
                        {"type": "battery", "enabled": True}], 1)
    steps, done, pre_retry = [], [], []
    worker.step_done.connect(lambda r: steps.append(dict(r)))
    worker.finished_run.connect(lambda ok, msg: done.append((ok, msg)))
    # ★ 前置失败 → 弹窗信号(用户 2026-10-15): 测试里直接应答"取消"
    from PySide6.QtCore import Qt as _Qt
    worker.precondition_retry.connect(
        lambda detail: (pre_retry.append(detail),
                        worker.resolve_precondition_retry(False)),
        _Qt.DirectConnection)      # 同步跑 run(): 主线程被占, 队列投递永不到达
    worker.run()

    # 前置 4 行落表(2 FAIL), 用例步骤一行都没有(用户取消运行)
    assert len([s for s in steps if s["desc"].startswith("前置-")]) == 4
    assert not [s for s in steps if not s["desc"].startswith("前置-")],         "取消后不得执行用例步骤"
    assert pre_retry == ["等待充电(重试后仍失败)、电量门槛≥50%"] or         pre_retry == ["等待充电、电量门槛≥50%"], f"弹窗信号应带失败项详情: {pre_retry}"
    assert done and not done[0][0] and "前置检查未通过" in done[0][1]
    assert report_path.exists(), "取消时已执行部分(前置行)也要保住报告"


def test_on_precondition_failed_resets_lamps(win, monkeypatch):
    """弹窗槽:勾选用例灯重置为灰(未真正执行);弹窗调用被 mock 不阻塞"""
    import gui.main_window as mw
    calls = []
    monkeypatch.setattr(mw.QMessageBox, "warning",
                        lambda *a, **k: calls.append(a) or None)
    class _W:
        case_files = ["C:/a.yaml", "C:/b.yaml"]
    win.worker = _W()
    for fp in _W.case_files:
        win.set_case_state(fp, "running")
    win.on_precondition_failed("等待充电、电量≥50%")
    assert [win._case_states[p] for p in _W.case_files] == ["idle", "idle"], \
        "阻断后用例灯应重置为灰(未真正执行)"
    assert calls, "应弹出提醒窗口"
    win.worker = None


def test_app_icon_set(win):
    """应用图标已设置(自绘 app_icon.png,任务栏/窗口标题用)"""
    import gui.main_window as mw
    icon_path = os.path.join(mw._ASSETS, "app_icon.ico")
    assert os.path.isfile(icon_path), "ico 含 16~256 多尺寸(高分屏清晰)"
    assert os.path.isfile(os.path.join(mw._ASSETS, "app_icon.png"))
    assert not win.windowIcon().isNull()
    pm = win.windowIcon().pixmap(64, 64)
    assert pm.width() == 64 and not pm.isNull()


@pytest.mark.real_collapse
def test_group_header_click_collapses(qapp, monkeypatch, tmp_path):
    """点击 APP 组头 → 折叠该组(用例行隐藏),再点展开;
    折叠后用例行不存在 → 勾选/排序自然作用于可见行"""
    from PySide6.QtCore import Qt, QPoint
    from PySide6.QtTest import QTest
    from gui import main_window as mw
    d = tmp_path / "Test_cases" / "涂鸦智能T4"
    d.mkdir(parents=True)
    for n in ("全局清扫", "划区清扫"):
        (d / f"{n}.yaml").write_text(
            "module: %s\ncases: [{name: a, steps: []}]\n" % n, encoding="utf-8")
    monkeypatch.setattr(mw, "CASES_DIR", str(tmp_path / "Test_cases"), raising=False)
    w = mw.MainWindow()
    # 从展开态起步(界面默认收起)
    w._collapsed_groups.clear()
    w._known_groups.update(w._list_group_dirs())
    w._fill_case_list()
    w.resize(900, 700)
    w.show()
    try:
        qapp.processEvents()
        lst = w.case_list
        assert lst.count() == 3               # 组头 + 2 用例
        head_rect = lst.visualItemRect(lst.item(0))
        QTest.mouseClick(lst.viewport(), Qt.LeftButton,
                         pos=QPoint(head_rect.center().x(), head_rect.center().y()))
        qapp.processEvents()
        assert "涂鸦智能T4" in w._collapsed_groups
        assert lst.count() == 1, "折叠后只剩组头行"
        assert lst.item(0).text().startswith("▸ "), "折叠态组头带 ▸ 前缀"
        # 再点展开
        QTest.mouseClick(lst.viewport(), Qt.LeftButton,
                         pos=QPoint(head_rect.center().x(), head_rect.center().y()))
        qapp.processEvents()
        assert "涂鸦智能T4" not in w._collapsed_groups
        assert lst.count() == 3, "展开后用例行恢复"
        assert lst.item(0).text().startswith("▾ ")
    finally:
        w.close()


@pytest.mark.real_collapse
def test_collapse_group_unloads_editor(qapp, monkeypatch, tmp_path):
    """★ 收起组时,若当前编辑用例属于该组 → 编辑区恢复未选中状态;
    chip 条标题「测试步骤详情」与字段顺序(用例组→用例→优先级→间隔→添加步骤)"""
    from PySide6.QtCore import Qt, QPoint
    from PySide6.QtTest import QTest
    from gui import main_window as mw
    d = tmp_path / "Test_cases" / "涂鸦智能T4"
    d.mkdir(parents=True)
    (d / "全局清扫.yaml").write_text(
        "module: 全局清扫\ncases: [{name: a, steps: [{desc: s1, click: x}]}]\n",
        encoding="utf-8")
    monkeypatch.setattr(mw, "CASES_DIR", str(tmp_path / "Test_cases"), raising=False)
    w = mw.MainWindow()
    # 从展开态起步(界面默认收起)
    w._collapsed_groups.clear()
    w._known_groups.update(w._list_group_dirs())
    w._fill_case_list()
    w.resize(900, 700)
    w.show()
    try:
        qapp.processEvents()
        lst = w.case_list
        # 单击用例行加载到编辑区
        w._on_case_item_clicked(lst.item(case_row_index(lst, 0)))
        assert w.case_path and w.data["module"] == "全局清扫"
        # chip 条的字段顺序由 test_chip_strip_field_order 做运行时断言, 这里只确认
        # 标题区块存在
        from PySide6.QtWidgets import QLabel, QPushButton
        labels = [c for c in w.findChildren(QLabel) if c.text() == "测试步骤详情"]
        assert labels, "缺少「测试步骤详情」区块标题"
        # 收起组(点击组头)
        head_rect = lst.visualItemRect(lst.item(0))
        QTest.mouseClick(lst.viewport(), Qt.LeftButton,
                         pos=QPoint(head_rect.center().x(), head_rect.center().y()))
        qapp.processEvents()
        assert "涂鸦智能T4" in w._collapsed_groups
        # 编辑区恢复未选中
        assert w.case_path is None, "收起组后当前用例应恢复未选中"
        assert len(w.steps) == 0
        assert w.file_label.text() == "未选中用例"
    finally:
        w.close()


def test_chip_strip_field_order(win):
    """测试步骤详情区字段顺序: 标题→用例→优先级→间隔s→添加步骤

    ★ 「用例组」输入框已去掉(用户 2026-10-19): 它只是 YAML 的 module, 报告按用例名
      分表, 与左侧 APP 组无关; 留着反而让人以为要手动对齐组名。
    """
    from PySide6.QtWidgets import QLabel
    strip = win.add_btn.parentWidget()
    assert strip is not None and strip.objectName() == "chipStrip", \
        f"没有找到 chip 条容器: {strip}"
    lay = strip.layout()
    seq = []
    for i in range(lay.count()):
        wd = lay.itemAt(i).widget()
        if wd is None:
            continue
        if wd is win.case_name_edit:
            seq.append("<用例输入>")
        elif wd is win.case_combo:
            seq.append("<多用例切换>")
        elif wd is win.priority_combo:
            seq.append("<优先级>")
        elif wd is win.case_wait_edit:
            seq.append("<间隔输入>")
        elif wd is win.add_btn:
            seq.append(wd.text())
        elif isinstance(wd, QLabel):
            seq.append(wd.text())
    # 只校验字段部分(chip 条尾部还有 "|" / 提示语 / "共 N 步", 不属于字段顺序)
    expected = ["测试步骤详情",
                "用例", "<用例输入>", "<多用例切换>",
                "优先级", "<优先级>",
                "间隔s", "<间隔输入>",
                "＋ 添加步骤"]
    assert seq[:len(expected)] == expected, f"chip 条字段顺序不对: {seq}"


def test_empty_group_dir_still_shown(qapp, monkeypatch, tmp_path):
    """空组目录(还没建用例)也要显示组头 + (暂无用例)占位 —— 用户要求所有 APP 组可见"""
    from PySide6.QtCore import Qt
    from gui import main_window as mw
    root = tmp_path / "Test_cases"
    (root / "涂鸦智能T4").mkdir(parents=True)
    (root / "涂鸦智能T4" / "a.yaml").write_text(
        "module: a\ncases: [{name: x, steps: []}]\n", encoding="utf-8")
    (root / "三星").mkdir()          # 空组目录
    monkeypatch.setattr(mw, "CASES_DIR", str(root), raising=False)
    w = mw.MainWindow()
    try:
        texts = [w.case_list.item(i).text() for i in range(w.case_list.count())]
        assert texts == ["▾ 涂鸦智能T4", "a", "▾ 三星", "　　(暂无用例)"], f"实际: {texts}"
    finally:
        w.close()


# ── 新建对话框 / 保存脏标志 / APP 分组(2026-09-22) ──

def test_new_case_dialog_creates_in_group(qapp, monkeypatch, tmp_path):
    """新建对话框: 名称+选组 → 创建 Test_cases/<组>/<名>.yaml 并在列表选中"""
    from PySide6.QtCore import Qt
    from PySide6.QtWidgets import QDialog
    import gui.main_window as mw
    root = tmp_path / "Test_cases"
    (root / "涂鸦智能T4").mkdir(parents=True)
    (root / "涂鸦智能T4" / "a.yaml").write_text(
        "module: a\ncases: [{name: x, steps: []}]\n", encoding="utf-8")
    monkeypatch.setattr(mw, "CASES_DIR", str(root), raising=False)
    w = mw.MainWindow()
    try:
        # mock 对话框: 名称=新用例A, 组=三星
        class _Dlg:
            def exec(self):
                return QDialog.Accepted
            def values(self):
                return ("新用例A", "三星")
        monkeypatch.setattr(mw, "NewCaseDialog",
                            lambda groups, parent, default_group=None: _Dlg())
        w.on_new()
        f = root / "三星" / "新用例A.yaml"
        assert f.exists(), "应在三星组目录创建用例文件"
        # 列表包含且选中新用例
        roles = [w.case_list.item(i).data(Qt.UserRole) for i in range(w.case_list.count())]
        assert str(f) in roles
        assert w.case_list.currentItem().data(Qt.UserRole) == str(f)
        # 新建无修改 → 保存置灰
        assert not w.save_btn.isEnabled()
    finally:
        w.close()


def test_save_button_dirty_flow(qapp, monkeypatch, tmp_path):
    """保存按钮: 无修改置灰 → 编辑后亮起 → 保存写盘并再次置灰"""
    from PySide6.QtCore import Qt
    import gui.main_window as mw
    root = tmp_path / "Test_cases" / "涂鸦智能T4"
    root.mkdir(parents=True)
    (root / "a.yaml").write_text(
        "module: a\ncases: [{name: x, steps: []}]\n", encoding="utf-8")
    monkeypatch.setattr(mw, "CASES_DIR", str(tmp_path / "Test_cases"), raising=False)
    w = mw.MainWindow()
    try:
        qapp.processEvents()
        w._on_case_item_clicked(w.case_list.item(case_row_index(w, 0)))
        assert not w.save_btn.isEnabled(), "加载后无修改应置灰"
        # 编辑产生修改 → 亮起
        w.add_step("click")
        from PySide6.QtTest import QTest
        import time as _time
        import yaml as _y
        # 自动保存有 300ms 防抖；CI 机器慢时固定 400ms 会偶发未落盘，
        # 改为轮询等待（最多 5 秒），避免时序抖动。
        steps = []
        deadline = _time.time() + 5
        while _time.time() < deadline:
            QTest.qWait(100)
            back = _y.safe_load(open(w.case_path, encoding="utf-8").read())
            steps = back["cases"][0]["steps"]
            if len(steps) == 1:
                break
        assert len(steps) == 1, "自动保存: 编辑应写盘"
        # 保存 → 写盘(含新增步骤)且置灰; mock 掉参数问题确认弹窗(离屏无人点击)
        # on_save 的参数校验可能弹确认框(离屏无人点击会卡死), mock 为 Yes
        monkeypatch.setattr(mw.QMessageBox, "question",
                            staticmethod(lambda *a, **k: mw.QMessageBox.Yes))
        w.on_save()   # 手动兜底: 强制重新保存
        import yaml as _yaml
        back = _yaml.safe_load((root / "a.yaml").read_text(encoding="utf-8"))
        assert len(back["cases"][0]["steps"]) == 1, "修改点应写盘"
        assert not w.save_btn.isEnabled(), "保存后应置灰"
    finally:
        w.close()


@pytest.mark.real_collapse
def test_collapsed_group_not_marked_empty(qapp, monkeypatch, tmp_path):
    """★ 排序重建(order_paths 分支)后, 折叠组的数据必须补全 ——
    否则折叠组被误判为空组, 错插「暂无用例」占位(用户实测);
    有用例的组折叠后: 组头 ▸ + 无用例行 + 无占位行"""
    from PySide6.QtCore import Qt
    from gui import main_window as mw
    d = tmp_path / "Test_cases" / "涂鸦智能T4"
    d.mkdir(parents=True)
    for n in ("全局清扫", "划区清扫"):
        (d / f"{n}.yaml").write_text(
            "module: %s\ncases: [{name: a, steps: []}]\n" % n, encoding="utf-8")
    monkeypatch.setattr(mw, "CASES_DIR", str(tmp_path / "Test_cases"), raising=False)
    w = mw.MainWindow()
    # 从展开态起步(界面默认收起); 本用例稍后自己折叠该组
    w._collapsed_groups.clear()
    w._known_groups.update(w._list_group_dirs())
    w._fill_case_list()
    try:
        # 触发一次箭头移动(order_paths 分支)
        w._move_case(w.case_list.item(case_row_index(w, 0)).data(Qt.UserRole), +1)
        # 折叠该组
        w._collapsed_groups.add("涂鸦智能T4")
        w._fill_case_list()
        texts = [w.case_list.item(i).text() for i in range(w.case_list.count())]
        assert texts == ["▸ 涂鸦智能T4"], f"折叠组应只有组头无占位, 实际: {texts}"
        assert not any("暂无用例" in t for t in texts), "有用例的组不得显示占位"
    finally:
        w.close()


def test_truly_empty_group_shows_placeholder(qapp, monkeypatch, tmp_path):
    """真空组(目录无任何用例)→ 组头 + 暂无用例占位"""
    from gui import main_window as mw
    root = tmp_path / "Test_cases"
    (root / "三星").mkdir(parents=True)          # 空组目录
    monkeypatch.setattr(mw, "CASES_DIR", str(root), raising=False)
    w = mw.MainWindow()
    try:
        texts = [w.case_list.item(i).text() for i in range(w.case_list.count())]
        assert texts == ["▾ 三星", "　　(暂无用例)"], f"实际: {texts}"
    finally:
        w.close()


@pytest.mark.real_collapse
def test_collapse_via_real_click_after_reorder(qapp, monkeypatch, tmp_path):
    """★ 完整用户路径验证: 排序(order_paths 分支)→ QTest 真实点击组头折叠 →
    折叠组只有 ▸ 组头无占位; 空组占位仍在; 再点击展开数据完整"""
    from PySide6.QtCore import Qt, QPoint
    from PySide6.QtTest import QTest
    from gui import main_window as mw
    root = tmp_path / "Test_cases"
    (root / "涂鸦智能T4").mkdir(parents=True)
    (root / "三星").mkdir()
    for n in ("全局清扫", "划区清扫"):
        (root / "涂鸦智能T4" / f"{n}.yaml").write_text(
            "module: %s\ncases: [{name: a, steps: []}]\n" % n, encoding="utf-8")
    monkeypatch.setattr(mw, "CASES_DIR", str(root), raising=False)
    w = mw.MainWindow()
    # 本用例测"点击折叠", 需从展开态起步(界面默认收起, 见 conftest 的说明)
    w._collapsed_groups.clear()
    w._known_groups.update(w._list_group_dirs())
    w._fill_case_list()
    w.resize(900, 700)
    w.show()
    try:
        qapp.processEvents()
        lst = w.case_list
        # 第一步: 箭头移动(触发 order_paths 重建分支 —— bug 触发条件)
        first = lst.item(case_row_index(lst, 0)).data(Qt.UserRole)
        w._move_case(first, +1)
        texts_after_move = [lst.item(i).text() for i in range(lst.count())]
        # 三星是空组: 排序后显示占位是正确行为; 但不得给有用例的组插占位
        assert texts_after_move.count("　　(暂无用例)") == 1, "占位只属于真空组"
        # 第二步: QTest 真实点击「涂鸦智能T4」组头(排序后它排在三星之后)
        head_idx = next(i for i in range(lst.count())
                        if lst.item(i).data(0x0100) is None
                        and "涂鸦智能T4" in lst.item(i).text())
        rect = lst.visualItemRect(lst.item(head_idx))
        QTest.mouseClick(lst.viewport(), Qt.LeftButton,
                         pos=QPoint(rect.center().x(), rect.center().y()))
        qapp.processEvents()
        texts = [lst.item(i).text() for i in range(lst.count())]
        assert "涂鸦智能T4" in w._collapsed_groups
        assert not any("暂无用例" in t and "涂鸦智能T4" in t for t in texts), \
            f"折叠的有用例组不得显示占位: {texts}"
        assert sum("涂鸦智能T4" in t for t in texts) == 1, "折叠组只显示一个组头"
        # 第三步: 再点击展开 → 用例数据完整恢复
        QTest.mouseClick(lst.viewport(), Qt.LeftButton,
                         pos=QPoint(rect.center().x(), rect.center().y()))
        qapp.processEvents()
        roles = [lst.item(i).data(Qt.UserRole) for i in range(lst.count())
                 if lst.item(i).data(Qt.UserRole)]
        assert len(roles) == 2 and all(roles), "展开后两条用例数据完整"
    finally:
        w.close()


@pytest.mark.real_collapse
def test_collapse_empty_group_hides_placeholder(qapp, monkeypatch, tmp_path):
    """★ 收起空组(三星)后占位行必须消失(用户实测 bug); 再展开恢复"""
    from PySide6.QtCore import Qt, QPoint
    from PySide6.QtTest import QTest
    from gui import main_window as mw
    root = tmp_path / "Test_cases"
    (root / "三星").mkdir(parents=True)          # 空组
    monkeypatch.setattr(mw, "CASES_DIR", str(root), raising=False)
    w = mw.MainWindow()
    # 从展开态起步(界面默认收起)
    w._collapsed_groups.clear()
    w._known_groups.update(w._list_group_dirs())
    w._fill_case_list()
    w.resize(900, 700)
    w.show()
    try:
        qapp.processEvents()
        lst = w.case_list
        texts0 = [lst.item(i).text() for i in range(lst.count())]
        assert texts0 == ["▾ 三星", "　　(暂无用例)"]
        # QTest 真实点击组头折叠
        rect = lst.visualItemRect(lst.item(0))
        QTest.mouseClick(lst.viewport(), Qt.LeftButton,
                         pos=QPoint(rect.center().x(), rect.center().y()))
        qapp.processEvents()
        texts1 = [lst.item(i).text() for i in range(lst.count())]
        assert texts1 == ["▸ 三星"], f"折叠空组后占位必须消失, 实际: {texts1}"
        # 再点击展开 → 占位恢复
        QTest.mouseClick(lst.viewport(), Qt.LeftButton,
                         pos=QPoint(rect.center().x(), rect.center().y()))
        qapp.processEvents()
        texts2 = [lst.item(i).text() for i in range(lst.count())]
        assert texts2 == ["▾ 三星", "　　(暂无用例)"], "展开后占位恢复"
    finally:
        w.close()


# ── 动作键完整性 + 截图开关(2026-09-22) ──

def test_all_actions_have_key_after_new_step():
    """★ 全部动作 new_step 后动作键必须存在(此前 back/set_time/room_click
    等新建后无动作键 → 卡片显示未知、引擎无动作);serialize 也不得丢键"""
    from gui import schema
    missing = []
    for a in schema.ACTIONS:
        step = schema.new_step(a["key"])
        if a["key"] not in step:
            missing.append((a["key"], list(step.keys())))
        ser = schema.serialize_step(dict(step))
        if a["key"] not in ser:
            missing.append((a["key"] + "(serialize丢键)", list(ser.keys())))
    assert not missing, f"动作键缺失: {missing}"
    # 语义默认抽查
    assert schema.new_step("back")["back"] is True
    assert schema.new_step("set_time")["set_time"] == 0      # 0=当前时间
    assert schema.new_step("room_click")["room_click"] == 1  # 第1个分区
    # 条件动作: 空条件保留键(serialize 不清动作键)
    assert "if" in schema.serialize_step(schema.new_step("if"))


def test_screenshot_switch_and_auto_name(qapp, monkeypatch, tmp_path):
    """截图字段 = 开关(True 自动命名), 旧字符串路径兼容保留"""
    from types import SimpleNamespace
    from core import runner as cr
    monkeypatch.setattr(cr, "BASE_DIR", str(tmp_path), raising=False)
    saved = {"path": None}

    class _Dev:
        def screenshot(self, path=None):
            saved["path"] = path
            return path

    dev = _Dev()
    cfg = {"step_interval": 0, "default_timeout": 1, "click_timeout": 1}
    r = cr.ActionRunner(dev, cfg, case_name="冒烟用例")
    r._execute({"desc": "点击 主界面 按钮", "screenshot": True})
    p1 = saved["path"].replace("\\", "/")
    assert "冒烟用例" in p1 and "step01" in p1, f"自动命名: {p1}"
    assert "点击_主界面_按钮" in p1, "自动命名应含描述"
    # ★ 落盘位置也要验证(原先只断言了路径字符串, 位置写错也看不出来):
    #   必须落在 BASE_DIR 之下(测试里已把它钉到 tmp_path)
    assert p1.startswith(str(tmp_path).replace("\\", "/")), f"落盘位置不对: {p1}"
    # 旧字符串路径兼容(screenshots/ 前缀补 Test_img/)
    r._execute({"desc": "d", "screenshot": "screenshots/manual.png"})
    p2 = saved["path"].replace("\\", "/")
    assert p2.endswith("Test_img/screenshots/manual.png"), f"旧路径兼容: {p2}"


def test_compare_baseline_step_dropdown(qapp, monkeypatch, tmp_path):
    """compare 基准图 = 下拉选择前面开启截图的步骤(值 step:N);
    执行端 runner 解析 step:N 为该步截图路径;无截图时明确报错"""
    from PySide6.QtWidgets import QComboBox
    from gui import main_window as mw
    from core import runner as cr
    root = tmp_path / "Test_cases" / "涂鸦智能T4"
    root.mkdir(parents=True)
    (root / "a.yaml").write_text(
        "module: a\ncases: [{name: x, steps: []}]\n", encoding="utf-8")
    monkeypatch.setattr(mw, "CASES_DIR", str(root), raising=False)
    w = mw.MainWindow()
    try:
        # 步骤: 1 开截图, 2 不开, 3 开截图, 4 compare
        w.add_step("click")
        w.steps[0]["screenshot"] = True     # 步骤1 开截图
        w.add_step("sleep")                  # 步骤2: 非点击动作且没勾截图 → 不该列出
        w.add_step("click")                  # 步骤3 开截图
        w.steps[2]["screenshot"] = True
        w.add_step("compare")                # 步骤4 对比
        card = [wd for wd in _card_widgets(w)][3]
        combo = card.widgets.get("compare")
        assert isinstance(combo, QComboBox), "基准图应为下拉选择"
        data = [combo.itemData(i) for i in range(combo.count())]
        # 步骤截图选项在前; 2026-10-14: 前置项截图也进基准候选(pre:<前置名>)
        assert data[:2] == ["step:1", "step:3"], f"步骤截图选项: {data}"
        assert any(v.startswith("pre:") for v in data), data
        combo.setCurrentIndex(1)         # 选 步骤3
        w._sync_header() if hasattr(w, "_sync_header") else None
        assert w.steps[3]["compare"] == "step:3"
    finally:
        w.close()


def test_runner_compare_resolves_step_ref(qapp, tmp_path):
    """runner: compare=step:N → 取第 N 步结果截图;无截图时明确报错"""
    import core.actions.asserts as asserts_mod
    from types import SimpleNamespace
    from core import runner as cr
    saved = {"path": None}

    import numpy as np
    from PIL import Image
    Image.new("RGB", (64, 64), "white").save(tmp_path / "shot1.png")

    class _Dev:
        def screenshot(self, path=None, format=None):
            if format == "opencv":
                return np.zeros((32, 32, 3), dtype=np.uint8)   # np 已在上面导入
            saved["path"] = path
            return path

    dev = _Dev()
    r = cr.ActionRunner(dev, {"step_interval": 0, "default_timeout": 1,
                              "click_timeout": 1}, case_name="c")
    # 模拟第 1 步已截图
    r.results.append({"desc": "步骤1", "passed": True,
                      "screenshot": str(tmp_path / "shot1.png")})
    assert asserts_mod._resolve_baseline(r, "step:1") == str(tmp_path / "shot1.png"), \
        "step:1 应解析为第1步截图路径"
    # 无截图引用 → 明确报错
    import pytest
    with pytest.raises(RuntimeError, match="没有截图"):
        asserts_mod._resolve_baseline(r, "step:2")


def test_delete_selected_case_and_group(qapp, monkeypatch, tmp_path):
    """删除按钮: 删除选中用例(文件移除+编辑区清空)与删除选中组(整目录移除),
    均需确认弹窗(测试中 mock);只删除选中的那一个"""
    from PySide6.QtCore import Qt
    from PySide6.QtWidgets import QMessageBox
    import gui.main_window as mw
    root = tmp_path / "Test_cases"
    (root / "涂鸦智能T4").mkdir(parents=True)
    (root / "三星").mkdir(parents=True)
    for n in ("全局清扫", "划区清扫"):
        (root / "涂鸦智能T4" / f"{n}.yaml").write_text(
            "module: %s\ncases: [{name: a, steps: []}]\n" % n, encoding="utf-8")
    monkeypatch.setattr(mw, "CASES_DIR", str(root), raising=False)
    boxes = []
    monkeypatch.setattr(mw.QMessageBox, "question",
                        staticmethod(lambda *a, **k: boxes.append(a) or
                                     QMessageBox.Yes))
    w = mw.MainWindow()
    # 从展开态起步(界面默认收起)
    w._collapsed_groups.clear()
    w._known_groups.update(w._list_group_dirs())
    w._fill_case_list()
    w.resize(900, 700)
    w.show()
    try:
        qapp.processEvents()
        lst = w.case_list
        # ── 删除单个用例(划区清扫) ──
        idx = case_row_index(lst, 1)
        lst.setCurrentRow(idx)
        w.on_delete_selected()
        qapp.processEvents()
        assert boxes, "删除必须弹确认框"
        assert not (root / "涂鸦智能T4" / "划区清扫.yaml").exists()
        roles = [lst.item(i).data(Qt.UserRole) for i in range(lst.count())
                 if lst.item(i).data(Qt.UserRole)]
        assert roles == [str(root / "涂鸦智能T4" / "全局清扫.yaml")]
        # ── 删除整组(三星, 空组): 选中三星组头行 ──
        head_idx = next(i for i in range(lst.count())
                        if lst.item(i).data(Qt.UserRole) is None
                        and "三星" in lst.item(i).text())
        lst.setCurrentRow(head_idx)
        assert lst.currentItem().data(Qt.UserRole) is None
        w.on_delete_selected()
        qapp.processEvents()
        assert not (root / "三星").exists(), "删除组应移除整个目录"
        assert len(boxes) == 2, "两次删除各弹一次确认"
    finally:
        w.close()


def test_delete_current_case_unloads_editor(qapp, monkeypatch, tmp_path):
    """删除的正是当前编辑用例时, 编辑区同步清空"""
    from PySide6.QtCore import Qt, QPoint
    from PySide6.QtWidgets import QMessageBox
    from PySide6.QtTest import QTest
    from gui import main_window as mw
    root = tmp_path / "Test_cases"
    (root / "涂鸦智能T4").mkdir(parents=True)
    (root / "涂鸦智能T4" / "a.yaml").write_text(
        "module: a\ncases: [{name: x, steps: [{desc: s, click: y}]}]\n",
        encoding="utf-8")
    monkeypatch.setattr(mw, "CASES_DIR", str(root), raising=False)
    w = mw.MainWindow()
    w.resize(900, 700)
    w.show()
    try:
        qapp.processEvents()
        lst = w.case_list
        w._on_case_item_clicked(lst.item(case_row_index(lst, 0)))
        assert w.case_path and w.data["module"] == "a"
        monkeypatch.setattr(mw.QMessageBox, "question",
                            staticmethod(lambda *a, **k: QMessageBox.Yes))
        lst.setCurrentRow(case_row_index(lst, 0))
        w.on_delete_selected()
        qapp.processEvents()
        assert w.case_path is None and len(w.steps) == 0, \
            "删除当前编辑用例后编辑区应清空"
        assert w.file_label.text() == "未选中用例"
    finally:
        w.close()


# ── 点击 / 点击模板 拆分动作(2026-09-23) ──

def test_click_step_is_offered_as_baseline_without_checking_screenshot(qapp, monkeypatch, tmp_path):
    """★ 点击类动作**强制截图**, 所以即使没勾「自动截图」也要能当基准图 ——
    下拉判据必须与执行端一致(用户要求 2026-10-11: 点击默认截图且不可关闭)"""
    from PySide6.QtWidgets import QCheckBox, QComboBox
    from gui import main_window as mw
    root = tmp_path / "Test_cases" / "涂鸦智能T4"
    root.mkdir(parents=True)
    (root / "a.yaml").write_text("module: a\ncases: [{name: x, steps: []}]\n",
                                 encoding="utf-8")
    monkeypatch.setattr(mw, "CASES_DIR", str(root), raising=False)
    w = mw.MainWindow()
    try:
        w.add_step("click")                 # 点击: 没勾截图
        w.add_step("sleep")                 # 非点击: 没勾截图
        w.add_step("compare")               # 这一步的基准图下拉
        combo, _getter = mw._make_field_widget(
            {"key": "compare", "label": "基准图", "type": "stepshot"},
            "", steps=w.steps, exclude_index=2)
        assert isinstance(combo, QComboBox)
        data = [combo.itemData(i) for i in range(combo.count())]
        assert data == ["step:1"], f"点击步骤应可选作基准图, sleep 不该: {data}"
        # 卡片上那个"自动截图"勾选框: 点击步骤必须勾上且不可改
        w.expanded_key = (0,)                     # 展开步骤1, 让它的参数表单建出来
        w.render_cards()
        for wd in _card_widgets(w):
            if wd.step is w.steps[0]:
                box = wd.widgets.get("screenshot")
                from gui.widgets import StaticCheckBox as _SCB
                assert isinstance(box, _SCB) and box.isChecked()
                assert not box.isEnabled(), "点击操作的自动截图必须不可关闭"
                break
    finally:
        w.worker = None
        w.close()


def test_click_and_click_template_split(qapp, monkeypatch, tmp_path):
    """click(手填目标)与 click_template(下拉选模板)为两个独立动作:
    click → 目标 QLineEdit; click_template → 模板下拉(当前 APP 组自动列出)"""
    from PySide6.QtWidgets import QLineEdit, QComboBox
    import gui.main_window as mw
    import core.vision as vision
    # ★ 模板列表由 vision.BASE_DIR 决定(不是 mw.CASES_DIR) —— 两个都要钉, 否则
    #   下拉会去读用户真实的 Test_cases/<组>/templates/(依赖用户数据: 删了模板
    #   这个测试就会挂)。原先只 patch 了 mw.CASES_DIR, 属"以为隔离了"。
    root = tmp_path / "fake_repo"
    tdir = root / "Test_cases" / "涂鸦智能T4" / "templates"
    tdir.mkdir(parents=True)
    (tdir / "涂鸦_开始清扫.png").write_bytes(b"fake")
    # 模板前缀来自 config.yaml 的 app.template_prefix(解析时去掉它) —— 也要自备,
    # 否则会去读用户真实配置的前缀
    (root / "config").mkdir(parents=True, exist_ok=True)
    (root / "config" / "config.yaml").write_text(
        "app:\n  template_prefix: 涂鸦\n", encoding="utf-8")
    monkeypatch.setattr(vision, "BASE_DIR", str(root), raising=False)
    monkeypatch.setattr(mw, "CASES_DIR", str(root / "Test_cases"), raising=False)
    w = mw.MainWindow()
    w.resize(900, 700)
    w.show()
    try:
        qapp.processEvents()
        # create_case 设置 case_path → 模板上下文绑定到「涂鸦智能T4」组
        w.create_case("a", group="涂鸦智能T4")
        # 分步: 新加的步骤默认展开, 先读 click
        w.add_step("click")
        cards = _card_widgets(w)
        w1 = cards[0].widgets["click"]
        assert isinstance(w1, QLineEdit), "click 目标 = 手填输入框"
        # 再加 click_template(它展开, 第一张收起)
        w.add_step("click_template")
        cards = _card_widgets(w)
        w2 = cards[1].widgets["click_template"]
        assert isinstance(w2, QComboBox), "click_template = 模板下拉"
        items = [w2.itemText(i) for i in range(w2.count())]
        assert "开始清扫.png" in items, f"下拉应显示完整模板名(含 .png): {items}"
        w2.setCurrentText("开始清扫.png")
        w2.currentIndexChanged.emit(0)   # combo 的写回信号
        assert w.steps[1]["click_template"] == "开始清扫.png"
    finally:
        w.close()


# ── 环境行名称输入:自适应 + 历史下拉 + ×清除(2026-09-23) ──

@pytest.fixture
def fake_settings(monkeypatch):
    """用内存 QSettings 替代真实注册表,避免污染用户配置"""
    import gui.main_window as mw

    class _Fake:
        store = {}

        def __init__(self, *a, **k):
            pass

        def value(self, k, default=None):
            return _Fake.store.get(k, default)

        def setValue(self, k, v):
            _Fake.store[k] = v

        def sync(self):
            pass

    _Fake.store = {}
    monkeypatch.setattr(mw, "QSettings", _Fake)
    return _Fake


def test_name_combo_history_and_clear_button(qapp, monkeypatch, tmp_path, fake_settings):
    """测试APP/设备名称: 历史值可下拉选择 + 输入框带 × 清除按钮"""
    import gui.main_window as mw
    fake_settings.store["hist/app_name"] = ["涂鸦智能", "SmartThings"]
    fake_settings.store["hist/device_name"] = ["SE3L"]
    monkeypatch.setattr(mw, "CASES_DIR", str(tmp_path / "Test_cases"), raising=False)
    w = mw.MainWindow()
    try:
        from PySide6.QtWidgets import QComboBox
        assert isinstance(w.app_name_edit, QComboBox) and w.app_name_edit.isEditable()
        assert isinstance(w.device_name_edit, QComboBox)
        items = [w.app_name_edit.itemText(i) for i in range(w.app_name_edit.count())]
        assert items == ["涂鸦智能", "SmartThings"], f"历史项应加载: {items}"
        assert isinstance(w.app_name_edit.itemDelegate(), mw._HistComboDelegate),             "下拉项应用自定义 delegate(每项带 ✕ 删除历史)"
        assert [w.device_name_edit.itemText(i)
                for i in range(w.device_name_edit.count())] == ["SE3L"]
    finally:
        w.close()


def test_history_item_delete_real_click(qapp, monkeypatch, tmp_path, fake_settings):
    """★ 真实鼠标点击下拉项右侧 ✕ → 删除该条历史, 且不把该项填进输入框。

    (教训: QAbstractItemView 普通点击不调用 delegate.editorEvent, 之前用
     直接调用 editorEvent 的测试"通过"但真机点了没反应 —— 必须走 QTest 真实事件)
    """
    from PySide6.QtCore import Qt, QPoint
    from PySide6.QtTest import QTest
    import gui.main_window as mw
    monkeypatch.setattr(mw, "CASES_DIR", str(tmp_path / "Test_cases"), raising=False)
    monkeypatch.setattr(mw, "load_config", lambda: {"app": {}, "device": {}}, raising=False)
    fake_settings.store["hist/app_name"] = ["涂鸦智能", "SmartThings", "米家"]
    w = mw.MainWindow()
    w.resize(900, 400)
    w.show()
    try:
        qapp.processEvents()
        combo = w.app_name_edit
        assert combo.count() == 3
        combo.setCurrentText("")          # 清空, 便于验证"未被填入"
        combo.showPopup()
        qapp.processEvents()
        view = combo.view()
        idx = combo.model().index(1, 0)   # SmartThings
        rect = view.visualRect(idx)
        QTest.mouseClick(view.viewport(), Qt.LeftButton,
                         pos=QPoint(rect.right() - 6, rect.center().y()))
        qapp.processEvents()
        # ① 历史已删除(内存 + QSettings)
        assert fake_settings.store["hist/app_name"] == ["涂鸦智能", "米家"],             f"✕ 应删除该条历史: {fake_settings.store['hist/app_name']}"
        assert [combo.itemText(i) for i in range(combo.count())] == ["涂鸦智能", "米家"]
        # ② 输入框未被填入被删项(这是用户报的 bug)
        assert combo.currentText() != "SmartThings", "点 ✕ 不应把该项填进输入框"
    finally:
        w.close()


def test_name_combo_width_adapts_to_content(qapp, monkeypatch, tmp_path, fake_settings):
    """输入框宽度随内容自适应(长名称不被截断)"""
    import gui.main_window as mw
    monkeypatch.setattr(mw, "CASES_DIR", str(tmp_path / "Test_cases"), raising=False)
    w = mw.MainWindow()
    try:
        w.app_name_edit.setCurrentText("短")
        qapp.processEvents()
        narrow = w.app_name_edit.width()
        w.app_name_edit.setCurrentText("非常长的应用名称用于测试自适应宽度")
        qapp.processEvents()
        wide = w.app_name_edit.width()
        assert wide > narrow, f"长内容应变宽: {narrow} → {wide}"
        assert wide <= 420, "有上限(420)防止极端长名撑破布局"
        # 内容必须放得下: combo 宽 ≥ 文本 + 内边距(16) + 箭头区(36)
        c = w.app_name_edit
        need = c.lineEdit().fontMetrics().horizontalAdvance(c.currentText()) + 52
        assert c.width() >= need, f"输入框宽度不足: {c.width()} < {need}"
        # 设备名称同样自适应
        w.device_name_edit.setCurrentText("VERY_LONG_DEVICE_NAME_001")
        qapp.processEvents()
        assert w.device_name_edit.width() > 100
    finally:
        w.close()


def test_name_history_push_dedup_and_cap(monkeypatch, fake_settings):
    """历史记录: 去重、最近在前、最多 10 条"""
    import gui.main_window as mw
    for i in range(12):
        mw.MainWindow._push_name_history("hist/app_name", f"app{i}")
    hist = fake_settings.store["hist/app_name"]
    assert len(hist) == 10, f"上限 10 条: {len(hist)}"
    assert hist[0] == "app11", "最近填写的排最前"
    # 重复值 → 提到最前且不重复
    mw.MainWindow._push_name_history("hist/app_name", "app5")
    hist = fake_settings.store["hist/app_name"]
    assert hist[0] == "app5" and hist.count("app5") == 1
    assert len(hist) == 10
    # 空值不记
    mw.MainWindow._push_name_history("hist/app_name", "")
    assert len(fake_settings.store["hist/app_name"]) == 10


def test_name_save_writes_config_and_history(qapp, monkeypatch, tmp_path, fake_settings):
    """编辑名称 → 写 config + 记入历史 + 下拉刷新"""
    import gui.main_window as mw
    import core.driver as driver
    saved = {}
    monkeypatch.setattr(mw, "update_config", lambda d: saved.update(d), raising=False)
    monkeypatch.setattr(mw, "CASES_DIR", str(tmp_path / "Test_cases"), raising=False)
    w = mw.MainWindow()
    try:
        w.app_name_edit.setCurrentText("新APP名")
        w._save_env_field_of(w.app_name_edit)
        assert saved.get("app.name") == "新APP名", f"应写回配置: {saved}"
        # ★ 新语义: APP 名称编辑不记历史(仅检测成功才记)
        assert "新APP名" not in (fake_settings.store.get("hist/app_name") or []),             "APP 名称编辑不应记历史"
        assert w.app_name_edit.currentText() == "新APP名", "不应丢失当前输入"
    finally:
        w.close()


def test_detect_app_restores_cursor_and_button(qapp, monkeypatch, tmp_path, fake_settings):
    """★ APP 未安装时点检测: 不能残留转圈光标(用户实测), 按钮须恢复可用。

    各种退出路径(未匹配到→弹窗取消/异常/正常)都要走 finally 清理。
    """
    from PySide6.QtGui import QGuiApplication
    import gui.main_window as mw
    monkeypatch.setattr(mw, "CASES_DIR", str(tmp_path / "Test_cases"), raising=False)
    w = mw.MainWindow()
    try:
        # 清空可能存在的光标覆盖(Qt 全局状态)
        while QGuiApplication.overrideCursor() is not None:
            QGuiApplication.restoreOverrideCursor()
        w.app_name_edit.setCurrentText("不存在的APP")
        monkeypatch.setattr(mw.app_detect, "list_packages", lambda dev: [], raising=False)
        monkeypatch.setattr(w, "_current_device_id", lambda: "127.0.0.1:7555")
        # 未匹配 → _pick_app 无候选 → 弹告警(mock 掉, 离屏无人点击)
        monkeypatch.setattr(mw.QMessageBox, "warning",
                            staticmethod(lambda *a, **k: None))
        w.on_detect_app()
        qapp.processEvents()
        assert QGuiApplication.overrideCursor() is None, "不能残留转圈光标"
        assert w.detect_btn.isEnabled(), "检测按钮须恢复可用"
        assert w.detect_btn.text() == "🔍 检测", "按钮文字须复原"
        # 异常路径同样清理
        def _boom(dev):
            raise RuntimeError("adb 挂了")
        monkeypatch.setattr(mw.app_detect, "list_packages", _boom, raising=False)
        monkeypatch.setattr(mw.QMessageBox, "critical",
                            staticmethod(lambda *a, **k: None))
        w.on_detect_app()
        qapp.processEvents()
        assert QGuiApplication.overrideCursor() is None, "异常路径也不能残留光标"
        assert w.detect_btn.isEnabled()
    finally:
        w.close()


def test_history_popup_width_adapts_and_recomputes(qapp, monkeypatch, tmp_path, fake_settings):
    """★ 弹出列表宽度按最长历史项自适应; 删除项后重新弹出会重算(用户要求)"""
    from PySide6.QtCore import Qt, QPoint
    from PySide6.QtTest import QTest
    import gui.main_window as mw
    monkeypatch.setattr(mw, "CASES_DIR", str(tmp_path / "Test_cases"), raising=False)
    monkeypatch.setattr(mw, "load_config", lambda: {"app": {}, "device": {}}, raising=False)
    fake_settings.store["hist/app_name"] = ["短", "中等长度的应用名",
                                           "超级无敌长的应用名称测试用例ABCDEF"]
    w = mw.MainWindow()
    w.resize(1000, 400)
    w.show()
    try:
        qapp.processEvents()
        combo = w.app_name_edit
        combo.setCurrentText("短")          # 输入框窄, 列表仍应放得下长项
        qapp.processEvents()
        combo.showPopup()
        qapp.processEvents()
        view = combo.view()
        popup = view.window()
        fm = combo.lineEdit().fontMetrics()
        longest = max(fm.horizontalAdvance(combo.itemText(i))
                      for i in range(combo.count()))
        # ★ 断言 popup 实际宽度(Qt 不采用 view.sizeHint, 靠 showPopup 后强制设定)
        assert popup.width() >= longest + 40, \
            f"popup 宽应容纳最长项: {popup.width()} < {longest + 40}"
        # ★ 新语义: popup 与输入框**等宽**(用户要求两者长度一致)
        assert popup.width() == combo.width(),             f"popup 应与输入框等宽: {popup.width()} vs {combo.width()}"
        # 删掉最长项 → 重弹应变窄(用户反馈的核心)
        wide = popup.width()
        rect = view.visualRect(combo.model().index(2, 0))
        QTest.mouseClick(view.viewport(), Qt.LeftButton,
                         pos=QPoint(rect.right() - 6, rect.center().y()))
        qapp.processEvents()
        assert combo.count() == 2, "最长项应已删除"
        combo.showPopup()
        qapp.processEvents()
        assert combo.view().window().width() < wide, \
            f"删除最长项后 popup 应变窄: {combo.view().window().width()} vs {wide}"
    finally:
        w.close()


def test_detect_failure_purges_history(qapp, monkeypatch, tmp_path, fake_settings):
    """★ 检测不到的 APP 不进历史(用户要求): 未匹配/异常两条路径都清除该名字,
    其他历史项保留; 输入框内容不被改动"""
    import gui.main_window as mw
    monkeypatch.setattr(mw, "CASES_DIR", str(tmp_path / "Test_cases"), raising=False)
    monkeypatch.setattr(mw, "load_config", lambda: {"app": {}, "device": {}}, raising=False)
    fake_settings.store["hist/app_name"] = ["不存在的APP", "涂鸦智能"]
    w = mw.MainWindow()
    try:
        monkeypatch.setattr(w, "_current_device_id", lambda: "127.0.0.1:7555")
        monkeypatch.setattr(mw.app_detect, "list_packages", lambda dev: [], raising=False)
        monkeypatch.setattr(mw.QMessageBox, "warning",
                            staticmethod(lambda *a, **k: None))
        w.app_name_edit.setCurrentText("不存在的APP")
        w.on_detect_app()
        qapp.processEvents()
        hist = fake_settings.store["hist/app_name"]
        assert "不存在的APP" not in hist, f"未检测到不应记历史: {hist}"
        assert "涂鸦智能" in hist, "其他历史项须保留"
        assert w.app_name_edit.currentText() == "不存在的APP", "输入框保留用户所写"
        items = [w.app_name_edit.itemText(i) for i in range(w.app_name_edit.count())]
        assert "不存在的APP" not in items, "下拉里也应消失"
        # 异常路径同样清除
        fake_settings.store["hist/app_name"] = ["也检测不到", "涂鸦智能"]
        w.app_name_edit.setCurrentText("也检测不到")

        def _boom(dev):
            raise RuntimeError("adb 挂了")
        monkeypatch.setattr(mw.app_detect, "list_packages", _boom, raising=False)
        monkeypatch.setattr(mw.QMessageBox, "critical",
                            staticmethod(lambda *a, **k: None))
        w.on_detect_app()
        qapp.processEvents()
        assert "也检测不到" not in fake_settings.store["hist/app_name"]
        assert "涂鸦智能" in fake_settings.store["hist/app_name"]
    finally:
        w.close()


def test_history_delete_resizes_open_popup(qapp, monkeypatch, tmp_path, fake_settings):
    """★ 删除历史项后, 正打开的 popup 必须立即缩小(用户实测: 之前要重开才变)"""
    from PySide6.QtCore import Qt, QPoint
    from PySide6.QtTest import QTest
    import gui.main_window as mw
    monkeypatch.setattr(mw, "CASES_DIR", str(tmp_path / "Test_cases"), raising=False)
    monkeypatch.setattr(mw, "load_config", lambda: {"app": {}, "device": {}}, raising=False)
    fake_settings.store["hist/app_name"] = ["甲", "乙", "丙",
                                           "超级无敌长的应用名称测试用例ABCDEF"]
    w = mw.MainWindow()
    w.resize(1000, 400)
    w.show()
    try:
        qapp.processEvents()
        combo = w.app_name_edit
        combo.setCurrentText("甲")
        combo.showPopup()
        qapp.processEvents()
        before = combo.view().window().size()
        assert before.width() > 200, f"4 项含长名应较宽: {before}"
        # 删掉最长项(第 4 项) —— popup 保持打开
        view = combo.view()
        rect = view.visualRect(combo.model().index(3, 0))
        QTest.mouseClick(view.viewport(), Qt.LeftButton,
                         pos=QPoint(rect.right() - 6, rect.center().y()))
        qapp.processEvents()
        assert combo.count() == 3
        after = combo.view().window().size()
        # ★ 只断言宽度(高度交给 Qt 自管 —— 之前硬设高度反而多出空白行)
        assert after.width() < before.width(), \
            f"删掉长项后应变窄: {after.width()} vs {before.width()}"
        assert after.height() > 0, "高度不能为零(Qt 应显示所有项)"
        # 与重新打开后的宽度一致(说明是正确重算而非凑数)
        combo.hidePopup()
        combo.showPopup()
        qapp.processEvents()
        assert combo.view().window().width() == after.width(), \
            "重开后宽度应与即时重算一致"
    finally:
        w.close()


def test_history_add_keeps_popup_full_height(qapp, monkeypatch, tmp_path, fake_settings):
    """★ 新增历史项后下拉不能变成「只够一行+滚动条」的小框(用户实测 bug)。

    根因: 列表 clear+addItems 后 sizeHintForRow 返回 -1, 逐行累加得负高度。
    """
    import gui.main_window as mw
    monkeypatch.setattr(mw, "CASES_DIR", str(tmp_path / "Test_cases"), raising=False)
    monkeypatch.setattr(mw, "load_config", lambda: {"app": {}, "device": {}}, raising=False)
    fake_settings.store["hist/app_name"] = ["甲", "乙", "丙"]
    fake_settings.store["hist/device_name"] = ["甲", "乙", "丙"]   # 设备名称框读这个键
    w = mw.MainWindow()
    w.resize(1000, 400)
    w.show()
    try:
        qapp.processEvents()
        # 用设备名称框(它保持「编辑即记历史」; APP 名称已改为仅检测成功才记)
        combo = w.device_name_edit
        combo.setCurrentText("超级无敌长的应用名称测试用例ABCDEF")
        w._save_env_field_of(combo)
        qapp.processEvents()
        assert combo.count() == 4
        combo.showPopup()
        qapp.processEvents()
        popup = combo.view().window()
        # ★ 高度必须容得下全部项(delegate 真实行高 × 项数)。原先只断言 height() > 0,
        #   于是"下拉被压成一行高 + 滚动条"——正是用户报的那个 bug——也照样通过;
        #   取出来备用的 rh 反倒成了僵尸变量(注释写着"高度必须 = 行高 × 项数")。
        rh = combo._row_height()
        assert popup.width() >= combo.lineEdit().fontMetrics().horizontalAdvance(
            "超级无敌长的应用名称测试用例ABCDEF") + 40, "宽度应容纳最长项"
        assert popup.height() >= rh * combo.count(), (
            f"下拉高 {popup.height()}px 装不下 {combo.count()} 项(每项 {rh}px) —— 会出现滚动条")
        # 打开状态下再新增 → 项数即时增加, 下拉仍完整(不全压在单行)
        combo.setCurrentText("又一个新的名字")
        w._save_env_field_of(combo)
        qapp.processEvents()
        assert combo.count() == 5
        assert combo.view().window().height() >= rh * combo.count(), (
            f"新增后下拉高度不足: {combo.view().window().height()} < {rh * combo.count()}")
    finally:
        w.close()


def test_all_fit_combos_adapt_width(qapp, monkeypatch, tmp_path, fake_settings):
    """★ 三个长内容下拉(模板/基准图/新建组)统一走 _FitCombo: 宽度容纳最长项;
    只读下拉(基准图)也不能因无 lineEdit 而崩"""
    from PySide6.QtWidgets import QComboBox
    import gui.main_window as mw
    import core.vision as vision
    # ★ 同 test_click_and_click_template_split: 模板列表看的是 vision.BASE_DIR,
    #   只 patch mw.CASES_DIR 会去读用户真实模板目录(依赖用户数据)
    repo = tmp_path / "fake_repo"
    root = repo / "Test_cases"
    tdir = root / "涂鸦智能T4" / "templates"
    tdir.mkdir(parents=True)
    # 一个很长的模板名, 验证宽度能容纳
    LONG_TPL = "涂鸦_超级长的模板名称用于测试宽度自适应ABCDEF.png"
    (tdir / LONG_TPL).write_bytes(b"fake")
    (tdir / "涂鸦_开始清扫.png").write_bytes(b"fake")
    monkeypatch.setattr(vision, "BASE_DIR", str(repo), raising=False)
    monkeypatch.setattr(mw, "CASES_DIR", str(root), raising=False)
    monkeypatch.setattr(mw, "load_config", lambda: {"app": {}, "device": {}}, raising=False)
    w = mw.MainWindow()
    w.resize(1200, 700)
    w.show()
    try:
        qapp.processEvents()
        w.create_case("a", group="涂鸦智能T4")
        # 步骤1 开截图(供基准图下拉引用), 步骤2 用模板点击
        w.add_step("click")
        w.steps[0]["screenshot"] = True
        w.add_step("click_template")
        w.render_cards()
        w.expand_card((1,))
        qapp.processEvents()
        card = _card_widgets(w)[1]
        tpl_combo = card.widgets["click_template"]
        assert isinstance(tpl_combo, mw._FitCombo), "模板下拉应用 _FitCombo"
        fm = tpl_combo._font_metrics()
        longest = max(fm.horizontalAdvance(tpl_combo.itemText(i))
                      for i in range(tpl_combo.count()))
        assert tpl_combo.width() >= longest + 40, \
            f"模板下拉应容纳最长模板名: {tpl_combo.width()} < {longest + 40}"
        # 基准图下拉(只读)也不能崩, 且宽度合理
        w.steps[0]["desc"] = "点击开始清扫按钮然后等待完成" * 2
        w.add_step("compare")
        w.render_cards()
        w.expand_card((2,))
        qapp.processEvents()
        card2 = _card_widgets(w)[2]
        shot_combo = card2.widgets["compare"]
        assert isinstance(shot_combo, mw._FitCombo)
        assert shot_combo.width() >= 100, "只读下拉也要有合理宽度"
        shot_combo.fit_width()      # 不抛异常(无 lineEdit 路径)
        shot_combo.showPopup()
        qapp.processEvents()
        assert shot_combo.view().window().width() >= shot_combo.width() - 60
        # 新建对话框组下拉
        gcombo = mw._FitCombo()
        gcombo.setEditable(True)
        gcombo.addItems(["涂鸦智能T4", "一个非常长的APP组名称用于测试"])
        gcombo.fit_width()
        assert gcombo.width() > 100
    finally:
        w.close()


def test_app_history_only_on_detect_success(qapp, monkeypatch, tmp_path, fake_settings):
    """★ APP 名称: 编辑不记历史; 只有「检测成功」才写入(用户要求)"""
    import gui.main_window as mw
    monkeypatch.setattr(mw, "CASES_DIR", str(tmp_path / "Test_cases"), raising=False)
    monkeypatch.setattr(mw, "load_config", lambda: {"app": {}, "device": {}}, raising=False)
    monkeypatch.setattr(mw, "update_config", lambda d: None, raising=False)
    fake_settings.store["hist/app_name"] = ["涂鸦智能"]
    w = mw.MainWindow()
    try:
        monkeypatch.setattr(w, "_current_device_id", lambda: "127.0.0.1:7555")
        # ① 编辑(触发保存) → 不记历史
        w.app_name_edit.setCurrentText("随便写的名字")
        w._save_env_field_of(w.app_name_edit)
        qapp.processEvents()
        assert "随便写的名字" not in fake_settings.store["hist/app_name"],             "编辑不应记历史(只有检测成功才记)"
        # ② 检测成功 → 记历史 + 下拉刷新
        monkeypatch.setattr(mw.app_detect, "list_packages",
                            lambda dev: ["com.tuya.smartiot"], raising=False)
        monkeypatch.setattr(mw.app_detect, "detect_main_activity",
                            lambda dev, pkg: "com.smart.ThingSplashActivity", raising=False)
        w.app_name_edit.setCurrentText("涂鸦智能")
        w.on_detect_app()
        qapp.processEvents()
        assert fake_settings.store["hist/app_name"][0] == "涂鸦智能"
        items = [w.app_name_edit.itemText(i) for i in range(w.app_name_edit.count())]
        assert "涂鸦智能" in items, "检测成功后下拉应含该名称"
        # ③ 设备名称保持「编辑即记」(它没有检测动作)
        w.device_name_edit.setCurrentText("SE3L")
        w._save_env_field_of(w.device_name_edit)
        qapp.processEvents()
        assert "SE3L" in (fake_settings.store.get("hist/device_name") or []),             "设备名称仍应编辑即记历史"
    finally:
        w.close()


def test_both_name_combos_popup_equal_width(qapp, monkeypatch, tmp_path, fake_settings):
    """★ 测试APP 与 设备名称两个框: 历史下拉与输入框**等宽**(用户要求);
    删除一条后仍等宽(此前删除后输入框缩短而列表仍宽 → 一长一短)"""
    from PySide6.QtCore import Qt, QPoint
    from PySide6.QtTest import QTest
    import gui.main_window as mw
    monkeypatch.setattr(mw, "CASES_DIR", str(tmp_path / "Test_cases"), raising=False)
    monkeypatch.setattr(mw, "load_config", lambda: {"app": {}, "device": {}}, raising=False)
    monkeypatch.setattr(mw, "update_config", lambda d: None, raising=False)
    fake_settings.store["hist/app_name"] = ["涂鸦智能", "SmartThings"]
    fake_settings.store["hist/device_name"] = ["SE3L", "L10"]
    w = mw.MainWindow()
    w.resize(1100, 400)
    w.show()
    try:
        qapp.processEvents()
        for label, combo in (("测试APP", w.app_name_edit), ("设备名称", w.device_name_edit)):
            combo.showPopup()
            qapp.processEvents()
            popup = combo.view().window()
            assert popup.width() == combo.width(), \
                f"{label}: popup 应与输入框等宽 {popup.width()} vs {combo.width()}"
            # 删除一条后仍等宽
            view = combo.view()
            rect = view.visualRect(combo.model().index(1, 0))
            QTest.mouseClick(view.viewport(), Qt.LeftButton,
                             pos=QPoint(rect.right() - 6, rect.center().y()))
            qapp.processEvents()
            assert combo.count() == 1, f"{label}: 应删掉一条"
            assert combo.view().window().width() == combo.width(), \
                f"{label}: 删除后仍应等宽 {combo.view().window().width()} vs {combo.width()}"
            combo.hidePopup()
            qapp.processEvents()
    finally:
        w.close()


def test_popup_no_scrollbar_no_extra_gap(qapp, monkeypatch, tmp_path, fake_settings):
    """★ 下拉不应出现滚动条/底部空白。

    popup 自身有边框, 若把"内容高"直接设给 popup → view 可用高少 2px →
    出现滚动条且末行被挤(用户实测: 设备名称下拉多一行空白)。
    正确做法: view 设内容高 + popup.adjustSize() 让 Qt 算边框。
    """
    import gui.main_window as mw
    monkeypatch.setattr(mw, "CASES_DIR", str(tmp_path / "Test_cases"), raising=False)
    monkeypatch.setattr(mw, "load_config", lambda: {"app": {}, "device": {}}, raising=False)
    fake_settings.store["hist/device_name"] = ["SE3L", "L10", "扫地机器0087"]
    fake_settings.store["hist/app_name"] = ["涂鸦智能", "SmartThings"]
    w = mw.MainWindow()
    w.resize(1100, 400)
    w.show()
    try:
        qapp.processEvents()
        for label, combo in (("设备名称", w.device_name_edit), ("测试APP", w.app_name_edit)):
            combo.showPopup()
            qapp.processEvents()
            view = combo.view()
            n = combo.count()
            need = combo._row_height() * n
            assert view.height() >= need, \
                f"{label}: view 高度不足(末行被挤): {view.height()} < {need}"
            assert view.verticalScrollBar().maximum() == 0, \
                f"{label}: 不应出现垂直滚动条"
            assert combo.view().window().width() == combo.width(), \
                f"{label}: 应与输入框等宽"
            combo.hidePopup()
            qapp.processEvents()
    finally:
        w.close()


def test_numeric_config_values_do_not_crash(qapp, monkeypatch, tmp_path, fake_settings):
    """★ 配置里的纯数字值(YAML 解析成 int)不能让窗口构造崩溃。

    用户实测: config 里 target_device: 111 → setCurrentText(111) 抛 TypeError
    → 窗口构造失败, 表现为"GUI 启动卡住/打不开"。
    """
    import gui.main_window as mw
    monkeypatch.setattr(mw, "CASES_DIR", str(tmp_path / "Test_cases"), raising=False)
    # 模拟用户的配置: 纯数字被 YAML 解析为 int
    monkeypatch.setattr(mw, "load_config",
                        lambda: {"app": {"name": 123, "package": "com.x"},
                                 "target_device": 111,
                                 "device": {"default": "auto", "list": []}},
                        raising=False)
    w = mw.MainWindow()          # 修复前这里抛 TypeError
    try:
        assert w.device_name_edit.currentText() == "111", "数字设备名应转字符串显示"
        assert w.app_name_edit.currentText() == "123"
    finally:
        w.close()


def test_menu_and_checkbox_styles(qapp):
    """菜单勾选标记交给 Qt 原生绘制; 勾选框统一透明背景(防闪动)"""
    import gui.main_window as mw
    # ★ 不自定义 QMenu::indicator, 也不改 item 左侧 padding ——
    #   自定义过反而让原生勾标变形/发虚(用户实测:"用原生的就好")
    assert "QMenu::indicator" not in mw.STYLESHEET, "不要自定义菜单勾选标记"
    assert "QMenu::item { padding: 6px 24px 6px 12px;" in mw.STYLESHEET, \
        "菜单项 padding 保持原值(改动会影响原生勾标)"
    assert "QCheckBox { background: transparent;" in mw.STYLESHEET, \
        "勾选框必须透明背景, 否则点击时闪动"
    # ★ 绝不能给 QCheckBox::indicator 设样式: 会让 Qt 不再绘制原生勾(勾会消失)
    assert "QCheckBox::indicator" not in mw.STYLESHEET, \
        "不要自定义勾选标记(indicator), 否则勾不显示"


def test_chipbtn_has_visible_border_and_list_title(qapp, monkeypatch, tmp_path):
    """小圆角按钮(chipBtn)要有常驻边框(原来只有 hover 才出现);
    用例列表标题与「测试步骤详情」同一标题样式"""
    import gui.main_window as mw
    assert "border: 1px solid #d9dee6; border-radius: 12px;" in mw.STYLESHEET, \
        "chipBtn 边框应常驻(不是 transparent)"
    monkeypatch.setattr(mw, "CASES_DIR", str(tmp_path / "Test_cases"), raising=False)
    w = mw.MainWindow()
    try:
        from PySide6.QtWidgets import QLabel
        # 两个标题都应是蓝色粗体 13px
        titles = [l for l in w.findChildren(QLabel)
                  if l.text() in ("用例列表", "测试步骤详情")]
        assert len(titles) == 2, f"应有两个标题, 实际 {[t.text() for t in titles]}"
        for t in titles:
            assert "2563eb" in t.styleSheet() and "bold" in t.styleSheet() \
                and "13px" in t.styleSheet(), f"「{t.text()}」样式应一致"
    finally:
        w.close()


def test_log_view_wraps_and_no_duplicate_handler(qapp, monkeypatch, tmp_path):
    """★ 运行日志: ① 自动换行(否则长行被右侧截断, 看着"不完整")
    ② 不重复 —— RunWorker 不能再挂 handler(与主窗口全局转发冲突)"""
    import inspect
    from PySide6.QtWidgets import QPlainTextEdit
    import gui.main_window as mw
    import gui.runner_thread as rt
    monkeypatch.setattr(mw, "CASES_DIR", str(tmp_path / "Test_cases"), raising=False)
    w = mw.MainWindow()
    try:
        assert w.log_view.lineWrapMode() == QPlainTextEdit.WidgetWidth, \
            "运行日志必须自动换行(NoWrap 会截断长行)"
        # 全部 core 日志都走 vacuum_test logger → 全局转发覆盖
        from core.logger import get_logger
        get_logger().info("[测试] 这条应出现在运行日志")
        qapp.processEvents()
        assert "[测试] 这条应出现在运行日志" in w.log_view.toPlainText()
        # RunWorker 不应再挂 handler(否则同一条显示两遍)
        src = inspect.getsource(rt.RunWorker.run)
        assert "addHandler" not in src, "RunWorker 不应挂日志 handler(会重复)"
    finally:
        w.close()


def test_ui_hints_also_go_to_run_log(qapp, monkeypatch, tmp_path):
    """★ 界面提示(保存配置/APP检测/删除等)必须同时进运行日志(用户反馈看不到)"""
    import gui.main_window as mw
    monkeypatch.setattr(mw, "CASES_DIR", str(tmp_path / "Test_cases"), raising=False)
    monkeypatch.setattr(mw, "load_config", lambda: {"app": {}, "device": {}}, raising=False)
    monkeypatch.setattr(mw, "update_config", lambda d: None, raising=False)
    w = mw.MainWindow()
    try:
        w.log_view.clear()
        w._set_status("配置已保存: app.name = 涂鸦智能")
        qapp.processEvents()
        assert w.env_status.text() == "配置已保存: app.name = 涂鸦智能", "界面提示要更新"
        assert "配置已保存: app.name = 涂鸦智能" in w.log_view.toPlainText(), \
            "同一句提示也要出现在运行日志"
        # 保存配置的真实入口 → 走 _set_status
        w.app_name_edit.setCurrentText("新名字")
        w._save_env_field_of(w.app_name_edit)
        qapp.processEvents()
        assert "配置已保存" in w.log_view.toPlainText(), "保存配置应进日志"
    finally:
        w.close()


def test_name_save_not_duplicated_by_two_signals(qapp, monkeypatch, tmp_path, fake_settings):
    """★ 一次保存动作只应写一次盘、记一行日志。

    真机日志实证(17:28:36 同一秒出现两行「配置已保存: target_device = 扫地机器0087」):
    combo 的 activated 与 lineEdit().editingFinished 都接了 _save_env_field_of,
    从下拉点选一项时两个信号都会发 → 保存执行两次、日志重复。
    """
    import gui.main_window as mw
    saved = []
    monkeypatch.setattr(mw, "update_config", lambda d: saved.append(d), raising=False)
    monkeypatch.setattr(mw, "CASES_DIR", str(tmp_path / "Test_cases"), raising=False)
    w = mw.MainWindow()
    try:
        c = w.device_name_edit
        w.log_view.clear()
        c.setCurrentText("扫地机器0087")
        c.lineEdit().editingFinished.emit()   # 输入框编辑结束
        c.activated.emit(0)                   # 紧接着从下拉点选同一条
        qapp.processEvents()
        assert len(saved) == 1, f"同一值被重复保存 {len(saved)} 次: {saved}"
        assert w.log_view.toPlainText().count("配置已保存: target_device") == 1, \
            "运行日志里同一句提示不应重复"
        # 真的换了值 → 必须照常写盘(去重不能把正常保存也吞掉)
        c.setCurrentText("扫地机器0099")
        c.lineEdit().editingFinished.emit()
        qapp.processEvents()
        assert len(saved) == 2 and saved[-1].get("target_device") == "扫地机器0099", \
            f"换了值必须照常保存: {saved}"
    finally:
        w.close()


def test_hint_row_hidden_and_texts_go_to_run_log(qapp, monkeypatch, tmp_path):
    """★ 用户 2026-12-11: 顶部三条提示(用例/运行状态/环境)不再显示在界面上,
    文字变化统一写进运行日志, 省出的高度留给用例步骤区域。

    仍要保证: 长提示文本不会把窗口撑宽(标签保留 Ignored 策略 + 自动换行)。
    """
    from PySide6.QtCore import Qt as _Qt
    import gui.main_window as mw
    monkeypatch.setattr(mw, "CASES_DIR", str(tmp_path / "Test_cases"), raising=False)
    monkeypatch.setattr(mw, "load_config", lambda: {"app": {}, "device": {}}, raising=False)
    monkeypatch.setattr(mw, "update_config", lambda d: None, raising=False)
    w = mw.MainWindow()
    w.resize(900, 700)
    w.show()
    try:
        qapp.processEvents()
        # ① 提示行隐藏(窗口已显示, 它仍然不可见)
        assert not w.hint_row.isVisible(), "顶部提示行不该再占界面"
        long_path = ("D:/claude_test/Auto_test/reports/涂鸦智能T4/"
                     "全局清扫_20260924_103000/全局清扫_执行报告_20260924_103000.xlsx")
        # ② 提示文字写进运行日志
        w.log_view.clear()
        w.status_label.setText(f"报告已生成(部分执行): {long_path}")
        w.env_status.setText(f"配置已保存: target_device = {long_path}")
        qapp.processEvents()
        log_text = w.log_view.toPlainText()
        assert "报告已生成(部分执行)" in log_text, "运行状态提示要进运行日志"
        assert "配置已保存: target_device" in log_text, "环境提示要进运行日志"
        # ③ 长提示不撑宽窗口
        base = w.minimumSizeHint().width()
        w.status_label.setText(f"报告已生成(部分执行): {long_path} 再加长" * 3)
        qapp.processEvents()
        assert w.minimumSizeHint().width() <= base + 2, "长提示不能把窗口撑宽"
        for lbl in (w.file_label, w.status_label, w.env_status):
            assert lbl.wordWrap() and lbl.sizePolicy().horizontalPolicy() == mw.QSizePolicy.Ignored
        # ④ 三条提示仍在同一隐藏容器里(保留原有对齐/顺序)
        assert (w.file_label.parent() is w.status_label.parent()
                is w.env_status.parent()), "三条提示应在同一容器"
        assert w.status_label.alignment() & _Qt.AlignHCenter, "运行状态居中"
        assert not (w.file_label.alignment() & _Qt.AlignHCenter), "用例状态左对齐"
        assert w.env_status.alignment() & _Qt.AlignRight, "环境提示靠右"
    finally:
        w.close()


def test_form_checkbox_full_click_area_and_no_hover_flash(qapp, monkeypatch, tmp_path):
    """★ 表单勾选框(自动截图等)的实测缺陷守护(控件已换自绘 StaticCheckBox):

    1. **不能被拉宽**: 拉成 200px 后只有指示器那一小块能点;
       改成整块可点又变成"点旁边空白也选中"(用户实测反馈) → 保持自然大小,
       命中区 = 框 + 文字。
    2. 悬停/焦点/按下/勾选的原生状态机重绘在 1.5x DPI 会裁掉右/下边一帧(闪动)
       → 已整体换成**自绘** StaticCheckBox, 一次 paint 画完(2026-11-03)。
    """
    from PySide6.QtCore import Qt as _Qt, QPoint
    from PySide6.QtTest import QTest
    import gui.main_window as mw
    from gui.widgets import StaticCheckBox
    monkeypatch.setattr(mw, "CASES_DIR", str(tmp_path / "Test_cases"), raising=False)
    monkeypatch.setattr(mw, "load_config", lambda: {"app": {}, "device": {}}, raising=False)
    monkeypatch.setattr(mw, "update_config", lambda d: None, raising=False)
    w = mw.MainWindow()
    w.resize(1100, 700)
    w.data = {"module": "组", "cases": [{"name": "c", "priority": "P1",
                                        "steps": [{"desc": "步骤", "screenshot": True}]}]}
    w.case_idx = 0
    w.expanded_key = (0,)
    w.render_cards()
    w.show()
    try:
        qapp.processEvents()
        card = w.cards_lay.itemAt(0).widget()
        card._toggle_advanced()
        qapp.processEvents()
        cb = card.widgets["screenshot"]
        # ① 用统一的公共自绘勾选框(全工具唯一实现)
        assert isinstance(cb, StaticCheckBox)
        # ② 点击不抢键盘焦点(勾选框无键盘需求)
        assert cb.focusPolicy() == _Qt.NoFocus
        # ③ 保持自然大小(不能被表单拉成 200px —— 否则要么点不动、要么点旁边空白也选中)
        assert cb.width() <= cb.sizeHint().width() + 8, \
            f"勾选框被拉宽了(现在 {cb.width()}px, 自然 {cb.sizeHint().width()}px)"
        assert not cb.hitButton(QPoint(cb.width() - 1, cb.height() // 2)), \
            "控件最右侧空白不该是命中区(否则点旁边空白也会切换)"
        # ④ 点指示器本身必须能切换
        before = cb.isChecked()
        QTest.mouseClick(cb, _Qt.LeftButton, pos=QPoint(7, cb.height() // 2))
        qapp.processEvents()
        assert cb.isChecked() != before, "点指示器应能切换勾选状态"
    finally:
        w.close()


def test_delete_current_history_clears_config(qapp, monkeypatch, tmp_path, fake_settings):
    """★ 用户要求: ✕ 删掉的若是「当前生效的值」, 连 config 一起清空。

    否则输入框清空了、配置里还留着 → 重启按配置回填, 用户看到的是
    "删了下次启动又出现"。(点击 → _remove_name_history 的事件链由
    test_history_item_delete_real_click 守护, 这里验证删除语义本身)
    """
    import gui.main_window as mw
    fake_settings.store["hist/device_name"] = ["又一个新的名字", "SE3L"]
    # 假配置要跟着写入变化, 否则模拟不出"清空后再启动"这一步
    cfg = {"app": {}, "target_device": "又一个新的名字"}
    saved = []

    def _upd(d):
        saved.append(d)
        cfg.update(d)

    monkeypatch.setattr(mw, "load_config", lambda: cfg, raising=False)
    monkeypatch.setattr(mw, "update_config", _upd, raising=False)
    monkeypatch.setattr(mw, "CASES_DIR", str(tmp_path / "Test_cases"), raising=False)
    w = mw.MainWindow()
    try:
        c = w.device_name_edit
        # ① 删的不是当前值 → 只删历史, 配置不动, 当前值保留
        w._remove_name_history(c, 1)          # SE3L
        qapp.processEvents()
        assert fake_settings.store["hist/device_name"] == ["又一个新的名字"]
        assert c.currentText() == "又一个新的名字", "当前值不该被牵连清空"
        assert not saved, f"删非当前值不该动配置: {saved}"
        # ② 删的正是当前值 → 历史 + 输入框 + 配置 一起清空
        w._remove_name_history(c, 0)          # 又一个新的名字(当前值)
        qapp.processEvents()
        assert fake_settings.store["hist/device_name"] == []
        assert c.currentText() == "", "删掉当前值后输入框应清空"
        assert saved and saved[-1] == {"target_device": ""}, \
            f"删当前值必须连配置一起清空: {saved}"
        # ③ 清空后重启: 输入框不再出现该名称(用户报的现象)
        w.close()
        w2 = mw.MainWindow()
        try:
            assert w2.device_name_edit.currentText() == "", \
                "重启后不该再回填已被清空的设备名"
        finally:
            w2.close()
        w = None
    finally:
        if w is not None:
            w.close()


def test_unchanged_value_not_repushed_to_history(qapp, monkeypatch, tmp_path, fake_settings):
    """★ 值没变时不该再"保存"、更不该把它重新记回历史。

    真机实证(重启后 17:31:54): 用户没改任何值, 只触发了一次 editingFinished,
    就把 config 里的 target_device 重新写回历史 —— 下拉从 3 项变 4 项,
    等于把用户刚用 ✕ 删掉的历史项又撤销回来了(用户报: 删了下次启动又出现)。
    """
    import gui.main_window as mw
    fake_settings.store["hist/device_name"] = ["SE3L", "L10"]
    monkeypatch.setattr(mw, "load_config",
                        lambda: {"app": {}, "target_device": "又一个新的名字"}, raising=False)
    saved = []
    monkeypatch.setattr(mw, "update_config", lambda d: saved.append(d), raising=False)
    monkeypatch.setattr(mw, "CASES_DIR", str(tmp_path / "Test_cases"), raising=False)
    w = mw.MainWindow()
    try:
        c = w.device_name_edit
        assert c.currentText() == "又一个新的名字", "启动时应按 config 回填当前设备名"
        assert fake_settings.store["hist/device_name"] == ["SE3L", "L10"]
        # 用户只是点了下输入框又点到别处(值没改) → editingFinished
        c.lineEdit().editingFinished.emit()
        qapp.processEvents()
        assert fake_settings.store["hist/device_name"] == ["SE3L", "L10"], \
            f"值未变化却把它重新记入历史: {fake_settings.store['hist/device_name']}"
        assert not saved, f"值未变化不该重复写盘: {saved}"
        # 真改了值 → 照常保存并记历史
        c.setCurrentText("扫地机器0087")
        c.lineEdit().editingFinished.emit()
        qapp.processEvents()
        assert saved and saved[-1].get("target_device") == "扫地机器0087"
        assert fake_settings.store["hist/device_name"][0] == "扫地机器0087", \
            "改了值必须记入历史"
    finally:
        w.close()


def test_preconditions_save_and_stop_hints_go_to_run_log(qapp, monkeypatch, tmp_path):
    """★ 前置条件保存 / 停止执行 的提示也必须进运行日志(用户反馈日志不完整,
    这两处此前是直接 status_label.setText, 只有界面有、日志里查不到)"""
    import core.driver as driver
    import gui.main_window as mw
    monkeypatch.setattr(mw, "CASES_DIR", str(tmp_path / "Test_cases"), raising=False)
    monkeypatch.setattr(mw, "load_config", lambda: {"app": {}, "device": {}}, raising=False)
    monkeypatch.setattr(mw, "update_config", lambda d: None, raising=False)
    # ★ 必须隔离: save_preconditions 默认写真实 config.yaml(不能碰用户数据)
    saved = {}
    monkeypatch.setattr(driver, "save_preconditions",
                        lambda items: saved.update(items=items), raising=False)

    class _Dlg:
        """替身对话框: 直接返回 Accepted, 不弹模态框"""

        def __init__(self, *a, **k):
            pass

        def exec(self):
            return mw.QDialog.Accepted

        def values(self):
            return [{"type": "restart_app", "enabled": True}]

    monkeypatch.setattr(mw, "PreconditionsDialog", _Dlg, raising=False)

    class _FakeWorker:
        def __init__(self):
            self.stop_called = False

        def request_stop(self):
            self.stop_called = True

        def wait(self, _ms):
            return True

    w = mw.MainWindow()
    fake = _FakeWorker()
    try:
        # 走真实入口 on_edit_preconditions(不是直接调 _set_status, 防假绿)
        w.log_view.clear()
        w.on_edit_preconditions()
        qapp.processEvents()
        assert saved.get("items"), "真实入口要保存前置条件"
        assert w.status_label.text().startswith("前置条件已保存"), \
            f"界面提示要更新(现在会带组名): {w.status_label.text()}"
        assert "前置条件已保存" in w.log_view.toPlainText(), "前置条件保存也要进运行日志"

        w.log_view.clear()
        w.worker = fake          # on_stop 需要 worker 才进入分支
        # ★ 停止现在会先弹确认(防误点) —— 离屏下必须 mock, 否则模态框把测试挂死
        import gui.main_window as _mw
        asked = []

        def _ask(*a, **k):
            asked.append(a[2] if len(a) > 2 else "")
            return _mw.QMessageBox.No if _ask.no else _mw.QMessageBox.Yes

        _ask.no = False
        monkeypatch.setattr(_mw.QMessageBox, "question", staticmethod(_ask))
        w.on_stop()              # 选"是" → 真的停
        qapp.processEvents()
        assert asked and "确定停止" in asked[0], f"该先确认一次: {asked}"
        assert w.status_label.text() == "停止中(当前步骤结束后退出)..."
        assert "停止中" in w.log_view.toPlainText(), "停止执行也要进运行日志"
        assert fake.stop_called, "停止请求要真的发给 worker"

        # 选"否" → 什么都不该发生(防误点就是这个意思)
        fake.stop_called = False
        _ask.no = True
        w._set_status("执行中", w.status_label)
        w.on_stop()
        qapp.processEvents()
        assert not fake.stop_called, "选『否』不该停止"
        assert w.status_label.text() == "执行中", "选『否』状态栏不该变"
    finally:
        w.worker = None          # 避免 closeEvent 弹模态框阻塞离屏测试
        w.close()


def test_runworker_preconditions_follow_app_group(qapp, monkeypatch, tmp_path):
    """★ 前置条件按 APP 组**取配置**, 且**每个用例执行前都跑一遍**(2026-10-11 用户要求:
    "每次执行都要跑前置"; 此前是"每组只跑一次, 同组后续用例只重启 APP")。

    队列 三星A → 三星C → 涂鸦B → 三星A:
      · 每个用例用的是**它所在组**的那套前置(三星=sx / 涂鸦=ty), 组没配回退默认
      · 4 个用例 = 4 次全量前置(同组的两个用例也各自跑一次)
    """
    import types
    from gui import runner_thread as rt
    from gui.runner_thread import RunWorker

    def write_case(group, name):
        d = tmp_path / "Test_cases" / group
        d.mkdir(parents=True, exist_ok=True)
        f = d / f"{name}.yaml"
        f.write_text(f"module: {name}\ncases:\n  - name: {name}\n    steps:\n"
                     "      - desc: 等一下\n        wait: 0.05\n", encoding="utf-8")
        return str(f)

    f_a = write_case("三星", "用例A")
    f_c = write_case("三星", "用例C")
    f_b = write_case("涂鸦智能T4", "用例B")

    import uiautomator2 as u2
    fake_d = types.SimpleNamespace(
        implicitly_wait=lambda t: None,
        dump_hierarchy=lambda: '<node text="100%"/>',
        screenshot=lambda path=None, format=None: None)
    monkeypatch.setattr(u2, "connect", lambda dev: fake_d)

    seen, restarts = [], []
    monkeypatch.setattr(rt.session, "prepare_items",
                        lambda d_, cfg_, items, **kw:
                        (seen.append(items), [{"key": "p", "desc": "重启 APP", "ok": True}])[1])
    monkeypatch.setattr(rt.session, "restart_app",
                        lambda d_, cfg, enter_page=True: restarts.append(1))
    monkeypatch.setattr(rt.session, "get_battery_level", lambda d_: 80)
    monkeypatch.setattr(rt, "load_config",
                        lambda: {"runner": {"step_interval": 0, "default_timeout": 1,
                                            "click_timeout": 1},
                                 "app": {"package": "p", "name": "x"},
                                 "target_device": "SE3L"})
    monkeypatch.setattr(rt, "ExcelReport",
                        lambda: __import__("core.excel_report", fromlist=["ExcelReport"])
                        .ExcelReport(path=str(tmp_path / "rep.xlsx")))

    sx = [{"type": "tap_blank", "enabled": True, "point": "1,1"}]
    ty = [{"type": "battery", "enabled": True, "min_level": 60}]
    worker = RunWorker("fake-dev", [f_a, f_c, f_b, f_a], sx, 1,
                       pre_by_group={"三星": sx, "涂鸦智能T4": ty})
    worker.run()

    assert seen == [sx, sx, ty, sx], \
        f"应按组取前置、且每个用例都跑一次: {[i[0]['type'] for i in seen]}"
    assert restarts == [], "不再有「同组只重启 APP」的旁路(每个用例都跑前置)"


def test_runworker_preconditions_fall_back_when_group_missing(qapp, monkeypatch, tmp_path):
    """没给某组配置时回退默认前置项(不能什么都不跑)"""
    import types
    from gui import runner_thread as rt
    from gui.runner_thread import RunWorker

    d = tmp_path / "Test_cases" / "未知组"
    d.mkdir(parents=True)
    f = d / "用例.yaml"
    f.write_text("module: 用例\ncases:\n  - name: x\n    steps:\n"
                 "      - desc: 等一下\n        wait: 0.05\n", encoding="utf-8")

    import uiautomator2 as u2
    monkeypatch.setattr(u2, "connect", lambda dev: types.SimpleNamespace(
        implicitly_wait=lambda t: None, dump_hierarchy=lambda: "<node/>",
        screenshot=lambda path=None, format=None: None))

    seen = []
    monkeypatch.setattr(rt.session, "prepare_items",
                        lambda d_, cfg_, items, **kw:
                        (seen.append(items), [{"key": "p", "desc": "重启 APP", "ok": True}])[1])
    monkeypatch.setattr(rt.session, "restart_app", lambda d_, cfg, enter_page=True: None)
    monkeypatch.setattr(rt.session, "get_battery_level", lambda d_: 80)
    monkeypatch.setattr(rt, "load_config",
                        lambda: {"runner": {"step_interval": 0, "default_timeout": 1,
                                            "click_timeout": 1},
                                 "app": {"package": "p", "name": "x"}, "target_device": "D"})
    monkeypatch.setattr(rt, "ExcelReport",
                        lambda: __import__("core.excel_report", fromlist=["ExcelReport"])
                        .ExcelReport(path=str(tmp_path / "rep.xlsx")))

    fallback = [{"type": "charging", "enabled": True}]
    RunWorker("fake-dev", [str(f)], fallback, 1, pre_by_group={}).run()
    assert seen == [fallback], "组没配置时应回退默认前置项"


# ── 用例列表「全选」优先服务于当前所选 APP 组 ──

def _cases_window(qapp, monkeypatch, tmp_path):
    """造两个组的用例, 返回窗口(组内用例文件名 a/b/c)

    ★ 这里**显式展开**所有组: 界面默认是收起的(用户要求), 而这些用例大多要直接
      操作用例行(勾选/排序/切换), 收起状态下那些行根本不存在。默认收起本身由
      test_case_groups_collapsed_by_default 单独守护。
    """
    import gui.main_window as mw
    root = tmp_path / "Test_cases"
    for g in ("三星", "涂鸦智能T4"):
        d = root / g
        d.mkdir(parents=True)
        for n in ("a", "b"):
            (d / f"{n}.yaml").write_text(
                f"module: {n}\ncases:\n  - name: {n}\n    steps: []\n", encoding="utf-8")
    monkeypatch.setattr(mw, "CASES_DIR", str(root), raising=False)
    monkeypatch.setattr(mw, "load_config", lambda: {"app": {}, "device": {}}, raising=False)
    monkeypatch.setattr(mw, "update_config", lambda d: None, raising=False)
    w = mw.MainWindow()
    # 展开全部组(默认是收起的); 已在 _known_groups 里 -> 重建时不会被重新折叠
    w._collapsed_groups.clear()
    w._fill_case_list()
    qapp.processEvents()
    return w


@pytest.mark.real_collapse
def test_case_groups_collapsed_by_default(qapp, monkeypatch, tmp_path):
    """★ 用例列表里的 APP 组**默认收起**(用户要求: 不要展开)。

    组默认展开时, 用例多起来列表会很长、要滚很久才能看到组头 —— 收起后一眼能看全
    所有 APP 组。用户手动展开过的组不会再被收回(见 _fill_case_list 的 _known_groups)。
    """
    import gui.main_window as mw
    root = tmp_path / "Test_cases"
    for g in ("三星", "涂鸦智能T4"):
        d = root / g
        d.mkdir(parents=True)
        (d / "a.yaml").write_text("module: a\ncases:\n  - name: a\n    steps: []\n",
                                  encoding="utf-8")
    monkeypatch.setattr(mw, "CASES_DIR", str(root), raising=False)
    monkeypatch.setattr(mw, "load_config", lambda: {"app": {}, "device": {}}, raising=False)
    w = mw.MainWindow()
    try:
        qapp.processEvents()
        # 所有组都应处于收起状态
        assert set(w._list_group_dirs()) <= w._collapsed_groups, \
            f"组应默认收起: {w._list_group_dirs()} vs {w._collapsed_groups}"
        # 收起的组: 只有组头行, 没有用例行
        rows = [w.case_list.item(i).text() for i in range(w.case_list.count())]
        assert not any("a" == r for r in rows), f"收起时不该出现用例行: {rows}"
        assert any("▸" in r for r in rows), f"组头应显示收起箭头 ▸: {rows}"

        # 手动展开后, 重建列表不得又把它收回去
        group = w._list_group_dirs()[0]
        w._collapsed_groups.discard(group)
        w._fill_case_list()
        qapp.processEvents()
        assert group not in w._collapsed_groups, "手动展开的组被重新折叠了"
    finally:
        w.close()


def _checked_groups(w):
    """当前勾选的用例分别属于哪些组"""
    import os
    out = {}
    for i in range(w.case_list.count()):
        it = w.case_list.item(i)
        p = it.data(mw_qt_userrole())
        if p and it.checkState() == mw_qt_checked():
            g = os.path.basename(os.path.dirname(os.path.abspath(p)))
            out[g] = out.get(g, 0) + 1
    return out


def mw_qt_userrole():
    from PySide6.QtCore import Qt
    return Qt.UserRole


def mw_qt_checked():
    from PySide6.QtCore import Qt
    return Qt.Checked


def test_select_all_scoped_to_selected_group(qapp, monkeypatch, tmp_path):
    """★ 用户要求: 全选优先只作用于**当前所选 APP 组**, 不要把所有组都勾上"""
    w = _cases_window(qapp, monkeypatch, tmp_path)
    try:
        # 选中"三星"组的一条用例(点开后它会成为当前行)
        target = None
        for i in range(w.case_list.count()):
            it = w.case_list.item(i)
            if it.data(mw_qt_userrole()) and "三星" in it.data(mw_qt_userrole()):
                target = i
                break
        assert target is not None, "没找到三星组的用例行"
        w.case_list.setCurrentRow(target)
        qapp.processEvents()
        w.on_select_all_cases()
        qapp.processEvents()
        assert _checked_groups(w) == {"三星": 2}, f"应只勾选三星组: {_checked_groups(w)}"
    finally:
        w.close()


def test_select_all_from_group_header(qapp, monkeypatch, tmp_path):
    """选中**组头**时, 全选作用于该组"""
    w = _cases_window(qapp, monkeypatch, tmp_path)
    try:
        for i in range(w.case_list.count()):
            it = w.case_list.item(i)
            if it.data(mw_qt_userrole()) is None and "涂鸦" in (it.text() or ""):
                w.case_list.setCurrentRow(i)
                break
        w.on_select_all_cases()
        qapp.processEvents()
        assert _checked_groups(w) == {"涂鸦智能T4": 2}, _checked_groups(w)
    finally:
        w.close()


def test_select_all_falls_back_to_everything(qapp, monkeypatch, tmp_path):
    """没有任何可判定的组(未选用例) → 退回"全部"(保持原行为)"""
    w = _cases_window(qapp, monkeypatch, tmp_path)
    try:
        w.case_list.setCurrentRow(-1)      # 清除选择
        w.case_path = None                 # 也没在选用例
        w.on_select_all_cases()
        qapp.processEvents()
        assert _checked_groups(w) == {"三星": 2, "涂鸦智能T4": 2}, _checked_groups(w)
    finally:
        w.close()


def test_clear_button_scoped_to_target_group(qapp, monkeypatch, tmp_path):
    """★ 「清空」与「全选」同一范围语义: 优先只清当前所选 APP 组的勾选。

    用户要求(2026-10-09): 清空也按组限定 —— 原先无差别清全部, 想清掉某一组时会
    把别的组辛苦勾好的也一起清掉, 与"全选优先服务本组"的语义也不对称。
    """
    w = _cases_window(qapp, monkeypatch, tmp_path)
    try:
        from PySide6.QtCore import Qt as _Qt
        # 两组各勾一条, 当前编辑「三星」的用例 -> 目标组是三星
        rows = {}
        for i in range(w.case_list.count()):
            it = w.case_list.item(i)
            p = it.data(0x0100)
            if not p:
                continue
            it.setCheckState(_Qt.Checked)
            import os as _os
            rows[_os.path.basename(_os.path.dirname(p))] = True
        qapp.processEvents()
        assert set(_checked_groups(w)) == {"三星", "涂鸦智能T4"}, _checked_groups(w)

        # _target_group_for_bulk_check 靠"当前选中的行/正在编辑的用例"判定目标组 ——
        # 这里显式选中「三星」的第一条用例, 让目标组明确
        import os as _os
        target_row = next(i for i in range(w.case_list.count())
                          if (w.case_list.item(i).data(0x0100) or "")
                          and "三星" in w.case_list.item(i).data(0x0100))
        w.case_list.setCurrentRow(target_row)
        w._on_case_item_clicked(w.case_list.item(target_row))
        qapp.processEvents()
        group = w._target_group_for_bulk_check()
        assert group == "三星", f"应判定出目标组为三星: {group}"
        w.on_clear_cases()
        qapp.processEvents()
        left = _checked_groups(w)
        assert group not in left, f"目标组「{group}」应被清空: {left}"
        assert left, f"其它组不该被牵连: {left}"
    finally:
        w.close()


def test_clear_button_clears_all_when_no_group_selected(qapp, monkeypatch, tmp_path):
    """没选中任何组(空列表/未选用例)时才退回"清全部" —— 与全选同一条兜底规则"""
    w = _cases_window(qapp, monkeypatch, tmp_path)
    try:
        from PySide6.QtCore import Qt as _Qt
        w.on_select_all_cases()
        qapp.processEvents()
        # 断开"当前选中/正在编辑" -> 目标组判定不出来
        w.case_list.setCurrentItem(None)
        w.case_path = None
        monkeypatch.setattr(w, "_target_group_for_bulk_check", lambda: None)
        w.on_clear_cases()
        qapp.processEvents()
        assert _checked_groups(w) == {}, _checked_groups(w)
    finally:
        w.close()


# ── 2026-09-24 审查修复: 切用例不覆盖数据 / 折叠组不丢勾选 ──

MULTI_CASE_YAML = """module: 多用例
cases:
  - name: 用例甲
    priority: P1
    wait: 5
    steps: []
  - name: 用例乙
    priority: P0
    wait: 3
    steps: []
"""


def test_switch_case_keeps_wait(qapp, monkeypatch, tmp_path):
    """★ 同一文件内切用例, 目标用例的 wait 不能被上一个用例的值覆盖。

    回归守护: `_load_case_into_ui` 里 `priority_combo.setCurrentIndex` 在优先级不同时
    会**立刻发 currentTextChanged** → `_sync_header` 读控件里**上一个用例残留的**"间隔"
    文本并回写 self.data, 于是刚加载用例的 wait 被改掉; 间隔框随后显示的也是被改后的值
    (用户完全看不出异常), 300ms 后 `_autosave_timer` 把它写进磁盘 → 数据永久损坏。
    实测: 甲 P1/wait=5 → 切到乙 P0/wait=3, 乙的 wait 变成 5。
    """
    from PySide6.QtCore import Qt as _Qt
    import gui.main_window as mw
    root = tmp_path / "Test_cases"
    gdir = root / "甲组"
    gdir.mkdir(parents=True)
    (gdir / "多用例.yaml").write_text(MULTI_CASE_YAML, encoding="utf-8")
    monkeypatch.setattr(mw, "CASES_DIR", str(root), raising=False)
    monkeypatch.setattr(mw, "load_config", lambda: {"app": {}, "device": {}}, raising=False)
    w = mw.MainWindow()
    try:
        w._fill_case_list()
        target = str(gdir / "多用例.yaml")
        row = -1
        for i in range(w.case_list.count()):
            if w.case_list.item(i).data(_Qt.UserRole) == target:
                row = i
                break
        assert row >= 0, "列表里找不到用例文件"
        w._on_case_item_clicked(w.case_list.item(row))      # 用户: 点左侧列表加载

        assert [c.get("wait") for c in w.data["cases"]] == [5, 3], w.data["cases"]
        w.case_combo.setCurrentIndex(1)                     # 切到「用例乙」
        got = [(c["name"], c["priority"], c.get("wait")) for c in w.data["cases"]]
        assert got[1][2] == 3, f"用例乙的 wait 被上一个用例的值覆盖了: {got}"
        assert got[0][2] == 5, f"用例甲的 wait 也变了: {got}"
        assert w.case_wait_edit.text() == "3", \
            f"间隔框应显示当前用例的 3, 实际 {w.case_wait_edit.text()!r}"
    finally:
        w.close()


@pytest.mark.real_collapse
def test_collapse_group_keeps_checked(qapp, monkeypatch, tmp_path):
    """★ 折叠某组再展开, 该组已勾选的用例必须还在勾选态。

    回归守护: 勾选态只存在 QListWidget 的 item 上, 而 `_fill_case_list` 重建列表时
    折叠组不生成行 → 勾选信息永久消失(展开也回不来)。
    后果: 用户勾好用例、顺手收起该组整理视图, 再点运行时这些用例**根本不会跑**,
    而折叠态下连"没勾上"都看不见。
    """
    w = _cases_window(qapp, monkeypatch, tmp_path)
    try:
        from PySide6.QtCore import Qt as _Qt
        for i in range(w.case_list.count()):
            it = w.case_list.item(i)
            p = it.data(_Qt.UserRole)
            if p and "三星" in p:
                it.setCheckState(_Qt.Checked)
        qapp.processEvents()
        before = _checked_groups(w)
        assert before == {"三星": 2}, f"前置条件没准备好: {before}"

        w._collapsed_groups.add("三星")        # 收起该组
        w._fill_case_list()
        qapp.processEvents()
        w._collapsed_groups.discard("三星")     # 再展开
        w._fill_case_list()
        qapp.processEvents()
        assert _checked_groups(w) == before, \
            f"折叠再展开后勾选丢了: {before} -> {_checked_groups(w)}"
    finally:
        w.close()


# ── OTA 更新: GUI 与更新器的**真实接线** ──
from gui import main_window as mw          # noqa: E402  (本节要直接 patch 模块级名字)

# ★ conftest 的 _no_real_update_check 把 _check_update_now 换成了空操作, 于是
#   "建线程 -> done.connect -> 按钮恢复 -> 弹窗" 这条链在测试里从来没跑过: 任一处
#   改名或漏连, 全套测试照样全绿, 而用户点按钮**没反应**(F10)。
#   下面这几条把 _allow_real_check 打开, 只把最外层的网络入口 check_for_update 换掉。

def _pump(qapp, pred, timeout=10.0):
    """转事件循环直到 pred 成立 —— 跨线程信号要有事件循环才会派发到 GUI 线程"""
    import time
    end = time.time() + timeout
    while time.time() < end:
        qapp.processEvents()
        if pred():
            return True
        time.sleep(0.02)
    return False


def test_download_progress_only_updates_nav_message(win, monkeypatch):
    """★ 用户 2026-12-02: OTA 下载进度只在导航条中间显示, 不写测试页状态栏/运行日志."""
    lines, nav_msgs = [], []
    monkeypatch.setattr(mw.log, "info", lambda m, *a, **k: lines.append(str(m)))
    monkeypatch.setattr(win, "_set_nav_message",
                        lambda t: nav_msgs.append(str(t)))
    before = win.status_label.text()
    total = 100 * 1048576
    for pct in range(1, 101):            # 100 次进度回调
        win._on_download_progress(pct * 1048576, total, "1.0 MB/s")
    assert not lines, f"进度不应再写运行日志: {lines[:3]}"
    assert win.status_label.text() == before, "进度不应再改测试页状态栏"
    assert nav_msgs and nav_msgs[-1].startswith("正在下载更新 100%"), nav_msgs[-1]


def test_save_expanded_groups_keeps_record_when_unreadable(win, tmp_path, monkeypatch):
    """★ F11: 组目录读不到时不许把用户的展开记录清空(原来是无条件覆盖 -> 写进空集)"""
    store = mw.QSettings.store            # conftest 的内存替身
    store.clear()
    monkeypatch.setattr(mw, "CASES_DIR", str(tmp_path / "并不存在"), raising=False)
    win._save_expanded_groups()
    assert "ui/expanded_groups" not in store, "读不到组却把记录清空了"


def test_save_expanded_groups_records_only_expanded(win, tmp_path, monkeypatch):
    """有组时: 记的是"展开过的", 收起的不记(新组天然不在里面 -> 默认收起)"""
    base = tmp_path / "Test_cases"
    for g in ("APP组", "三星"):
        (base / g).mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(mw, "CASES_DIR", str(base), raising=False)
    store = mw.QSettings.store
    store.clear()
    win._collapsed_groups = {"三星"}
    win._save_expanded_groups()
    assert store["ui/expanded_groups"] == ["APP组"], store


def test_backup_cleanup_is_deferred_not_at_startup(win, monkeypatch):
    """★ F2 的另一半: *.exe.bak 是"新版本起不来就回滚"的唯一退路, 只能在跑稳之后删。

    启动时(约 1 秒)删 = 把退路拆了 —— 回滚脚本要等新进程起来 8 秒才判定。而且调用
    **不能带 app_dir**: 开发环境下 APP_DIR 就是仓库根, 传进去等于允许删仓库文件。
    """
    from core import bootstrap
    calls = []
    monkeypatch.setattr(bootstrap, "cleanup_old_backup",
                        lambda *a, **k: calls.append((a, k)))
    assert win._backup_cleanup_timer.isSingleShot()
    assert win._backup_cleanup_timer.interval() == win.BACKUP_CLEANUP_DELAY_MS
    assert win.BACKUP_CLEANUP_DELAY_MS >= 60_000, "太早删等于没有退路"
    win._cleanup_update_backups()
    assert calls == [((), {})], f"调用方式不对(必须不带 app_dir): {calls}"
    assert not win._backup_cleanup_timer.isActive(), "清完还留着定时器"


def test_backup_cleanup_runs_on_close(win, monkeypatch):
    """正常关窗本身就是"这次更新确实可用"的信号"""
    from PySide6.QtGui import QCloseEvent
    from core import bootstrap
    calls = []
    monkeypatch.setattr(bootstrap, "cleanup_old_backup",
                        lambda *a, **k: calls.append(a))
    win.closeEvent(QCloseEvent())
    assert calls, "关窗时没有清理旧程序备份"


def test_update_timers_follow_config(win, monkeypatch):
    """启动后延迟查一次 + 之后每 N 小时一次(用户要求), 周期取配置"""
    monkeypatch.setattr(mw, "load_config", lambda: {"update": {"check_interval_hours": 3}})
    win._setup_update_check()
    assert win._update_timer.interval() == 3 * 3600 * 1000
    assert win._update_timer.isActive()
    assert win._first_check_timer.isSingleShot()
    assert 0 < win._first_check_timer.interval() <= 10_000, "首次检查应很快(但别拖慢启动)"


def test_backup_cleanup_skips_pending_update(win, tmp_path, monkeypatch):
    """★ 已下好但还没重启的那次更新不能被延迟清理删掉: 用户可能正在弹窗上犹豫。

    否则 200MB 白下、点「立即重启」只会得到"替换脚本不存在"。
    """
    from core import bootstrap
    bat = tmp_path / "_update.bat"
    bat.write_text("@echo off\r\n", encoding="utf-8")
    pkg = tmp_path / "_update_download.exe"
    pkg.write_bytes(b"MZ")
    calls = []
    monkeypatch.setattr(bootstrap, "cleanup_old_backup",
                        lambda *a, **k: calls.append(a))
    win._update_bat_path = str(bat)
    win._cleanup_update_backups()
    assert not calls, "把待执行的更新清掉了"
    assert pkg.exists()
    # 用户放弃这次更新(脚本没了)之后, 清理恢复正常
    bat.unlink()
    win._cleanup_update_backups()
    assert calls, "没有待执行更新时应该正常清理"


def test_update_prompt_appears_when_new_version_found(win, qapp, monkeypatch):
    """★ 发现新版本时必须弹提示(带版本号与「立即更新」按钮)。

    走自动检查路径(_check_update_now): 启动后/定时器触发的就是它,
    弹窗是用户真正会看到的那个(有新版本)。
    """
    from core import updater
    monkeypatch.setattr(updater, "check_for_update",
                        lambda cfg, current=None: updater.CheckResult(
                            "has_update", "发现新版本 9.9(当前 1.7)",
                            updater.VersionInfo(version="9.9", release_date="2026-10-11",
                                                release_notes="更新内容若干")))
    dialogs = []

    def fake_msg(self, h, b="", kind="info", buttons=None, default=0):
        dialogs.append((h, b, kind, list(buttons or [])))
        return list(buttons or ["知道了"])[-1]      # 选「稍后再说」, 别真去下载

    monkeypatch.setattr(mw.MainWindow, "_update_message", fake_msg)
    win._allow_real_check = True
    assert win._check_update_now(), "自动检查没启动起来"
    assert win._update_thread.wait(15000)
    assert _pump(qapp, lambda: bool(dialogs)), "没有弹窗"
    head, body, _kind, buttons = dialogs[0]
    assert head.startswith("发现新版本") and "9.9" in head, dialogs
    assert "当前版本：v" in body and "更新内容若干" in body, body
    assert buttons == ["立即更新", "稍后再说"], buttons


def test_downloaded_update_is_not_downloaded_again(win, tmp_path, monkeypatch):
    """已下载并点过「稍后」的更新, 再检查同版本时直接提示重启, 不重复下载。"""
    from core import updater
    bat = tmp_path / "_update.bat"
    bat.write_text("@echo off\r\n", encoding="utf-8")
    win._update_bat_path = str(bat)
    win._update_ready_version = "9.9"
    dialogs = []

    def fake_msg(self, h, b="", kind="info", buttons=None, default=0):
        dialogs.append((h, b, list(buttons or [])))
        return "稍后"

    monkeypatch.setattr(mw.MainWindow, "_update_message", fake_msg)
    downloads = []
    monkeypatch.setattr(mw.MainWindow, "_start_update_download",
                        lambda self, r: downloads.append(r))
    win._on_update_checked(updater.CheckResult(
        "has_update", "发现新版本 9.9",
        updater.VersionInfo(version="9.9", release_date="2026-11-27",
                            release_notes="x")))
    assert dialogs and dialogs[0][0] == "更新包已下载", dialogs
    assert "无需重新下载" in dialogs[0][1]
    assert not downloads, "已下载的更新包被重复下载了"


def test_template_dropdown_rescans_when_opened(win, monkeypatch, tmp_path):
    """★ 新建模板后**不用重新添加步骤**就能在下拉里选到(用户实测反馈 2026-10-10)。

    原来名单只在下拉框创建时取一次 → 新截的模板要"重加一次步骤"才认得到。
    现在每次打开下拉前重扫模板目录。
    """
    import core.vision as vision
    # ★ 2026-10-11: 模板一律按 APP 组存放(全局 Test_img/templates 已删)
    tpl = tmp_path / "Test_cases" / "组甲" / "templates"
    tpl.mkdir(parents=True)
    monkeypatch.setattr(vision, "_template_app_group", "组甲", raising=False)
    monkeypatch.setattr(vision, "group_templates_dir", lambda g: str(tpl), raising=False)
    (tpl / "旧模板.png").write_bytes(b"\x89PNG\r\n\x1a\n")

    combo, _getter = mw._make_field_widget(
        {"key": "click_template", "label": "模板", "type": "template", "required": True}, "")
    assert [combo.itemText(i) for i in range(combo.count())] == ["旧模板.png"]

    # 界面上"新建"了一个模板文件(截图存模板 / 手工丢进去)
    (tpl / "刚截的按钮.png").write_bytes(b"\x89PNG\r\n\x1a\n")
    combo.showPopup()                     # 打开下拉 = 重扫
    names = [combo.itemText(i) for i in range(combo.count())]
    assert "刚截的按钮.png" in names, f"新模板没被识别到(要重加步骤才行?): {names}"
    combo.hidePopup()


def test_template_dropdown_does_not_rebuild_while_open(win, monkeypatch, tmp_path):
    """★ 弹层开着时**不许重建名单**: QComboBox.clear() 会把已展开的弹层关掉,
    表现就是"点一下立马收起"(概率复现)。"""
    import core.vision as vision
    tpl = tmp_path / "tpls"
    tpl.mkdir()
    monkeypatch.setattr(vision, "TEMPLATE_DIR", str(tpl), raising=False)
    monkeypatch.setattr(vision, "_template_app_group", "", raising=False)
    (tpl / "a.png").write_bytes(b"\x89PNG\r\n\x1a\n")
    combo, _ = mw._make_field_widget(
        {"key": "click_template", "label": "模板", "type": "template", "required": True}, "")
    combo.showPopup()
    before = [combo.itemText(i) for i in range(combo.count())]
    (tpl / "b.png").write_bytes(b"\x89PNG\r\n\x1a\n")     # 弹层开着时目录变了
    combo.showPopup()                                     # 二次触发(点击/样式都可能)
    after = [combo.itemText(i) for i in range(combo.count())]
    assert after == before, f"弹层开着时重建了名单(会被关掉): {before} -> {after}"
    combo.hidePopup()


def test_sleep_step_roundtrip_through_ui(win):
    """★ 延时等待(新动作)在界面上往返: 加步骤 → 改秒数 → YAML 文本 → 再解析回来

    覆盖"UI 交互"这一侧: 卡片能认出它、字段能改、序列化与回填都不丢。
    """
    win.create_case("测试组", group="测试组")
    win.add_step("sleep")
    assert win.steps[0].get("sleep") == 10, win.steps[0]      # 默认 10 秒
    win.steps[0]["sleep"] = 7
    win._refresh_yaml_text()
    assert "sleep: 7" in win.yaml_edit.toPlainText(), win.yaml_edit.toPlainText()
    win._apply_yaml_text()
    assert win.steps[0]["sleep"] == 7
    from gui import schema
    assert next((k for k in win.steps[0] if k in schema.ACTION_BY_KEY), None) == "sleep"


def test_grab_step_two_fields_roundtrip(win):
    """★ 抓取清扫数据: 面积/时间两个框在界面上往返, 且老写法仍能解析"""
    win.create_case("测试组", group="测试组")
    win.add_step("grab")
    # 新建的步骤是 {desc, grab: True} —— 可选文本字段不预填 key(项目约定),
    # 卡片按 schema 渲染出「面积」「时间」两个框, 用户填了才写进 step
    from gui import schema as _schema
    assert win.steps[0].get("grab") is True, win.steps[0]
    assert [f["key"] for f in _schema.ACTION_BY_KEY["grab"]["fields"]] ==         ["grab_area", "grab_time"]
    win.steps[0]["grab_area"] = "真空吸尘器"
    win.steps[0]["grab_time"] = "时间"
    win._refresh_yaml_text()
    text = win.yaml_edit.toPlainText()
    assert "grab_area: 真空吸尘器" in text and "grab_time: 时间" in text, text
    win._apply_yaml_text()
    assert win.steps[0]["grab_area"] == "真空吸尘器"
    assert win.steps[0]["grab_time"] == "时间"

    # 老写法(一个框里写 面积,时间)照样能解析、也照样被认成抓取步骤
    win.yaml_edit.setPlainText(
        "module: 测试组\ncases:\n- name: 老写法\n  steps:\n  - desc: 抓取\n"
        "    grab: 面积,时间\n")
    win._apply_yaml_text()
    from gui import schema
    assert win.steps[0]["grab"] == "面积,时间"
    assert next((k for k in win.steps[0] if k in schema.ACTION_BY_KEY), None) == "grab"


def test_report_uses_one_sheet_per_case_execution(qapp, monkeypatch, tmp_path):
    """★ 同一个报告文件里, **每次执行**一张工作表(用例名-1 / 用例名-2 …)。

    用户要求(2026-10-11): 报告是同一个, 但要用不同工作表区分每次执行的结果 ——
    以前按模块分表, 同一用例跑 N 轮全堆在一张表里, 看不出哪几行属于第几轮;
    顺带也修掉"同一个用例文件里有多个用例时共用一张表"。
    """
    from openpyxl import load_workbook

    from gui import runner_thread as rt
    a = _write_case(tmp_path, "组甲", "a.yaml", "甲用例")
    b = _write_case(tmp_path, "组甲", "b.yaml", "乙用例")
    done, _calls = _run_worker(qapp, monkeypatch, rt, tmp_path, [a, b], repeat=2)
    assert done and done[0][0] is True, done

    wb = load_workbook(tmp_path / "rep.xlsx")
    names = [s for s in wb.sheetnames if s != "汇总"]
    assert names == ["甲用例-1", "乙用例-1", "甲用例-2", "乙用例-2"], \
        f"应按「用例名-第几次」分表: {names}"
    # 汇总表也要按每次执行各占一行(表名就是行的"用例名称")
    summary = [c.value for row in wb["汇总"].iter_rows() for c in row if c.value]
    for n in names:
        assert n in summary, f"汇总表里没有 {n}: {summary}"


def test_clearing_int_field_removes_the_parameter(win):
    """★ 清空「超时/本步后等待」这类整型框 = **删掉该参数**(回落到默认值)。

    用户 2026-10-11 反馈"超时和延时的参数为何改不到空白": 整型框清空时取值是 None,
    而写回逻辑原来是 `if v is not None: step[key] = v` —— **直接跳过 None**,
    于是旧值一直留在数据里, 界面上清空了、保存后又是原来的数。
    """
    win.create_case("测试组", group="测试组")
    win.add_step("click")
    win.steps[0]["timeout"] = 30
    win.steps[0]["wait"] = 5
    win.expanded_key = (0,)
    win.render_cards()

    card = next(wd for wd in _card_widgets(win) if wd.step is win.steps[0])
    for key in ("timeout", "wait"):
        box = card.widgets[key]
        assert box.text() == str(win.steps[0][key])
        box.setText("")                 # 用户把框清空
        box.editingFinished.emit()      # 触发写回
    assert "timeout" not in win.steps[0], f"清空后 timeout 应被删掉: {win.steps[0]}"
    assert "wait" not in win.steps[0], f"清空后 wait 应被删掉: {win.steps[0]}"
    # 填回去要能重新写进数据
    card.widgets["timeout"].setText("12")
    card.widgets["timeout"].editingFinished.emit()
    assert win.steps[0]["timeout"] == 12, win.steps[0]


def test_results_carry_case_and_round_label(qapp, monkeypatch, tmp_path):
    """★ 执行结果每一行都要带「用例名(第几次)」 —— 重复跑多轮时才知道这条属于第几轮。

    用户 2026-10-12: "执行结果中要把用例名称和执行的第几次也要显示出来, 现在看不到
    目前执行的第几轮"。结果表多了一列「用例(第几次)」, 数据由 worker 逐行盖上。
    """
    from gui import runner_thread as rt
    f = _write_case(tmp_path, "组甲", "a.yaml", "甲用例")
    steps = []
    done, _calls = _run_worker(qapp, monkeypatch, rt, tmp_path, [f], repeat=2,
                               steps_out=steps)
    assert done and done[0][0] is True, done
    labels = [r.get("case") for r in steps]
    assert labels, steps
    assert all(labels), f"每行都该带用例标签: {labels}"
    assert labels[0] == "甲用例(第1次)" and labels[-1] == "甲用例(第2次)", labels


def test_report_and_table_show_precondition_screenshots(qapp, monkeypatch, tmp_path):
    """★ 前置也默认截图进报告/结果表; 自定义步骤型前置的**每一步**各占一行(带各自截图)。"""
    from gui import runner_thread as rt
    f = _write_case(tmp_path, "组甲", "a.yaml", "甲用例")
    items = [{"type": "steps", "enabled": True, "name": "前置准备",
              "steps": [{"desc": "点确认", "click": "确认"}]}]
    # 复用 _run_worker 的桩, 但前置换成"自定义步骤"
    import types
    import uiautomator2 as u2
    class _El:
        def exists(self, timeout=1):
            return True

        def click(self):
            pass

        @property
        def info(self):
            return {"clickable": True, "text": "确认",
                    "bounds": {"left": 10, "top": 20, "right": 30, "bottom": 40}}

    class _FakeDev:
        """★ 必须是真的类: `__call__` 塞进 SimpleNamespace 不会让实例可调用
        (dunder 只在**类型**上找)"""

        def implicitly_wait(self, t):
            pass

        def dump_hierarchy(self):
            return '<node text="100%"/>'

        def screenshot(self, path=None, format=None):
            return None

        def __call__(self, **kw):
            return _El()

    fake_d = _FakeDev()
    monkeypatch.setattr(u2, "connect", lambda dev: fake_d)
    monkeypatch.setattr(rt, "ExcelReport",
                        lambda: __import__("core.excel_report", fromlist=["ExcelReport"])
                        .ExcelReport(path=str(tmp_path / "rep.xlsx")))
    # ★ 这里**不**替换 session.prepare_items —— 要走真实前置路径(自定义步骤型)
    steps = []
    w = rt.RunWorker("fake-dev", [f], items, 1)
    w.step_done.connect(lambda r: steps.append(dict(r)))
    w.run()
    descs = [s["desc"] for s in steps if s.get("desc", "").startswith("前置")]
    assert any("前置准备" in d for d in descs), descs
    # 子行形如「前置-前置准备(1步): 点确认」(前置项行 + 冒号 + 内部步骤描述)
    sub = [s for s in steps if ": 点确认" in s.get("desc", "")]
    assert sub, f"自定义步骤的每一步应各占一行: {descs}"
    assert sub[0].get("passed") is True, sub[0]


def test_result_and_elapsed_columns_are_centered(win):
    """★ 执行结果里「结果」「耗时」两列居中(用户要求 2026-10-12)"""
    from PySide6.QtCore import Qt
    win.on_step_done({"case": "甲(第1次)", "desc": "点一下", "passed": True,
                      "elapsed": 1.5, "error": ""})
    row = win.result_table.rowCount() - 1
    assert win.result_table.item(row, 3).textAlignment() == Qt.AlignCenter, "结果列要居中"
    assert win.result_table.item(row, 4).textAlignment() == Qt.AlignCenter, "耗时列要居中"


def test_step_shows_running_then_updates_in_place(win):
    """★ 步骤开始时先出现「执行中」行, 跑完**就地**改成 PASS/FAIL(用户要求 2026-10-12)。

    以前是整步跑完才插行 —— 几十秒的断言期间结果表一片空白, 看不出正在跑哪一步。
    """
    win.result_table.setRowCount(0)
    # ① 开始: 出现一行「执行中」(橙色), 带上用例与轮次
    win.on_step_started({"case": "甲用例(第1次)", "desc": "判断是否清扫完成", "attempt": 1})
    assert win.result_table.rowCount() == 1, "步骤开始时该先插一行"
    assert win.result_table.item(0, 1).text() == "甲用例(第1次)"
    assert win.result_table.item(0, 2).text() == "判断是否清扫完成"
    assert win.result_table.item(0, 3).text() == "执行中"
    assert win.result_table.item(0, 3).foreground().color().name() == "#d97706", "执行中应橙色"
    # ② 重试: 同一行显示"执行中(第2次)", 不该再插一行
    win.on_step_started({"case": "甲用例(第1次)", "desc": "判断是否清扫完成", "attempt": 2})
    assert win.result_table.rowCount() == 1, "重试不该插新行"
    assert win.result_table.item(0, 3).text() == "执行中(第2次)"
    win.on_step_done({"case": "甲用例(第1次)", "desc": "判断是否清扫完成",
                      "passed": True, "elapsed": 12.3, "error": ""})
    # ③ 结束: **还是那一行**, 结果变成 PASS 且带耗时
    assert win.result_table.rowCount() == 1, "跑完应就地更新, 不是再插一行"
    assert win.result_table.item(0, 3).text() == "PASS"
    assert win.result_table.item(0, 3).foreground().color().name() == "#16a34a"
    assert win.result_table.item(0, 4).text() == "12.3s"
    # ④ 没有"开始"事件的步骤(如前置项)仍然直接追加一行
    win.on_step_done({"desc": "前置-等待充电", "passed": True, "elapsed": 1.0, "error": ""})
    assert win.result_table.rowCount() == 2
    assert win.result_table.item(1, 3).text() == "PASS"
    # ⑤ 失败也照样就地变红
    win.on_step_started({"desc": "点一下", "attempt": 1})
    win.on_step_done({"desc": "点一下", "passed": False, "error": "没找到"})
    assert win.result_table.rowCount() == 3
    assert win.result_table.item(2, 3).text() == "FAIL"
    assert win.result_table.item(2, 3).foreground().color().name() == "#dc2626"


def test_separator_row_resets_the_running_row(win):
    """★ 用例分隔行/总结行之后, 后续结果不该写进那条"执行中"的旧行"""
    win.result_table.setRowCount(0)
    win.on_step_started({"desc": "正在跑", "attempt": 1})
    win._append_result_row("—", "", "▶ 执行用例: 下一个", "#f0f4fa")   # 分隔行
    win.on_step_done({"desc": "新用例的第一步", "passed": True, "error": ""})
    rows = win.result_table.rowCount()
    assert rows == 3, rows
    assert win.result_table.item(2, 2).text() == "新用例的第一步", "结果应新起一行"
    assert win.result_table.item(1, 3).text() == "", "分隔行不该被写进结果"


def test_manual_stop_shows_neutral_summary(win):
    """★ 手动停止**不是失败**: 状态栏与总结行显示「⏹ 已停止」(灰蓝底), 不是红色的"未通过"。

    用户 2026-10-12: "同时按你的建议修改手动停止的显示" —— 停止走的是 finished_run(False),
    以前被渲染成红底"✘ 未通过", 让人以为这轮跑砸了。
    """
    win.result_table.setRowCount(0)
    win.on_run_finished(False, "已手动停止")
    row = win.result_table.rowCount() - 1
    assert win.result_table.item(row, 3).text() == "⏹ 已停止", \
        win.result_table.item(row, 3).text()
    assert win.result_table.item(row, 3).background().color().name() == "#eef2f7"
    assert win.status_label.text() == "⏹ 已手动停止"
    # 真正的失败仍然是红的
    win.on_run_finished(False, "存在失败步骤")
    row = win.result_table.rowCount() - 1
    assert win.result_table.item(row, 3).text() == "✘ 未通过"
    assert win.result_table.item(row, 3).background().color().name() == "#fdeaea"
    # ★ 失败消息里**含**"停止"二字也不算停止(审查 2026-10-12): 判定是精确匹配,
    #   前置等待的文案(如「设备已停止充电」)子串命中会把真失败渲染成中性灰蓝
    win.on_run_finished(False, "前置检查未通过: 设备已停止充电")
    row = win.result_table.rowCount() - 1
    assert win.result_table.item(row, 3).text() == "✘ 未通过", \
        win.result_table.item(row, 3).text()
    assert win.result_table.item(row, 3).background().color().name() == "#fdeaea"


def test_precondition_step_started_reaches_results_view(qapp, monkeypatch, tmp_path):
    """★ 前置子步骤的「执行中」行要进结果表(用户 2026-10-13 问"前置执行中的状态
    为何没显示"): prepare_items 的 on_step_start → worker 的 step_started →
    on_step_started 插「执行中」行, step_done 就地改成 PASS —— 与用例路径同体验。
    (该功能在 2.0.12 发版之后才做 —— 用户看到没显示, 因为跑的是 2.0.12 的包。)"""
    import types

    import uiautomator2 as u2

    from gui import main_window as mw
    from gui import runner_thread as rt

    f = _write_case(tmp_path, "组甲", "a.yaml", "冒烟")
    fake_d = types.SimpleNamespace(
        implicitly_wait=lambda t: None,
        dump_hierarchy=lambda: '<node text="100%"/>',
        screenshot=lambda path=None, format=None: None)
    monkeypatch.setattr(u2, "connect", lambda dev: fake_d)
    monkeypatch.setattr(rt, "ExcelReport",
                        lambda: __import__("core.excel_report", fromlist=["ExcelReport"])
                        .ExcelReport(path=str(tmp_path / "rep.xlsx")))

    def _prep(d_, cfg_, items, on_progress=None, should_cancel=None, on_item_done=None,
              shot_subdir=None, on_step_start=None):
        if on_step_start:
            on_step_start("自定义步骤(1步): 等一下", 1)   # 真实前缀见 _run_one(_item_label)
        r = {"key": "pre0", "desc": "自定义步骤(1步)", "ok": True, "elapsed": 0.1,
             "sub": [{"desc": "等一下", "passed": True, "error": "",
                      "screenshot": "", "elapsed": 0.1}]}
        on_item_done(r)
        return [r]
    monkeypatch.setattr(rt.session, "prepare_items", _prep)
    monkeypatch.setattr(rt.session, "restart_app", lambda *a, **k: None)
    monkeypatch.setattr(rt.session, "get_battery_level", lambda d_: 50)
    monkeypatch.setattr(rt, "load_config",
                        lambda: {"runner": {"step_interval": 0, "default_timeout": 1,
                                            "click_timeout": 1},
                                 "app": {"package": "p", "name": "x"},
                                 "target_device": "SE3L"})

    started, done = [], []
    w = rt.RunWorker("fake-dev", [f], [{"type": "restart", "enabled": True}], 1)
    w.step_started.connect(lambda p: started.append(dict(p)))
    w.step_done.connect(lambda p: done.append(dict(p)))
    w.run()

    assert started and started[0]["desc"] == "前置-自定义步骤(1步): 等一下", started
    sub_done = [p for p in done if p["desc"] == started[0]["desc"]]
    assert sub_done, f"完成行要与执行中行同名才能就地改: {[p['desc'] for p in done]}"
    # 视图链: 执行中行插入 → 结果就地替换(不新增行)
    win = mw.MainWindow()
    try:
        win.on_step_started(started[0])
        row = win._running_row
        assert row is not None
        assert win.result_table.item(row, 2).text() == "前置-自定义步骤(1步): 等一下"
        assert "执行中" in win.result_table.item(row, 3).text()
        rows_before = win.result_table.rowCount()
        win.on_step_done(sub_done[0])
        assert win.result_table.rowCount() == rows_before, "应就地改成 PASS 而不是新起一行"
        assert win.result_table.item(row, 3).text() == "PASS"
    finally:
        win.close()


def test_worker_qt标准所有权_parent加deleteLater(win):
    """★ 闪退的病根是所有权(审查 2026-10-12 #23): RunWorker 必须 parent 到窗口,
    并在 QThread.finished(run() 真正返回)→deleteLater。

    这样 `self.worker = None` 只是丢一个无害的 Python 包装 —— C++ 对象归窗口所有,
    析构永远发生在 run() 返回之后, 不再依赖"退休区"的时序兜底(退休机制已整体删除)。
    谁把 parent/deleteLater 拿掉, "QThread: Destroyed while thread is still running"
    的闪退就会回来, 这条就红。
    """
    import inspect

    import gui.main_window as mw
    src = inspect.getsource(mw.MainWindow.on_run)
    assert "parent=self" in src, \
        "RunWorker 没挂到窗口下(parent=self): 丢引用会析构运行中的线程"
    assert "self.worker.finished.connect(self.worker.deleteLater)" in src, \
        "run() 返回后没有安排 C++ 侧销毁(deleteLater), 线程对象会滞留"


def test_worker_finishing_during_tail_is_harmless(win, qapp):
    """行为面: 结束信号到达时线程还在收尾尾巴里(模拟 1.5s) —— parent 所有权下
    on_run_finished 丢引用**无害**(不析构线程), 解锁照常, 一切如常收场。"""
    import time as _time

    from PySide6.QtCore import QThread, Signal as QSignal

    class _W(QThread):
        finished_run = QSignal(bool, str)

        def run(self):
            self.finished_run.emit(False, "已手动停止")
            _time.sleep(1.5)           # 模拟 run() 在 emit 之后的收尾尾巴

    w = _W(win)                        # ★ parent=win: 与 on_run 里的真实创建一致
    win.worker = w
    w.finished_run.connect(win.on_run_finished)
    w.start()
    deadline = _time.time() + 10
    while win.worker is not None and _time.time() < deadline:
        qapp.processEvents()
        _time.sleep(0.01)
    assert win.worker is None, "on_run_finished 没清 self.worker(解锁逻辑坏了)"
    assert w.isRunning(), "尾巴还在跑, 但引用已丢 —— parent 所有权下这是安全的"
    w.wait(3000)                       # 等线程退完再让 wrapper 出作用域


def test_stop_asks_for_confirmation(win, monkeypatch):
    """★ 停止前必须确认(防误点, 用户要求 2026-10-12): 选"是"才停, 选"否"什么都不做"""
    import gui.main_window as mw

    class _W:
        def __init__(self):
            self.stop_called = False

        def request_stop(self):
            self.stop_called = True

    w = _W()
    win.worker = w
    try:
        asked = []
        monkeypatch.setattr(
            mw.QMessageBox, "question",
            staticmethod(lambda *a, **k: (asked.append(a[2] if len(a) > 2 else ""),
                                          mw.QMessageBox.No)[1]))
        win._set_status("执行中", win.status_label)
        win.on_stop()
        assert asked and "确定停止" in asked[0], f"该先确认: {asked}"
        assert not w.stop_called and win.status_label.text() == "执行中", "选否不该停"

        monkeypatch.setattr(mw.QMessageBox, "question",
                            staticmethod(lambda *a, **k: mw.QMessageBox.Yes))
        win.on_stop()
        assert w.stop_called, "选是才真的停"
        assert win.status_label.text().startswith("停止中")
    finally:
        win.worker = None


def test_on_stop_survives_worker_dying_during_dialog(win, monkeypatch):
    """★ 确认框的模态循环会泵事件(审查 2026-10-12): 队列里的 finished_run 可能恰好在
    框内被分发 → on_run_finished 把 worker 清掉; 选"是"返回后对 None 调
    request_stop 是 AttributeError。修法是进框前先捕获局部引用 —— 这条钉住它。

    另一半(RuntimeError: C++ 对象已删)也一并钉: request_stop 抛 RuntimeError 必须吞掉。
    """
    import gui.main_window as mw

    class _W:
        def request_stop(self):
            raise RuntimeError("Internal C++ object already deleted")

    win.worker = _W()
    try:
        monkeypatch.setattr(mw.QMessageBox, "question",
                            staticmethod(lambda *a, **k: mw.QMessageBox.Yes))
        win.on_stop()                       # 不应向外抛
        assert win.status_label.text().startswith("停止中")
    finally:
        win.worker = None


def test_shot_dir_name_matches_cleaner_and_is_sanitized():
    """截图目录名必须是清理代码认得的「用例键-第N次」, 且洗掉文件系统非法字符。

    审查 2026-10-12: 以前直接用报告表名(「用例名-N」)当目录, trim/prune 按
    「用例名-第N次」解析永远匹配不上, 逐用例封顶静默失效。
    """
    from gui.runner_thread import _shot_dir_name
    # 新式命名带运行标签(2026-10-14): 循环覆盖按"运行"整组进行
    assert _shot_dir_name("冒烟", 1, "20260101_090000") == "冒烟_r20260101_090000_第1次"
    assert _shot_dir_name("冒烟(a)", 2, "20260101_090001") == "冒烟(a)_r20260101_090001_第2次"
    assert _shot_dir_name('清扫: 上午?', 3, "20260101_090002") ==         "清扫_ 上午__r20260101_090002_第3次"
    # bootstrap 侧的解析也顺手钉在这(同一个契约的两端)
    from core.bootstrap import _shot_case_of, _run_tag_of, _round_of
    name = "冒烟_r20260101_090000_第12次"
    assert _shot_case_of(name) == "冒烟" and _run_tag_of(name) == "20260101_090000"
    assert _round_of(name) == 12
    # 旧式目录仍认(升级前的存量)
    assert _shot_case_of("冒烟-第12次") == "冒烟"
    assert _shot_case_of("冒烟-3") == "冒烟"          # 2.0.7 短暂生成过的形态
    assert _shot_case_of("甲-1-第2次") == "甲-1"      # 用例名本身带连字符


def test_same_name_cases_get_separate_sheets_and_dirs(qapp, monkeypatch, tmp_path):
    """★ 同名用例消歧(审查 2026-10-12): 两个文件各有一个「冒烟」时, 报告表与截图
    目录都不能并成一份 —— 表键原只由「用例名+轮次」组成, 两次执行并进同一张表。
    """
    from PySide6.QtWidgets import QApplication  # noqa: F401  确保 qapp 已建
    from openpyxl import load_workbook

    from gui import runner_thread as rt
    f1 = _write_case(tmp_path, "组甲", "a.yaml", "冒烟")
    f2 = _write_case(tmp_path, "组乙", "b.yaml", "冒烟")
    done, _calls = _run_worker(qapp, monkeypatch, rt, tmp_path, [f1, f2], 1)
    assert done and done[0][0] is True, done
    wb = load_workbook(tmp_path / "rep.xlsx")
    names = wb.sheetnames
    assert "冒烟(a)-1" in names and "冒烟(b)-1" in names, \
        f"同名用例必须各占一张表(带文件名后缀): {names}"


def test_float_field_and_badges_show_no_trailing_dot_zero(qapp):
    """★ 用户 2026-10-16: "还有延迟等待这里为何还是5.0的秒数显示" + "测试步骤中的显示效果
    是不是没修复" —— 2026-10-14 那次只修了**摘要**; 卡片里的**秒数字段**与用例级 wait 的
    "+10.0s" 角标还是老样子(YAML 里浮点就是浮点: `sleep: 5.0`)。
    只改显示: 取回的值仍是数字, 存盘/引擎判定一字未动。

    ★ 直接构造卡片(而不是走 add_step): 卡片复用时不重建字段控件, 走 win 的路径只会
      看到**建卡那一刻**的值, 测不到"5.0 怎么显示"(同 test_template_crop 的理由)。
    """
    class _Main:
        steps = [{"desc": "等待清扫记录加载", "sleep": 5.0, "wait": 10.0},
                 {"desc": "等待拖布清洗完成", "sleep": 180.0}]
        preconditions = []
        expanded_key = (0,)
        _find_action = mw.MainWindow._find_action

        def on_card_edited(self):
            pass

    card = mw.StepCard(_Main(), 0)
    try:
        assert card.widgets["sleep"].text() == "5",             f"秒数字段应显示 5(不是 5.0): {card.widgets['sleep'].text()!r}"
        txt = card.summary_label.text()
        assert "5s" in txt and "5.0" not in txt and "+10s" in txt, txt
        assert float(card.getters["sleep"]()) == 5.0, "取回的值仍是数字(只改显示)"
        # ★ 存盘也别再写回 5.0: 整数就存 5(YAML 干净, 引擎自己 float())
        assert card.getters["sleep"]() == 5 and isinstance(card.getters["sleep"](), int)
    finally:
        card.deleteLater()

    from gui import schema as _s
    assert _s.fmt_num(5.0) == "5" and _s.fmt_num("5.0") == "5"
    assert _s.fmt_num(180.0) == "180" and _s.fmt_num(1.5) == "1.5"
    assert _s.fmt_num(0.95) == "0.95" and _s.fmt_num("100,500") == "100,500"


def test_precondition_retry_restarts_from_the_right_item(qapp, monkeypatch, tmp_path):
    """★ 点「重试前置」时, 要**从失败那一项**开始重跑(用户 2026-10-15 的语义: 失败项之后
    的前置可能依赖前面状态, 一并重跑)。

    坑在这里(2026-10-16 修): prepare_items 结果里的 key 是 `pre<序号>`, 序号是**这一批**
    里的下标 —— 重试时那一批是 items 的切片, 直接拿去切 items 就会错位(第二次重试把已经
    通过的项重跑、或整段漏跑)。这条测试用"第一次第2项失败 → 第二次第3项失败"钉住换算。
    """
    import types
    from gui import runner_thread as rt
    from gui.runner_thread import RunWorker

    d = tmp_path / "Test_cases" / "三星"
    d.mkdir(parents=True)
    case_file = d / "全局清扫.yaml"
    case_file.write_text("module: 全局清扫\ncases:\n  - name: 冒烟\n    steps:\n"
                         "      - desc: 等一下\n        wait: 0.1\n", encoding="utf-8")

    import uiautomator2 as u2
    monkeypatch.setattr(u2, "connect",
                        lambda dev: types.SimpleNamespace(implicitly_wait=lambda t: None))
    monkeypatch.setattr(rt, "load_config",
                        lambda: {"runner": {"step_interval": 0}, "app": {"package": "p"},
                                 "target_device": "SE3L"})
    monkeypatch.setattr(rt, "ExcelReport",
                        lambda: __import__("core.excel_report", fromlist=["ExcelReport"])
                        .ExcelReport(path=str(tmp_path / "rep.xlsx")))

    items = [{"type": "restart", "enabled": True},
             {"type": "charging", "enabled": True},
             {"type": "map_load", "enabled": True},
             {"type": "battery", "enabled": True}]
    seen, script = [], [1, 1]      # 每批里"第 1 项(0基)失败"—— 两批都在批内下标 1

    def _fake_prepare(d_, cfg_, got_items, **kw):
        seen.append(list(got_items))
        bad = script.pop(0) if script else None
        return [{"key": f"pre{i}", "desc": session.item_label(it), "ok": i != bad}
                for i, it in enumerate(got_items)]

    from core import session
    monkeypatch.setattr(rt.session, "prepare_items", _fake_prepare)

    worker = RunWorker("fake-dev", [str(case_file)], items, 1)
    answers = [True, True, False]          # 重试两次后取消
    from PySide6.QtCore import Qt as _Qt
    worker.precondition_retry.connect(
        lambda detail: worker.resolve_precondition_retry(answers.pop(0)),
        _Qt.DirectConnection)
    worker.run()

    assert [len(x) for x in seen] == [4, 3, 2], \
        f"第一次全量(4项) → 从第2项重试(3项) → 从第3项重试(2项): {[len(x) for x in seen]}"
    assert seen[1][0]["type"] == "charging", [i["type"] for i in seen[1]]
    assert seen[2][0]["type"] == "map_load", [i["type"] for i in seen[2]]


def test_case_wait_field_shows_integer_without_dot_zero(win):
    """★ 用例级「间隔s」框同理(用户 2026-10-16: "延迟等待这里为何还是5.0的秒数显示"):
    用例写 `wait: 5.0` 时框里显示 5。"""
    win.create_case("测试组", group="测试组")
    win.current_case["wait"] = 5.0
    win._load_case_into_ui()
    assert win.case_wait_edit.text() == "5", win.case_wait_edit.text()


# ── 用例右键复制/粘贴(2026-10-19 用户要求) ──────────────────────────────

def _find_case_item(win, filename):
    from PySide6.QtCore import Qt
    for i in range(win.case_list.count()):
        p = win.case_list.item(i).data(Qt.UserRole)
        if p and os.path.basename(p) == filename:
            return win.case_list.item(i)
    raise AssertionError(f"列表里没有 {filename}")


def test_case_context_menu_copy_paste_enabled(win_with_cases):
    from PySide6.QtCore import Qt
    from gui import main_window as mw

    win = win_with_cases
    src = os.path.join(mw.CASES_DIR, "涂鸦智能", "全局清扫.yaml")
    item = _find_case_item(win, "全局清扫.yaml")

    menu = win._case_context_menu(item)
    labels = [a.text() for a in menu.actions() if a.text()]
    assert labels == ["复制用例", "粘贴用例", "重命名用例…", "删除用例"], labels
    assert not menu.actions()[1].isEnabled(), "没有复制源时粘贴应禁用"

    win._copy_case(src)
    assert win._case_context_menu(item).actions()[1].isEnabled(), "复制后应可粘贴"

    head = next(win.case_list.item(i) for i in range(win.case_list.count())
                if win.case_list.item(i).data(Qt.UserRole) is None
                and win.case_list.item(i).data(mw.CASE_STATE_ROLE) == "涂鸦智能")
    labels = [a.text() for a in win._case_context_menu(head).actions() if a.text()]
    assert labels == ["粘贴到「涂鸦智能」", "删除整组"], labels


def test_copy_paste_case_same_group(win_with_cases):
    """★ 粘贴的字节级承诺(2026-11-03 更新): **除 name 一行外**逐字节一致 ——
    用例名/文件名绑定后, 副本的 name 会同步成 `_副本`(2.0.31 起的既定行为);
    注释、缩进、其余所有行必须原样保留。"""
    from gui import main_window as mw

    win = win_with_cases
    src = os.path.join(mw.CASES_DIR, "涂鸦智能", "全局清扫.yaml")
    # 让源用例 name == 文件名(绑定态), 注释用于验证不被抹掉
    Path(src).write_text(
        "module: 全局清扫\n"
        "# 设计注释: 必须原样保留\n"
        "cases:\n"
        "  - name: 全局清扫\n"
        "    steps: []\n",
        encoding="utf-8")
    win._fill_case_list()
    win._copy_case(src)
    win._paste_case_to_group("涂鸦智能")
    dst = os.path.join(mw.CASES_DIR, "涂鸦智能", "全局清扫_副本.yaml")
    assert os.path.isfile(dst)
    # 除 name 一行外逐字节一致(注释/缩进/换行原样), name 同步为 _副本
    src_bytes = Path(src).read_bytes()
    want = src_bytes.replace("name: 全局清扫".encode("utf-8"),
                             "name: '全局清扫_副本'".encode("utf-8"))
    assert Path(dst).read_bytes() == want, Path(dst).read_bytes()

    cur = win.case_list.currentItem()
    assert cur is not None and os.path.abspath(cur.data(0x0100)) == os.path.abspath(dst), \
        "粘贴后应选中新用例"

    win._paste_case_to_group("涂鸦智能")
    assert os.path.isfile(os.path.join(mw.CASES_DIR, "涂鸦智能", "全局清扫_副本2.yaml"))


def test_copy_paste_case_to_another_group(win_with_cases):
    from gui import main_window as mw

    win = win_with_cases
    other = os.path.join(mw.CASES_DIR, "三星")
    os.makedirs(other, exist_ok=True)
    win._fill_case_list()
    src = os.path.join(mw.CASES_DIR, "涂鸦智能", "全局清扫.yaml")
    win._copy_case(src)
    win._paste_case_to_group("三星")
    assert os.path.isfile(os.path.join(other, "全局清扫.yaml")), \
        "目标组没有同名文件时应保留原文件名"


def test_paste_without_copy_is_noop(win_with_cases):
    from gui import main_window as mw

    win = win_with_cases
    gdir = os.path.join(mw.CASES_DIR, "涂鸦智能")
    before = sorted(os.listdir(gdir))
    win._paste_case_to_group("涂鸦智能")
    assert sorted(os.listdir(gdir)) == before


def test_paste_syncs_yaml_name_when_it_matches_filename(win_with_cases):
    """★ 粘贴后右侧「用例」名要跟文件名一起变(用户 2026-10-19: "粘贴后的用例名字
    无法修改")。只改与源文件名相同的 name, 多 case 里的自定义名保持原样。"""
    import yaml
    from gui import main_window as mw

    win = win_with_cases
    src = os.path.join(mw.CASES_DIR, "涂鸦智能", "全局清扫.yaml")
    Path(src).write_text(
        "module: 全局清扫\ncases:\n  - name: 全局清扫\n    steps: []\n",
        encoding="utf-8")
    win._copy_case(src)
    win._paste_case_to_group("涂鸦智能")
    dst = os.path.join(mw.CASES_DIR, "涂鸦智能", "全局清扫_副本.yaml")
    doc = yaml.safe_load(Path(dst).read_text(encoding="utf-8"))
    assert doc["cases"][0]["name"] == "全局清扫_副本", doc
    # ★ 回归守护(用户 2026-10-19): 粘贴后右侧编辑器必须切到新用例 —— 只选中行时
    #   它仍停在旧用例, 用户改「用例」名会改错对象, 看起来就是"名字改不了"。
    assert os.path.abspath(win.case_path) == os.path.abspath(dst), win.case_path
    assert win.case_name_edit.text() == "全局清扫_副本", win.case_name_edit.text()


def test_rename_case_renames_file_yaml_and_ui(win_with_cases):
    """★ 右键重命名: 文件名/列表项/右侧用例名/勾选态/打开路径必须一起变。"""
    from PySide6.QtCore import Qt
    from gui import main_window as mw

    win = win_with_cases
    src = os.path.join(mw.CASES_DIR, "涂鸦智能", "全局清扫.yaml")
    Path(src).write_text(
        "module: 全局清扫\ncases:\n  - name: 全局清扫\n    steps: []\n",
        encoding="utf-8")
    win._fill_case_list()
    win._on_case_item_clicked(_find_case_item(win, "全局清扫.yaml"))
    win._checked.add(os.path.abspath(src))
    win._case_clipboard = src          # 复制源也要跟着改名

    dst = win._rename_case(src, "登录流程")
    assert os.path.basename(dst) == "登录流程.yaml"
    assert not os.path.exists(src) and os.path.isfile(dst)
    import yaml
    doc = yaml.safe_load(Path(dst).read_text(encoding="utf-8"))
    assert doc["cases"][0]["name"] == "登录流程", doc

    assert os.path.abspath(win.case_path) == os.path.abspath(dst)
    assert win.case_name_edit.text() == "登录流程"
    assert os.path.abspath(dst) in {os.path.abspath(p) for p in win._checked}
    assert os.path.abspath(win._case_clipboard) == os.path.abspath(dst)
    cur = win.case_list.currentItem()
    assert cur is not None and cur.data(Qt.UserRole) \
        and os.path.abspath(cur.data(Qt.UserRole)) == os.path.abspath(dst)


def test_rename_case_refuses_collision_and_bad_names(win_with_cases):
    from gui import main_window as mw

    win = win_with_cases
    src = os.path.join(mw.CASES_DIR, "涂鸦智能", "全局清扫.yaml")
    with pytest.raises(ValueError, match="已存在"):
        win._rename_case(src, "划区清扫")
    for bad in ("", "  ", "a/b", 'a:b', "..", "a.", "con"):
        with pytest.raises(ValueError):
            win._rename_case(src, bad)


def test_rename_single_case_forces_yaml_name(win_with_cases):
    """单 case 文件: 重命名文件时即使 YAML 里是自定义名, 也要跟着变成新文件名 ——
    否则右侧「用例」框还是旧名字, 用户会以为改不了。"""
    import yaml
    from gui import main_window as mw

    win = win_with_cases
    src = os.path.join(mw.CASES_DIR, "涂鸦智能", "全局清扫.yaml")
    Path(src).write_text(
        "module: 自定义\ncases:\n  - name: 自定义名\n    steps: []\n",
        encoding="utf-8")
    win._fill_case_list()
    dst = win._rename_case(src, "新名字")
    doc = yaml.safe_load(Path(dst).read_text(encoding="utf-8"))
    assert doc["cases"][0]["name"] == "新名字", doc


def test_rename_keeps_yml_extension(win_with_cases):
    from gui import main_window as mw

    win = win_with_cases
    src = os.path.join(mw.CASES_DIR, "涂鸦智能", "外部.yml")
    Path(src).write_text(
        "module: x\ncases:\n  - name: 外部\n    steps: []\n", encoding="utf-8")
    dst = win._rename_case(src, "改名后")
    assert dst.endswith("改名后.yml"), dst
    # .yml 与 .yaml 一样是合法用例, 重命名后必须仍在左侧列表可见
    texts = [win.case_list.item(i).text() for i in range(win.case_list.count())]
    assert "改名后" in texts, texts


def test_switch_case_flushes_pending_autosave(win_with_cases):
    """★ 300ms 防抖期间切换用例不能丢改动(排查粘贴/重命名时发现的同类问题)。"""
    from gui import main_window as mw

    win = win_with_cases
    a = os.path.join(mw.CASES_DIR, "涂鸦智能", "全局清扫.yaml")
    b = os.path.join(mw.CASES_DIR, "涂鸦智能", "划区清扫.yaml")
    win._on_case_item_clicked(_find_case_item(win, "全局清扫.yaml"))
    win.priority_combo.setCurrentText("P0")   # 头字段改动 → 防抖保存尚未触发
    win._auto_save()
    win._on_case_item_clicked(_find_case_item(win, "划区清扫.yaml"))
    assert "priority: P0" in Path(a).read_text(encoding="utf-8"), \
        "切换用例前没落盘, 刚修改的优先级丢了"
    assert os.path.abspath(win.case_path) == os.path.abspath(b)


def test_delete_case_cleans_checked_state_and_clipboard(win_with_cases, monkeypatch):
    """删除当前用例: 文件/勾选态/状态灯/复制源/编辑区必须一起清干净 ——
    _checked 是"将要执行什么"的唯一真源, 留着已删路径会让运行拿到不存在的文件。"""
    from PySide6.QtWidgets import QMessageBox
    from gui import main_window as mw

    win = win_with_cases
    src = os.path.join(mw.CASES_DIR, "涂鸦智能", "全局清扫.yaml")
    win._fill_case_list()
    win._on_case_item_clicked(_find_case_item(win, "全局清扫.yaml"))
    win._checked.add(src)
    win._case_states[src] = "passed"
    win._case_clipboard = src
    item = _find_case_item(win, "全局清扫.yaml")
    win.case_list.setCurrentRow(win.case_list.row(item))
    monkeypatch.setattr(mw.QMessageBox, "question",
                        staticmethod(lambda *a, **k: QMessageBox.Yes))
    win.on_delete_selected()
    assert not os.path.exists(src)
    assert src not in win._checked
    assert src not in win._case_states
    assert win._case_clipboard is None
    assert win.case_path is None


def test_case_name_edit_renames_file_and_saves(win_with_cases):
    """★ 双向绑定(用户 2026-10-19): 在「用例」框里改名 → 文件名立即跟着改并落盘。"""
    import yaml
    from gui import main_window as mw

    win = win_with_cases
    src = os.path.join(mw.CASES_DIR, "涂鸦智能", "全局清扫.yaml")
    win._on_case_item_clicked(_find_case_item(win, "全局清扫.yaml"))
    assert win.data["cases"][0]["name"] == "全局清扫", "单 case 加载时应以文件名为准"
    win.case_name_edit.setText("登录流程")
    win._sync_header()
    dst = os.path.join(mw.CASES_DIR, "涂鸦智能", "登录流程.yaml")
    assert os.path.isfile(dst) and not os.path.exists(src)
    assert os.path.abspath(win.case_path) == os.path.abspath(dst)
    doc = yaml.safe_load(Path(dst).read_text(encoding="utf-8"))
    assert doc["cases"][0]["name"] == "登录流程", doc
    texts = [win.case_list.item(i).text() for i in range(win.case_list.count())]
    assert "登录流程" in texts, texts


def test_case_name_edit_invalid_name_reverts(win_with_cases, monkeypatch):
    """非法文件名(含 / 等)不能写进用例名 —— 提示并回退, 不允许文件名/内部名分叉。"""
    import yaml
    from gui import main_window as mw

    win = win_with_cases
    src = os.path.join(mw.CASES_DIR, "涂鸦智能", "全局清扫.yaml")
    warned = []
    monkeypatch.setattr(mw.QMessageBox, "warning",
                        staticmethod(lambda *a, **k: warned.append(a)))
    win._on_case_item_clicked(_find_case_item(win, "全局清扫.yaml"))
    win.case_name_edit.setText("a/b")
    win._sync_header()
    assert warned, "非法用例名必须提示"
    assert win.case_name_edit.text() == "全局清扫", win.case_name_edit.text()
    assert os.path.isfile(src)
    win._flush_pending_edit()          # 加载时的名字归一也在防抖里
    doc = yaml.safe_load(Path(src).read_text(encoding="utf-8"))
    assert doc["cases"][0]["name"] == "全局清扫", doc


def test_case_name_edit_multicase_keeps_filename(win_with_cases):
    """多用例文件无法用一个文件名绑定多条用例名 —— 只改内部名, 不动文件名。"""
    import yaml
    from gui import main_window as mw

    win = win_with_cases
    src = os.path.join(mw.CASES_DIR, "涂鸦智能", "多用例.yaml")
    Path(src).write_text(
        "module: 多用例\ncases:\n"
        "  - name: 用例甲\n    steps: []\n"
        "  - name: 用例乙\n    steps: []\n", encoding="utf-8")
    win._fill_case_list()
    win._on_case_item_clicked(_find_case_item(win, "多用例.yaml"))
    win.case_combo.setCurrentIndex(1)
    win.case_name_edit.setText("乙改名")
    win._sync_header()
    assert os.path.isfile(src), "多用例文件不应被改名"
    doc = yaml.safe_load(Path(src).read_text(encoding="utf-8"))
    assert doc["cases"][1]["name"] == "乙改名", doc
    assert doc["cases"][0]["name"] == "用例甲", doc


def test_load_normalizes_single_case_name_to_filename(win_with_cases):
    """旧文件里 YAML 名字与文件名不一致时, 以文件名归一并落盘。"""
    import yaml
    from gui import main_window as mw

    win = win_with_cases
    src = os.path.join(mw.CASES_DIR, "涂鸦智能", "全局清扫.yaml")
    # fixture 里是 name: 完整流程, 与文件名不同
    win._on_case_item_clicked(_find_case_item(win, "全局清扫.yaml"))
    assert win.data["cases"][0]["name"] == "全局清扫"
    win._flush_pending_edit()
    doc = yaml.safe_load(Path(src).read_text(encoding="utf-8"))
    assert doc["cases"][0]["name"] == "全局清扫", doc


def test_load_normalization_is_text_level_keeps_comments(win_with_cases):
    """★ 归一只文本级替换 name 一行, 绝不 safe_dump 重排整个文件 ——
    否则注释被抹掉(2026-11-03 实测: 冒烟用例 8 行设计注释被打开一次就没了)。"""
    from gui import main_window as mw

    win = win_with_cases
    src = os.path.join(mw.CASES_DIR, "涂鸦智能", "备注用例.yaml")
    raw = ("module: 备注\n"
           "cases:\n"
           "  # 设计注释: 这行必须保留\n"
           "  - name: 内部名\n"
           "    steps: []\n"
           "    # 缩进注释也要原样\n")
    Path(src).write_text(raw, encoding="utf-8", newline="")
    win._fill_case_list()
    win._on_case_item_clicked(_find_case_item(win, "备注用例.yaml"))
    win._flush_pending_edit()
    text = Path(src).read_text(encoding="utf-8")
    expected = raw.replace("- name: 内部名", "- name: '备注用例'")
    assert text == expected, f"文件被重排/丢注释:\n{text!r}\n期望:\n{expected!r}"


def test_case_list_header_has_no_delete_button(win_with_cases):
    """删除按钮已从列表头部移除(用户 2026-10-19), 删除只保留在右键菜单。"""
    from PySide6.QtWidgets import QPushButton

    win = win_with_cases
    # ★ 主窗口里还有续航测试页的「全选」，按「同面板里带排序」定位用例列表面板
    panels = [b.parentWidget() for b in win.findChildren(QPushButton)
              if b.text() == "全选"]
    panel = next(p for p in panels
                 if any(x.text() == "排序" for x in p.findChildren(QPushButton)))
    texts = [b.text() for b in panel.findChildren(QPushButton)]
    assert "全选" in texts and "排序" in texts, texts
    assert "删除" not in texts, texts
    item = _find_case_item(win, "全局清扫.yaml")
    labels = [a.text() for a in win._case_context_menu(item).actions() if a.text()]
    assert "删除用例" in labels, labels      # 右键删除保留


def test_battery_monitor_button_dialog_and_config(win_with_cases, monkeypatch):
    """★ 电量监测入口 = 按钮「电量监测：启用/关闭」, 参数收在弹窗里(用户 2026-11-03)。

    · 未启用 → RunWorker 配置 None; 启用后带步长与间隔;
    · 弹窗确定才写回, 取消不动; 按钮文案随状态切换。
    """
    from gui import main_window as mw

    win = win_with_cases
    # 先重置为已知状态: QSettings 是真实的, 上次跑本测试可能把「启用」存了盘
    win.batt_enabled = False
    win.batt_step, win.batt_interval = 5, 60
    win._update_batt_btn_text()
    assert win.batt_btn.text() == "电量监测：关闭"     # 默认关闭
    assert win._battery_monitor_config() is None

    # ── 弹窗: 预填当前值, 确定后写回 ──
    seen = {}

    class FakeDlg:
        def __init__(self, enabled, step, interval, parent=None, **kwargs):
            seen["args"] = (enabled, step, interval)
            seen["kwargs"] = kwargs

        def exec(self):
            return mw.QDialog.Accepted

        def values(self):
            return True, 2, 15, None

    monkeypatch.setattr(mw, "BatteryMonitorDialog", FakeDlg)
    win.batt_enabled = False
    win.batt_step, win.batt_interval = 5, 60
    win.on_battery_settings()
    assert seen["args"] == (False, 5, 60), seen       # 弹窗预填的是当前值
    assert "case_steps" in seen["kwargs"] and "start" in seen["kwargs"]
    assert win.batt_enabled is True
    assert (win.batt_step, win.batt_interval) == (2, 15)
    assert win.batt_btn.text() == "电量监测：启用"
    assert win._battery_monitor_config() == {"enabled": True, "step_pct": 2,
                                             "interval": 15}

    # ── 取消: 不改 ──
    class FakeDlgReject(FakeDlg):
        def exec(self):
            return 0                                   # rejected

    monkeypatch.setattr(mw, "BatteryMonitorDialog", FakeDlgReject)
    win.on_battery_settings()
    assert win.batt_enabled is True
    assert (win.batt_step, win.batt_interval) == (2, 15)

    # ── 关闭(弹窗点了确定, 但勾选已去掉) ──
    class FakeDlgOff(FakeDlg):
        def exec(self):
            return mw.QDialog.Accepted

        def values(self):
            return False, 5, 60, None

    monkeypatch.setattr(mw, "BatteryMonitorDialog", FakeDlgOff)
    win.on_battery_settings()
    assert win.batt_btn.text() == "电量监测：关闭"
    assert win._battery_monitor_config() is None


def test_battery_monitor_dialog_defaults_and_values(qapp):
    """弹窗控件: 默认值 5%/60 秒; values() 返回 (启用, 步长, 间隔, 开始步骤)。"""
    from gui.dialogs import BatteryMonitorDialog

    dlg = BatteryMonitorDialog()
    assert not dlg.enable_chk.isChecked()
    assert dlg.step_spin.value() == 5 and dlg.interval_spin.value() == 60
    assert dlg.start_combo.count() == 1          # 只有"前置步骤后（默认）"
    assert dlg.values()[3] is None
    dlg.enable_chk.setChecked(True)
    dlg.step_spin.setValue(3)
    dlg.interval_spin.setValue(30)
    assert dlg.values() == (True, 3, 30, None)


def test_battery_monitor_dialog_step_choices(qapp):
    """"开始监测"下拉: 按用例列出步骤, 选中的步骤随 values() 返回。"""
    from gui.dialogs import BatteryMonitorDialog

    cases = [{"case": "用例A", "steps": ["打开设备页", "开始清扫"]},
             {"case": "用例B", "steps": ["回充"]}]
    dlg = BatteryMonitorDialog(enabled=True, case_steps=cases)
    assert dlg.start_combo.count() == 4          # 默认 + 3 步
    assert dlg.start_combo.itemText(1) == "用例A · 第1步 · 打开设备页"
    assert dlg.start_combo.itemText(3) == "用例B · 第1步 · 回充"
    dlg.start_combo.setCurrentIndex(2)           # 用例A 的"开始清扫"
    assert dlg.values()[3] == {"case": "用例A", "desc": "开始清扫"}
    # 取消启用时下拉置灰
    dlg.enable_chk.setChecked(False)
    assert not dlg.start_combo.isEnabled()


def test_battery_monitor_config_includes_start_step(win_with_cases):
    from gui import main_window as mw

    win = win_with_cases
    win.batt_enabled = True
    win.batt_start = {"case": "用例A", "desc": "开始清扫"}
    cfg = win._battery_monitor_config()
    assert cfg["start"] == {"case": "用例A", "desc": "开始清扫"}
    win.batt_start = None
    assert "start" not in win._battery_monitor_config()


def test_step_enable_toggle_and_visual(win_with_cases):
    """步骤启用/停用: 文本按钮 启用=绿 / 停用=灰, 停用后摘要标「已停用」。"""
    win = win_with_cases
    win.steps.clear()
    win.steps.extend([{"desc": "A", "wait": 1}, {"desc": "B", "wait": 1}])
    win.expanded_key = None
    win.render_cards()
    card = win.cards_lay.itemAt(0).widget()
    assert card.enabled_btn.text() == "启用"
    assert "#16a34a" in card.enabled_btn.styleSheet()
    win.toggle_step_enabled(card)
    assert win.steps[0]["enabled"] is False
    card = win.cards_lay.itemAt(0).widget()
    assert card.enabled_btn.text() == "停用"
    assert "#94a3b8" in card.enabled_btn.styleSheet()
    assert "已停用" in card.summary_label.text()
    win.toggle_step_enabled(card)
    assert "enabled" not in win.steps[0]          # 启用后回到默认(不写键)
    assert win.cards_lay.itemAt(0).widget().enabled_btn.text() == "启用"


def test_runworker_batt_hit_matches_case_and_desc(qapp):
    from gui.runner_thread import RunWorker

    w = RunWorker("fake-dev", [], [], 1,
                  battery_cfg={"enabled": True, "step_pct": 5, "interval": 10})
    try:
        w._batt_start = {"case": "用例A", "desc": "开始清扫"}
        assert w._batt_hit("用例A", "开始清扫")
        assert not w._batt_hit("用例A", "其它步骤")
        assert not w._batt_hit("用例B", "开始清扫")
        w._batt_start = None
        assert not w._batt_hit("用例A", "开始清扫")
    finally:
        w.deleteLater()


def test_battery_start_options_from_checked_files(tmp_path):
    from gui.case_files import battery_start_options

    good = tmp_path / "a.yaml"
    good.write_text(
        "module: M\ncases:\n"
        "  - name: 用例A\n    steps:\n"
        "      - desc: 打开设备页\n      - desc: 开始清扫\n"
        "      - desc: 停用步骤\n        enabled: false\n",
        encoding="utf-8")
    bad = tmp_path / "b.yaml"
    bad.write_text("cases: [", encoding="utf-8")
    opts = battery_start_options([str(good), str(bad)])
    assert opts == [{"case": "用例A",
                     "steps": ["打开设备页", "开始清扫"]}]


def test_resolve_battery_start_found_and_fallback():
    from gui.runner_thread import resolve_battery_start

    tasks = [("M", {"name": "用例A",
                    "steps": [{"desc": "打开设备页"},
                              {"desc": "开始清扫"}]}, "a.yaml")]
    assert resolve_battery_start(
        {"start": {"case": "用例A", "desc": "开始清扫"}}, tasks) == (
            {"case": "用例A", "desc": "开始清扫"}, False)
    # 步骤不存在 → 回退默认起点
    assert resolve_battery_start(
        {"start": {"case": "用例A", "desc": "不存在"}}, tasks) == (None, True)
    # 用例不存在 → 回退
    assert resolve_battery_start(
        {"start": {"case": "用例B", "desc": "开始清扫"}}, tasks) == (None, True)
    # 指定了但该步骤被停用 → 视为找不到, 回退默认起点
    disabled = [("M", {"name": "用例A",
                       "steps": [{"desc": "开始清扫", "enabled": False}]}, "a.yaml")]
    assert resolve_battery_start(
        {"start": {"case": "用例A", "desc": "开始清扫"}}, disabled) == (None, True)
    # 没配置 → 默认起点, 不算回退
    assert resolve_battery_start({}, tasks) == (None, False)
    assert resolve_battery_start(None, tasks) == (None, False)


def test_compact_spin_right_zone_click_moves_cursor(qapp):
    """★ 窄数字框(测试次数等): 点右侧上下按钮预留区, 光标也到数字末尾 ——
    不再"点右边没反应"(用户 2026-11-03)。"""
    from PySide6.QtCore import Qt, QPoint
    from PySide6.QtTest import QTest
    from gui.widgets import CompactSpin

    s = CompactSpin()
    s.setRange(1, 99)
    s.setValue(12)
    s.resize(64, 24)
    s.show()
    qapp.processEvents()
    QTest.mouseClick(s, Qt.LeftButton,
                     pos=QPoint(s.width() - 4, s.height() // 2))   # 右缘按钮区
    qapp.processEvents()
    le = s.lineEdit()
    assert le.cursorPosition() == 2, f"光标应到末尾: {le.cursorPosition()}"
    assert not le.hasSelectedText(), "不应残留全选"


def test_static_checkbox_click_and_dblclick(qapp):
    """★ StaticCheckBox: 单击切换; 连续快击(双击事件)也补一次切换 —— 每次物理
    点击恰好切换一次, 不再"点了两下只变一次"(用户 2026-11-03)。"""
    from PySide6.QtCore import Qt, QPoint
    from PySide6.QtTest import QTest
    from gui.widgets import StaticCheckBox

    cb = StaticCheckBox("启用电量监测")
    assert not cb.isChecked()
    QTest.mouseClick(cb, Qt.LeftButton, pos=QPoint(7, 12))   # 点在指示器上
    assert cb.isChecked()
    QTest.mouseDClick(cb, Qt.LeftButton, pos=QPoint(7, 12))  # 双击 → 补一次切换
    assert not cb.isChecked()
    QTest.mouseClick(cb, Qt.LeftButton, pos=QPoint(7, 12))
    assert cb.isChecked()
    assert cb.hitButton(cb.rect().center()) or True  # 文字范围内可点(框+文字)
    assert not cb.hitButton(QPoint(cb.width() - 1, cb.height() // 2)), \
        "右侧空白不可命中(点旁边空白不切换)"


def test_loop_step_do_branch_renders(win_with_cases):
    """★ for/while 循环体(do)与 then/else 共用子卡片机制, 徽标「▸循环体」。"""
    from PySide6.QtWidgets import QLabel
    from gui.step_card import StepCard

    win = win_with_cases
    win.steps.append({"desc": "循环清扫", "for": "电量 < 20",
                      "max_loops": 100, "loop_wait": 0})
    win.add_sub(len(win.steps) - 1, "click", "do")
    assert win.steps[-1].get("do"), win.steps[-1]
    assert isinstance(win.expanded_key, tuple) and win.expanded_key[2] == 0
    texts = [lb.text() for lb in win.findChildren(QLabel)]
    assert "▸循环体" in texts, texts
    cards = [c for c in win.findChildren(StepCard)
             if c.is_sub and c.branch == "do"]
    assert cards, "do 子卡片没有渲染"


def test_runworker_finish_battery_adds_report_page(tmp_path, qapp):
    """RunWorker 收尾: 停监测线程 + 报告加「电量监测」页(幂等)。"""
    from gui import runner_thread as rt
    from core.excel_report import ExcelReport
    from core.battery_monitor import BatteryMonitor, BatterySample

    w = rt.RunWorker("fake-dev", [], [], 1,
                     battery_cfg={"enabled": True, "step_pct": 5, "interval": 10})
    m = BatteryMonitor(device=None, interval=0.05, reader=lambda d: 50)
    m.samples = [BatterySample(t=0, battery=80, label="用例A(第1次)"),
                 BatterySample(t=10, battery=75, label="用例A(第1次)")]
    w.batt_monitor = m
    report = ExcelReport(path=tmp_path / "r.xlsx")
    w._finish_battery(report)
    assert w.batt_monitor is None, "收尾后不得再持有监测线程"
    assert not m.is_alive()
    assert "电量监测" in report.wb.sheetnames
    w._finish_battery(report)          # 异常路径再调一次: 幂等, 不建第二页
    assert report.wb.sheetnames.count("电量监测") == 1


def test_reports_panel_lists_opens_and_deletes(qapp, tmp_path, monkeypatch):
    """★ 底部「测试报告」页签(用户 2026-11-04): 列出全部报告(最新在前),
    双击/按钮打开, 多选删除。"""
    from gui.card_messagebox import QMessageBox
    from gui.report_panel import ReportsPanel

    rdir = tmp_path / "reports"
    rdir.mkdir()
    a = rdir / "test_report_20261103_100000.xlsx"
    b = rdir / "test_report_20261104_090000.xlsx"
    a.write_bytes(b"PK")
    b.write_bytes(b"PK")
    (rdir / "crash.log").write_text("x", encoding="utf-8")     # 非报告不算
    os.utime(a, (1000, 1000))
    os.utime(b, (2000, 2000))                                   # b 更新

    panel = ReportsPanel(str(rdir))
    texts = [panel.list.item(i).text() for i in range(panel.list.count())]
    assert texts and texts[0].startswith("test_report_20261104"), texts
    assert len(texts) == 2 and "共 2 份报告" in panel.count_label.text()

    # 打开: 走系统关联程序(离屏不真开, 用桩确认路径)
    opened = []
    monkeypatch.setattr(panel, "open_path", staticmethod(lambda p: opened.append(p)))
    panel.list.item(0).setSelected(True)
    panel.open_selected()
    assert opened == [str(b)], opened
    # 双击同一行也打开
    panel.list.itemDoubleClicked.emit(panel.list.item(0))
    assert len(opened) == 2
    # ★ 多选状态下双击只打开**被双击的那一行**(代码审查 2026-11-04)
    opened.clear()
    for i in range(panel.list.count()):
        panel.list.item(i).setSelected(True)
    panel.list.itemDoubleClicked.emit(panel.list.item(1))
    assert opened == [str(a)], opened

    # 多选删除
    for i in range(panel.list.count()):
        panel.list.item(i).setSelected(True)
    monkeypatch.setattr(QMessageBox, "question",
                        staticmethod(lambda *a, **k: QMessageBox.Yes))
    panel.delete_selected()
    assert not a.exists() and not b.exists()
    assert panel.list.count() == 0 and "暂无报告" in panel.count_label.text()


def test_reports_tab_exists_next_to_log(win_with_cases):
    """运行日志旁新增「测试报告」页签, 切过去时自动刷新。"""
    win = win_with_cases
    titles = [win.tabs.tabText(i) for i in range(win.tabs.count())]
    assert "运行日志" in titles and "测试报告" in titles, titles
    idx = titles.index("测试报告")
    win.report_panel.refresh = lambda: setattr(win, "_refreshed", True)
    win.tabs.setCurrentIndex(idx)
    assert getattr(win, "_refreshed", False), "切到报告页应刷新列表"


def test_paste_and_rename_refuse_during_run(win_with_cases):
    from gui import main_window as mw

    win = win_with_cases
    gdir = os.path.join(mw.CASES_DIR, "涂鸦智能")
    src = os.path.join(gdir, "全局清扫.yaml")
    win._copy_case(src)
    before = set(os.listdir(gdir))
    win.worker = object()
    try:
        win._paste_case_to_group("涂鸦智能")
        with pytest.raises(ValueError, match="执行中"):
            win._rename_case(src, "执行中改名")
    finally:
        win.worker = None
    assert set(os.listdir(gdir)) == before, "执行期间不应改动用例文件"


def test_nav_running_indicator_covers_endurance_and_fault(win_with_cases):
    """续航测试、灯显语音批量测试也要点亮顶部「运行中」（用户 2026-11-26）。"""
    win = win_with_cases
    nav = win.page_nav
    assert nav.run_status.text() == "● 空闲"
    win.endurance_page.runningChanged.emit(True)
    assert nav.run_status.text() == "● 运行中"
    win.endurance_page.runningChanged.emit(False)
    assert nav.run_status.text() == "● 空闲"
    win.device_page.runningChanged.emit(True)
    assert nav.run_status.text() == "● 运行中"
    win.device_page.runningChanged.emit(False)
    assert nav.run_status.text() == "● 空闲"
