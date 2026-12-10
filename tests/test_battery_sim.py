# -*- coding: utf-8 -*-
"""模拟真实电池故障: 温度表定位/补丁参数与触发编排(不连真机)."""
import struct

from core.apos import battery_sim as bs


def test_base_station_aligning_is_not_on_dock():
    """work_status_base_station 是对桩中, 集尘也不算在基站上(用户多次强调)."""
    assert "work_status_base_station" not in bs.DOCK_STATUSES
    assert "work_status_collect_dust" not in bs.DOCK_STATUSES
    for status in ("work_status_charging", "work_status_full_charging",
                   "work_status_dry_mop", "work_status_wash_mop"):
        assert status in bs.DOCK_STATUSES


def test_scenarios_cover_four_battery_events():
    assert [s["event"] for s in bs.SCENARIOS] == [
        "error_battery_high_temperture", "error_battery_low_temperture",
        "error_battery_discharge_high_temperature",
        "error_battery_discharge_low_temperature"]
    assert bs.scenario_by_event("error_battery_high_temperture")["id"] == \
        "charge_high"
    assert bs.scenario_by_id("discharge_low")["requires_dock"] is False


def test_shm_parse_and_pattern():
    sim = bs.BatterySim("1.2.3.4")
    raw = bytearray(32)
    raw[1] = 1
    raw[8:10] = struct.pack("<H", 1650)
    raw[14] = 120
    raw[19] = 2
    hexline = " ".join("%02x" % b for b in raw)
    sim.exec_text = lambda *_a, **_k: (hexline + "\n", "")
    st = sim.read_shm()
    assert st["temp"] == 120 and st["ntc"] == 1650
    assert st["work_state"] == 1 and st["error_type"] == 2

    pat = sim._table_pattern([230, 288, 362])
    assert len(pat) == 72
    assert struct.unpack("<hh", pat[:4]) == (230, 120)


def test_find_table_offset_ignores_project_temp_column():
    """不同项目的温度列可以不同; 只按阈值序列定位温度表."""
    th = [230, 288, 362, 459, 585, 746, 950, 1203, 1508, 1859]
    payload = b"\x00" * 64 + b"".join(
        struct.pack("<hh", t, 999) for t in th) + b"\x00" * 8
    assert bs.BatterySim._find_table_offset(payload, th) == 64
    assert bs.BatterySim._find_table_offset(payload, th + [1]) == -1


def test_config_thresholds_never_drop_below_ntc():
    """配置法阈值不能贴着 NTC 下沿, 否则 NTC 抖动会跳回 120°C."""
    sim = bs.BatterySim("1.2.3.4")
    ntc = 1750
    arr = sim._thresholds_for_target(-40, ntc, 17)
    temps = [sim._calc_temp(x, arr) for x in (ntc - 50, ntc, ntc + 50)]
    assert all(-45 <= t <= -30 for t in temps), temps
    # 120 也不能因为 NTC 抖动跳回其它段
    arr = sim._thresholds_for_target(120, ntc, 17)
    temps = [sim._calc_temp(x, arr) for x in (ntc - 50, ntc, ntc + 50)]
    assert all(t > 100 for t in temps), temps


def test_carrier_restart_budget_reads_manager_config():
    import json as _json
    sim = bs.BatterySim("1.2.3.4")
    sim.exec_text = lambda *_a, **_k: (_json.dumps({"property_set": [
        {"proc_name": "sensor_node_carrier",
         "crash_reboot_cnts_left": 2147483647}]}), "")
    assert sim.carrier_restart_budget() == 2147483647


def test_pair_for_ntc_and_config_target_pair():
    sim = bs.BatterySim("1.2.3.4")
    th = [230, 288, 362, 459, 585, 746, 950, 1203, 1508, 1859,
          2241, 2630, 2997, 3315, 3569, 3758, 3889]
    assert sim._pair_for_ntc(1650, th) == 8
    assert sim._pair_for_ntc(100, th) == 0
    assert sim._target_pair(120) == 1
    assert sim._target_pair(80) in (4, 5)
    assert sim._target_pair(-40) in (16, 17)


class _FakeSvc:
    def __init__(self, status="work_status_idle"):
        self.calls = []
        self._status = status

    def latest(self):
        return {"ok": {"/CleanTask/CleanAppStatus": self._status}}

    def __getattr__(self, name):
        def rec(*a, **k):
            self.calls.append((name, a, k))
            return True
        return rec


class _FakeMcu:
    def __init__(self, event):
        self.event = event

    def log_since(self, _t0):
        return [
            (1.0, "application_frame.cpp event:%s, beep:0580" % self.event),
            (1.0, 'led_show_base.cpp event_id: %s data: {' % self.event),
            (1.0, '"rgb_led__start" : "red_flick",'),
        ]


def test_run_scenario_charge_restores(monkeypatch):
    event = "error_battery_high_temperture"
    fake = _FakeSim(work_states=[1])
    svc = _FakeSvc("work_status_charging")
    from core.apos import faults as faults_mod
    monkeypatch.setattr(faults_mod, "load_cached_robot_event_config",
                        lambda: {event: {"name": "充电高温", "sound": "0580",
                                         "led": {}, "led_names": {}}})
    res = bs.run_scenario(fake, svc, _FakeMcu(event),
                          bs.scenario_by_event(event))
    assert res["ok"] is True
    assert fake.called[:3] == ["recover", "memory", "restore_memory"]
    assert "restore_config" in fake.called
    assert "start_total_clean" not in [c[0] for c in svc.calls]


def test_run_scenario_discharge_off_dock_pause_then_continue(monkeypatch):
    event = "error_battery_discharge_high_temperature"
    fake = _FakeSim(work_states=[0, 0, 0, 0, 0, 0])
    svc = _FakeSvc("work_status_idle")
    from core.apos import faults as faults_mod
    monkeypatch.setattr(faults_mod, "load_cached_robot_event_config",
                        lambda: {event: {"name": "放电高温", "sound": "0580",
                                         "led": {}, "led_names": {}}})

    def no_sleep(_s):
        return None

    monkeypatch.setattr(bs.time, "sleep", no_sleep)
    import core.apos.test_runtime as rt
    monkeypatch.setattr(rt, "set_sweep_only", lambda svc, log: None)
    res = bs.run_scenario(fake, svc, _FakeMcu(event),
                          bs.scenario_by_event(event))
    assert res["ok"] is True
    names = [c[0] for c in svc.calls]
    assert "start_total_clean" in names          # 不在桩: 改温度后直接启动清扫
    assert "stop_clean" in names
    assert "start_find_charger" not in names       # 本来不在桩, 不强制回充
    assert fake.called[:3] == ["recover", "memory", "restore_memory"]
    assert "restore_config" in fake.called


class _FakeSim:
    def __init__(self, work_states=None, fail_memory=False, error_type=0):
        self._states = list(work_states or [1])
        self._fail_memory = fail_memory
        self._error_type = error_type
        self._used_memory = False
        self.called = []

    def recover_stale(self):
        self.called.append("recover")

    def read_shm(self):
        state = self._states.pop(0) if len(self._states) > 1 else \
            self._states[0]
        return {"temp": 36, "ntc": 1650, "work_state": state,
                "error_type": self._error_type}

    def apply_memory(self, _target):
        if self._fail_memory:
            raise bs.BatterySimError("内存表失败")
        self._used_memory = True
        self.called.append("memory")

    def apply_config(self, _target):
        self.called.append("config")

    def restore_memory(self):
        self.called.append("restore_memory")

    def restore_config(self):
        self.called.append("restore_config")


def test_real_fault_page_shows_four_battery_scenarios():
    import os
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from PySide6.QtWidgets import QApplication
    app = QApplication.instance() or QApplication([])
    assert app is not None
    from gui.real_fault_page import RealFaultPage
    page = RealFaultPage(device=None)
    assert page.start_btn.text() == "模拟触发"
    assert page.stop_btn.text() == "停止并恢复"
    assert page.scenario_combo.count() == 3
    assert [page.scenario_combo.itemData(i) for i in range(3)] == [
        "", "charge", "discharge"]
    # 未选场景时目标温度与电池状态信息都隐藏
    assert not page.temp_host.isVisible()
    assert page.state_label.isHidden()
    page.scenario_combo.setCurrentIndex(1)
    assert page.temp_host.isVisibleTo(page)
    assert not page.state_label.isHidden()
    assert page.target_spin.value() == 80
    page.scenario_combo.setCurrentIndex(2)
    assert page.target_spin.value() == 80
    page.target_spin.setValue(70)
    assert page.target_spin.value() == 70
    # 输入不限制大小, 回车/失焦时才夹到 -40~80(用户 2026-12-09)
    page.target_spin.setValue(120)
    assert page.target_spin.value() == 120
    page._clamp_target()
    assert page.target_spin.value() == 80
    page.target_spin.setValue(-100)
    assert page.target_spin.value() == -100
    page._clamp_target()
    assert page.target_spin.value() == -40
    assert page._clean_log_text("\x1b[0mabc\r") == "abc"
    # 结果行与灯显语音测试页一致
    page._on_done(True, "", {
        "event": "error_battery_discharge_high_temperature",
        "label": "电池放电保护",
        "actual": {"beep": "0580", "code": "902",
                   "led": {"rgb_led__start": "red_flick"},
                   "evidence": [
                       "application_frame event:error_battery_discharge_high_temperature,"
                       " beep:0580",
                       '"rgb_led__start" : "red_flick", code=902']},
        "expected": {}})
    assert "电池放电高温：语音 0580 · 灯显 电源灯=红灯快闪 · 故障码 902" in         page.result_label.text()
    assert "电池放电保护：" not in page.result_label.text()
    assert "电池放电高温：语音 0580" in page.log_view.toPlainText()
    # 测试结果要显示在日志上方
    lay = page.layout()
    assert lay.indexOf(page.result_label) < lay.indexOf(page.log_view)
    # 证据日志的关键字着色要和灯显语音测试页一致
    log_html = page.log_view.toHtml()
    assert "#d97706" in log_html      # 语音序号
    assert "#7c3aed" in log_html      # 灯显
    assert "#dc2626" in log_html      # 故障码
    # 停止时先停状态轮询, 恢复期间不因同步读设备把界面卡住
    class _W:
        def stop(self):
            self.stopped = True

    page.worker = _W()
    page._timer.start()
    page.stop()
    assert page.worker.stopped is True
    assert page._stopping is True
    assert not page._timer.isActive()
    page.worker = None


def test_sleep_stop_can_be_interrupted():
    """停止按钮要能打断等待(清扫后 5 秒再暂停等), 不能干等."""
    import threading
    stop = threading.Event()
    stop.set()
    try:
        bs._sleep_stop(5.0, stop)
    except bs.BatterySimError as e:
        assert "用户停止" in str(e)
    else:
        raise AssertionError("停止后 _sleep_stop 应该立即抛错")


def test_start_waits_for_stable_connection():
    """刚连上(或测试结束设备正在重启)时不能点开始, 稳定 5 秒后才放开."""
    import os
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from PySide6.QtWidgets import QApplication
    QApplication.instance() or QApplication([])
    from gui.real_fault_page import RealFaultPage

    class Dev:
        connected = True
        connected_ip = "1.2.3.4"
        service = None

    page = RealFaultPage(device=Dev())
    assert not page.start_btn.isEnabled()     # 就绪探测通过前不可点
    page._device_ready = True                 # 模拟后台探测已确认就绪
    page._refresh_buttons()
    assert page.start_btn.isEnabled()
    page._device_ready = False
    page._refresh_buttons()
    assert not page.start_btn.isEnabled()


def test_failure_reason_shows_actual_only_once():
    """失败原因只显示实际值, 不显示期望, 也不能重复两条(用户 2026-12-09)."""
    import os
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from PySide6.QtWidgets import QApplication
    QApplication.instance() or QApplication([])
    from gui.real_fault_page import RealFaultPage

    page = RealFaultPage(device=None)
    bad = "语音序号 期望 0580, 实际 未捕获; 回充灯 期望 红灯快闪, 实际 未捕获"
    page._on_done(False, bad, {
        "event": "error_battery_high_temperture",
        "label": "电池充电保护",
        "actual": {}, "expected": {}, "reason": bad})
    text = page.log_view.toPlainText()
    assert "期望" not in text
    assert text.count("失败原因：") == 1
    assert "语音 未捕获" in text


def test_page_nav_real_fault_highlight_and_name():
    """选「模拟真实故障」页时导航要选中它自己, 不能落到自动化测试页."""
    import os
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from PySide6.QtWidgets import QApplication
    QApplication.instance() or QApplication([])
    from gui.app_pages import PageNav
    nav = PageNav()
    assert nav.btn_real_fault.text() == "模拟真实故障"
    nav.set_active("real_fault")
    assert nav.btn_real_fault.isChecked()
    assert not nav.btn_test.isChecked()


def test_real_fault_page_translates_status():
    import os
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from PySide6.QtWidgets import QApplication
    QApplication.instance() or QApplication([])
    from gui.real_fault_page import RealFaultPage

    class Svc:
        def latest(self):
            return {"ok": {"/BatteryBattery/BatteryTemp": 36,
                           "/CleanTask/CleanAppStatus": "work_status_charging"}}

    class Dev:
        connected = True
        connected_ip = ""          # 不触发就绪探测的后台 SSH
        service = Svc()

    page = RealFaultPage(device=Dev())
    page._refresh_state()
    text = page.state_label.text()
    assert "36" in text and "充电中" in text
    assert "work_status_" not in text


def test_battery_sim_close_destroys_transport():
    sim = bs.BatterySim("1.2.3.4")
    closed = []

    class Transport:
        sock = None

        def close(self):
            closed.append("transport")

    class Client:
        def get_transport(self):
            return Transport()

        def close(self):
            closed.append("client")

    sim._ssh = Client()
    sim.close()
    assert sim._ssh is None
    assert closed == ["transport", "client"]


def test_charge_scenario_auto_returns_to_dock(monkeypatch):
    """充电保护不在基站时先自动回充, 回到基站后再改温度."""
    event = "error_battery_high_temperture"
    fake = _FakeSim(work_states=[0])
    svc = _FakeSvc("work_status_idle")
    from core.apos import faults as faults_mod
    monkeypatch.setattr(faults_mod, "load_cached_robot_event_config",
                        lambda: {event: {"name": "充电高温", "sound": "0580",
                                         "led": {}, "led_names": {}}})
    seq = iter([False, False, True, True, True])
    monkeypatch.setattr(bs, "on_dock", lambda *_a, **_k: next(seq, True))
    monkeypatch.setattr(bs.time, "sleep", lambda _s: None)
    res = bs.run_scenario(fake, svc, _FakeMcu(event),
                          bs.scenario_by_event(event), force_config=True)
    assert res["ok"] is True
    assert "start_find_charger" in [c[0] for c in svc.calls]


def test_precheck_blocks_existing_battery_fault():
    """已有电池错误态时启动前直接拒绝(10.71 电池断开实测)."""
    fake = _FakeSim(work_states=[4], error_type=1)
    msg = bs.precheck_fault(fake)
    assert "battery_error_type=1" in msg
    assert "重新上电" in msg
    # 正常状态不拦截
    assert bs.precheck_fault(_FakeSim(error_type=0)) == ""


def test_precheck_ignores_unreadable_shm():
    """SSH 抖动读不到 shm 时不拦截, 交给后续流程报错."""
    class _Broken:
        def read_shm(self):
            raise RuntimeError("ssh down")

    assert bs.precheck_fault(_Broken()) == ""


def test_run_scenario_refuses_fault_without_touching_device():
    """拒绝时不能做恢复/重启等任何动作, 避免把正常态机器也重启."""
    fake = _FakeSim(work_states=[4], error_type=1)
    svc = _FakeSvc("work_status_error")
    res = bs.run_scenario(fake, svc, _FakeMcu("error_battery_disconnect"),
                          bs.scenario_by_event("error_battery_high_temperture"))
    assert res["ok"] is False
    assert "battery_error_type=1" in res["reason"]
    assert fake.called == []
    assert svc.calls == []


def test_exec_reconnects_once_after_channel_closed(monkeypatch):
    """SSH channel 被设备关掉后自动重连一次, 不再整轮 10054 失败."""
    sim = bs.BatterySim("1.2.3.4")
    sim._ssh = object()
    monkeypatch.setattr(sim, "_client_alive", lambda: True)
    calls = []

    def fake_once(_client, cmd, timeout):
        calls.append(cmd)
        if len(calls) == 1:
            raise OSError(10054, "远程主机强迫关闭了一个现有的连接")
        return b"ok", ""

    monkeypatch.setattr(sim, "_exec_once", fake_once)
    monkeypatch.setattr(sim, "close", lambda: calls.append("close"))
    monkeypatch.setattr(sim, "connect", lambda: object())
    assert sim.exec("cat /tmp/x") == (b"ok", "")
    assert calls == ["cat /tmp/x", "close", "cat /tmp/x"]


def test_wait_ready_retries_until_ssh_and_status_ok(monkeypatch):
    """SSH 先断后通时继续等; carrier/app 状态都可用且连续两次成功才返回."""
    monkeypatch.setattr(bs.time, "sleep", lambda _s: None)
    states = iter([RuntimeError("ssh down"), RuntimeError("ssh down"),
                   {"temp": 30, "ntc": 1700, "work_state": 0, "error_type": 0},
                   {"temp": 30, "ntc": 1700, "work_state": 0, "error_type": 0}])

    class _Sim:
        def __init__(self):
            self.called = 0

        def read_shm(self):
            self.called += 1
            st = next(states)
            if isinstance(st, Exception):
                raise st
            return st

    class _Svc:
        def __init__(self):
            self.status = ""

        def latest(self):
            self.status = "work_status_idle"
            return {"ok": {"/CleanTask/CleanAppStatus": self.status}}

    sim = _Sim()
    svc = _Svc()
    shm = bs.wait_ready(sim, svc, timeout=30)
    assert shm["temp"] == 30
    assert sim.called == 4
