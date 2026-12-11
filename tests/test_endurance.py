# -*- coding: utf-8 -*-
"""续航测试纯函数单测（不连设备）。"""
import os
import time

from core.endurance import (DEFAULT_COMBOS, charge_decision,
                            compute_percent_steps, compute_ten_percent,
                            parse_combos, prune_runs, render_report,
                            render_shutdown_report, shutdown_reached)


def test_compute_ten_percent_picks_crossings():
    samples = [
        {"ts": 0, "battery": 100, "clean_seconds": 0,
         "status": "work_status_total_clean"},
        {"ts": 10, "battery": 95, "clean_seconds": 10,
         "status": "work_status_total_clean"},
        {"ts": 20, "battery": 90, "clean_seconds": 20,
         "status": "work_status_total_clean"},
        {"ts": 30, "battery": 88, "clean_seconds": 30,
         "status": "work_status_total_clean"},
        {"ts": 40, "battery": 80, "clean_seconds": 40,
         "status": "work_status_total_clean"},
        {"ts": 50, "battery": 20, "clean_seconds": 50,
         "status": "work_status_back_charge"},
    ]
    ten = compute_ten_percent(samples, 100, 20)
    levels = [t["level"] for t in ten]
    assert levels == [100, 90, 80, 70, 60, 50, 40, 30, 20]
    assert ten[0]["battery"] == 100
    assert ten[1]["battery"] == 90
    assert ten[2]["battery"] == 80
    assert ten[-1]["battery"] == 20


def test_render_report_has_core_sections():
    result = {
        "title": "仅扫模式 · 吸力4", "ip": "1.2.3.4", "sn": "SN1",
        "firmware": "M 1.0", "mode": "sweepOnly", "fan_level": 4,
        "water_level": 0, "low_battery": 20, "low_battery_config": 20,
        "start_battery": 100, "start_status": "work_status_full_charging",
        "completed": True, "start_time": "2026-11-24 10:00:00",
        "end_time": "2026-11-24 12:00:00", "clean_seconds": 7200,
        "wall_seconds": 7300, "task_seconds": 7200, "return_battery": 20,
        "return_status": "work_status_back_charge", "restarts": 0,
        "ten_percent": [
            {"level": 100, "battery": 100, "ts": 0, "clean_seconds": 0,
             "status": "work_status_total_clean"},
            {"level": 90, "battery": 90, "ts": 600, "clean_seconds": 600,
             "status": "work_status_total_clean"},
        ],
        "events": [{"ts": 0, "name": "启动清扫", "detail": "fan=4"}],
        "sample_interval": 15,
        "samples": [
            {"ts": 0, "battery": 100, "status": "clean", "clean_seconds": 0,
             "fan_speed": 730, "water_level": 0, "water_on": False},
            {"ts": 60, "battery": 99, "status": "clean", "clean_seconds": 60,
             "fan_speed": 735, "water_level": 0, "water_on": False},
        ],
        "fan_changes": [{"ts": 0, "kind": "设备设置", "value": 4}],
        "mode_changes": [{"ts": 0, "value": "CLEAN_TYPE_SWEEP"}],
        "water_changes": [{"ts": 0, "kind": "用户挡位", "value": 0}],
        "water_outflows": [{"start_ts": 10, "stop_ts": 11,
                            "duration_s": 1.0, "interval_s": None,
                            "level": 0}],
        "water_sets": [{"ts": 10, "level": 0, "open_ms": 0,
                        "period_ms": 0}],
        "faults": [{"ts": 30, "event": "error_fan_stuck",
                    "status": "work_status_error", "detail": "fan stuck"}],
    }
    text = render_report(result)
    assert "续航测试报告" in text
    assert "续航时间（开始清扫→低电回充" in text
    assert "2:00:00" in text
    assert "每 10% 电量监测" in text
    assert "吸力挡位全程记录" in text
    assert "风机转速" in text
    assert "清扫模式全程记录" in text
    assert "水量挡位与出水记录" in text
    assert "故障事件" in text
    assert "error_fan_stuck" in text
    assert "start_clean_from_chg_bat_value" in text


def test_report_fault_events_show_chinese_meaning():
    """故障事件表的「中文含义」列不能直接重复英文事件名(用户 2026-11-30)。"""
    text = render_report({
        "faults": [
            {"ts": 30, "event": "error_wheel_lift_error",
             "status": "work_status_error", "detail": "x"},
            {"ts": 40, "event": "error_not_in_table",
             "status": "work_status_error", "detail": "y"},
        ],
        "events": [], "ten_percent": [], "samples": [],
    })
    # 已收录的事件显示中文
    assert "越障辅助轮异常" in text
    # 未收录的事件在中文列不重复英文, 明确标出来
    assert "未收录中文名" in text
    for line in text.splitlines():
        if line.startswith("| ") and "error_wheel_lift_error" in line:
            cols = [c.strip() for c in line.strip("|").split("|")]
            assert cols[2] == "越障辅助轮异常", cols


def test_shutdown_reached_needs_low_battery_and_offline():
    assert shutdown_reached(4, "work_status_back_charge", 60) is True
    assert shutdown_reached(4, "work_status_back_charge", 10) is False
    assert shutdown_reached(8, "work_status_back_charge", 600) is False
    # 最后一次推送停在 6% 也要能判关机（离线够久）
    assert shutdown_reached(6, "work_status_back_charge", 100) is False
    assert shutdown_reached(6, "work_status_back_charge", 200) is True
    assert shutdown_reached(15, "work_status_shutdown", 0) is True
    assert shutdown_reached(-1, "work_status_back_charge", 60) is True


def test_compute_percent_steps_20_to_5():
    samples = [
        {"ts": 0, "battery": 20}, {"ts": 600, "battery": 15},
        {"ts": 1200, "battery": 10}, {"ts": 1800, "battery": 5},
    ]
    steps = compute_percent_steps(samples, 20, 5)
    assert [s["level"] for s in steps] == list(range(20, 4, -1))
    first = steps[0]
    last = steps[-1]
    assert first["battery"] == 20 and first["elapsed"] == 0
    assert last["level"] == 5 and last["battery"] == 5
    assert last["elapsed"] == 1800


def test_render_shutdown_report_has_key_sections():
    result = {
        "ip": "1.2.3.4", "sn": "SN1", "firmware": "M 1.0",
        "start_battery": 20, "shutdown_battery": 5, "end_battery": 4,
        "start_time": "2026-11-25 10:00:00", "end_time": "2026-11-25 12:05:00",
        "shutdown_seconds": 7500, "completed": True,
        "end_reason": "低电关机（4%）", "sample_interval": 15,
        "samples": [
            {"ts": 0, "battery": 20, "status": "work_status_back_charge"},
            {"ts": 7500, "battery": 4, "status": "work_status_back_charge"},
        ],
        "percent_steps": [
            {"level": 20, "battery": 20, "ts": 0, "elapsed": 0},
            {"level": 5, "battery": 5, "ts": 7000, "elapsed": 7000},
        ],
    }
    text = render_shutdown_report(result)
    assert "低电至关机续航报告" in text
    assert "低电至关机续航" in text
    assert "125 分钟" in text
    assert "每 1% 用时" in text
    assert "低电关机（4%）" in text


def test_default_combos_cover_sweep_and_sweepmop():
    assert len(DEFAULT_COMBOS) == 8
    assert list(DEFAULT_COMBOS[:4]) == [("sweepOnly", 1, 0),
                                       ("sweepOnly", 2, 0),
                                       ("sweepOnly", 3, 0),
                                       ("sweepOnly", 4, 0)]
    assert DEFAULT_COMBOS[-1] == ("sweepMop", 4, 3)


def test_fault_event_from_log_line_formats():
    """日志里的故障事件要兼容多种打印格式, 同时忽略 error_code 字段。"""
    from core.apos.faults import fault_event_from_log_line
    assert fault_event_from_log_line(
        "Recv event_id error_wheel_lift_error") == "error_wheel_lift_error"
    assert fault_event_from_log_line(
        '"event_id": "error_physical_trapped"') == "error_physical_trapped"
    assert fault_event_from_log_line(
        "tpc:/hardware/error id:station_detergent_not_enough") == \
        "station_detergent_not_enough"
    assert fault_event_from_log_line(
        "report error_drum_telescopic_motor_stuck now") == \
        "error_drum_telescopic_motor_stuck"
    assert fault_event_from_log_line(
        "play beep error_physical_trapped") == "error_physical_trapped"
    assert fault_event_from_log_line(
        "beep: station_clean_water_pump_short") == \
        "station_clean_water_pump_short"
    assert fault_event_from_log_line(
        '{"error_code": 156, "is_error": true}') == ""
    # error_type 只是字段名, 不是故障事件(2026-12-04 实测刷屏)
    assert fault_event_from_log_line(
        '{"error_type": 3, "error_code": 0}') == ""
    assert fault_event_from_log_line("normal clean log") == ""


def test_parse_onboard_ui_builds_expect():
    """机器人 onboard_ui.json → 事件期望配置(语音号/灯效/中文名)."""
    from core.apos.faults import parse_onboard_ui
    data = {"property_set": {"event_map": {
        "/hardware/error": [
            {"event": "error_fan_stuck", "beep_action": "0640",
             "must_play": True, "rgb_ui_show": {}},
            {"event": "error_drop", "beep_action": "0741",
             "must_play": True,
             "rgb_ui_show": {"rgb_led__home": "all_off",
                             "rgb_led__start": "red_flick"}},
        ],
        "/event/onboard_ui": [
            {"event": "clean_start", "must_play": True},   # 无语音/灯效 → 跳过
            {"event": "between_10per_and_20per_charging_power",
             "rgb_ui_show": {"rgb_led__start": "red_breathing"}},
            {"event": "work_status_charging", "must_play": False,
             "rgb_ui_show": {"rgb_led__start": "white_on"}},
        ],
    }}}
    exp = parse_onboard_ui(data)
    assert exp["error_fan_stuck"]["sound"] == "0640"
    assert exp["error_fan_stuck"]["name"] == "风机卡住"
    assert exp["error_drop"]["led"]["rgb_led__start"] == "red_flick"
    assert exp["error_drop"]["led_names"]["rgb_led__home"]["effect"] == "关闭"
    assert exp["work_status_charging"]["name"] == "充电中"
    # 电量显示类事件过滤掉; 无语音/灯效的动作事件也跳过
    assert "clean_start" not in exp
    assert "between_10per_and_20per_charging_power" not in exp
    from core.apos.faults import event_name
    assert event_name("drainage_water_without_base_station_tray") == \
        "基站托盘缺失排水"


def test_robot_event_config_cache_roundtrip(monkeypatch, tmp_path):
    """机器人事件配置要落盘到本机事件库, 重启/未连接时仍可用."""
    import os
    import core.driver as drv
    from core.apos import faults
    monkeypatch.setattr(drv, "BASE_DIR", str(tmp_path))
    exp = {"error_fan_stuck": {"name": "风机卡住", "sound": "0640",
                               "led": {}, "led_names": {}}}
    path = faults.save_robot_event_config(exp, {"model": "X"})
    assert os.path.isfile(path)
    assert faults.load_cached_robot_event_config() == exp


def test_load_robot_event_config_falls_back_paths(monkeypatch):
    """老固件把配置放 /tmp/approm 时也要能读到."""
    import json
    import core.apos.map_data as md
    from core.apos import faults

    payload = json.dumps({"property_set": {"event_map": {
        "/hardware/error": [{"event": "error_fan_stuck",
                             "beep_action": "0640", "must_play": True,
                             "rgb_ui_show": {}}]}}})
    calls = []

    class _Out:
        def __init__(self, text):
            self._text = text

        def read(self):
            return self._text.encode()

    class _Client:
        def exec_command(self, cmd, timeout=8):
            calls.append(cmd)
            if "/tmp/approm/config/onboard_ui.json" in cmd:
                return None, _Out(payload), _Out("")
            return None, _Out(""), _Out("No such file")

        def close(self):
            pass

    monkeypatch.setattr(md, "_connect",
                        lambda ip, timeout: (_Client(), None))
    exp = faults.load_robot_event_config("1.2.3.4")
    assert exp["error_fan_stuck"]["sound"] == "0640"
    assert any("/tmp/approm" in c for c in calls)


def test_fault_events_in_lines_common_helper():
    """故障事件批量提取(去重、保序), 重定位/回充共用."""
    from core.apos.faults import fault_events_in_lines
    lines = ["play beep error_physical_trapped",
             "Recv event_id error_wheel_lift_error",
             "again error_physical_trapped",
             "normal clean log"]
    assert fault_events_in_lines(lines) == [
        "error_physical_trapped", "error_wheel_lift_error"]
    assert fault_events_in_lines([]) == []
    assert fault_events_in_lines(None) == []


def test_read_remote_fault_events_filters_faults(monkeypatch):
    """SSH shm 事件日志补齐: 只留故障类事件名。"""
    import io
    import core.apos.map_data as md
    from core.apos.faults import read_remote_fault_events

    class _Client:
        def exec_command(self, cmd, timeout=6):
            text = (b"error_wheel_lift_error\n"
                    b"station_detergent_not_enough\n"
                    b"go_back_mop_after_clean\n")
            return None, io.BytesIO(text), None

        def close(self):
            pass

    monkeypatch.setattr(md, "_connect", lambda ip, timeout: (_Client(), None))
    events = read_remote_fault_events("1.2.3.4")
    assert set(events) == {"error_wheel_lift_error",
                           "station_detergent_not_enough"}


def test_pump_interval_valid_excludes_pauses():
    """出水间隔只统计正常泵周期; 转场/回充/重定位等停泵段不算。"""
    from core.endurance import pump_interval_valid
    assert pump_interval_valid(3.0, 3.0, False) is True
    assert pump_interval_valid(3.0, 3.0, True) is False      # 中间停过泵
    assert pump_interval_valid(300.0, 3.0, False) is False   # 明显超周期
    assert pump_interval_valid(None, 3.0, False) is False
    assert pump_interval_valid(3.0, None, False) is True


def test_apply_water_volume_sums_increment_not_shm():
    """shm 固定 90 不能当总量; 实际出水量按 increment 累加(2026-12-02)。"""
    from core.endurance import apply_water_volume
    r = {}
    assert apply_water_volume(r, 1.503, 90) == 1.503
    assert apply_water_volume(r, 1.505, 90) == 3.008
    assert r["water_total_ml"] == 3.008
    assert r["water_shm_ml"] == 90


def test_charge_credit_only_counts_battery_rise():
    """超时预算随电量上升延长; 电量不变/下降不计入。"""
    from core.endurance import charge_credit_step
    prev, ts, credit = charge_credit_step(None, None, 50, 1000, 0.0)
    assert (prev, ts, credit) == (50, 1000, 0.0)
    # 50→51 花了 600 秒: 这 600 秒计入充电豁免
    prev, ts, credit = charge_credit_step(prev, ts, 51, 1600, credit)
    assert prev == 51 and ts == 1600 and credit == 600
    # 电量不变: 不累计
    prev, ts, credit = charge_credit_step(prev, ts, 51, 2200, credit)
    assert prev == 51 and ts == 1600 and credit == 600
    # 清扫掉电: 更新基准时间, 不计豁免
    prev, ts, credit = charge_credit_step(prev, ts, 50, 2800, credit)
    assert prev == 50 and ts == 2800 and credit == 600
    # 再次升电: 从掉电时刻起算
    prev, ts, credit = charge_credit_step(prev, ts, 51, 3400, credit)
    assert credit == 1200
    # 未知电量(-1)不参与
    prev, ts, credit = charge_credit_step(prev, ts, -1, 4000, credit)
    assert prev == 51 and ts == 3400 and credit == 1200


def test_charge_decision_attempts_three_times_then_fails():
    # 满电且不在清扫 → 可以开测
    assert charge_decision(100, "work_status_full_charging", 0, 0, 0) == "ready"
    # 电量不足但在充电/回充 → 继续等
    assert charge_decision(50, "work_status_charging", 0, 0, 0) == "wait"
    assert charge_decision(50, "work_status_back_charge", 0, 0, 0) == "wait"
    # 电量不足且不在充电/回充 → 发回充
    assert charge_decision(50, "work_status_idle", 0, 100, 0) == "attempt"
    # 已在基站上(洗拖布/集尘/烘干/对桩): 等它继续充电, 不再发 find_charger
    for base_status in ("work_status_wash_mop", "work_status_collect_dust",
                        "work_status_dry_mop", "work_status_base_station",
                        "work_status_wash_mop_pause"):
        assert charge_decision(50, base_status, 0, 100, 0) == "wait"
        assert charge_decision(50, base_status, 0, 0, 0) == "wait"
    # 未到下一次尝试时间 → 等
    assert charge_decision(50, "work_status_idle", 1, 50, 100) == "wait"
    # 已尝试 3 次仍不在充电/回充 → 失败
    assert charge_decision(50, "work_status_idle", 3, 100, 0) == "fail"
    # 100% 但还在清扫/暂停 → 可开测（调用方会先停掉旧任务再新开）
    assert charge_decision(100, "work_status_total_clean", 0, 0, 0) == "ready"
    assert charge_decision(100, "work_status_pause", 0, 0, 0) == "ready"
    # 电量/状态未知 → 等
    assert charge_decision(-1, "", 0, 0, 0) == "wait"


def test_parse_combos_accepts_short_and_full_forms():
    assert parse_combos("") is None
    assert parse_combos("sweepOnly:4,sweepMop:3:3") == [
        ("sweepOnly", 4, 0), ("sweepMop", 3, 3)]
    assert parse_combos("sweepThenMop:4:3") == [("sweepThenMop", 4, 3)]
    try:
        parse_combos("bad:1")
    except ValueError as e:
        assert "未知清扫模式" in str(e)
    else:
        raise AssertionError("should reject unknown mode")


def test_prune_runs_keeps_latest_ten(tmp_path):
    dirs = []
    for i in range(13):
        d = tmp_path / ("endurance_20260101_%06d" % i)
        d.mkdir()
        (d / "samples.csv").write_text("x", encoding="utf-8")
        os.utime(d, (1000 + i, 1000 + i))
        dirs.append(d)
    removed = prune_runs(root=str(tmp_path), keep=10)
    left = {p.name for p in tmp_path.iterdir()
            if p.name.startswith("endurance_")}
    assert removed == 3
    assert len(left) == 10
    assert dirs[0].name not in left and dirs[2].name not in left
    assert dirs[3].name in left and dirs[12].name in left


def test_prune_runs_never_deletes_protected_run(tmp_path):
    for i in range(12):
        d = tmp_path / ("endurance_suite_%02d" % i)
        d.mkdir()
        os.utime(d, (1000 + i, 1000 + i))
    oldest = str(tmp_path / "endurance_suite_00")
    prune_runs(root=str(tmp_path), keep=10, protect=[oldest])
    assert os.path.isdir(oldest)
    left = [p for p in tmp_path.iterdir()
            if p.is_dir() and p.name.startswith("endurance_suite_")]
    assert len(left) == 11


def test_prune_runs_drops_excel_older_than_kept_run(tmp_path):
    d = tmp_path / "endurance_20260101_000001"
    d.mkdir()
    os.utime(d, (5000, 5000))
    old_xlsx = tmp_path / "续航测试_旧_20250101.xlsx"
    old_xlsx.write_text("x", encoding="utf-8")
    os.utime(old_xlsx, (1000, 1000))
    new_xlsx = tmp_path / "续航测试_新_20260101.xlsx"
    new_xlsx.write_text("x", encoding="utf-8")
    os.utime(new_xlsx, (6000, 6000))
    prune_runs(root=str(tmp_path), keep=10)
    assert not old_xlsx.exists()
    assert new_xlsx.exists()


def test_keepalive_backoff_and_retry_gate(monkeypatch):
    """重连按 0/3/5 秒退避；整轮失败后 30 秒内不再重试（2026-11-26）。"""
    from core import endurance as en
    sleeps, logs = [], []
    monkeypatch.setattr(en.time, "sleep", lambda s: sleeps.append(s))

    class St:
        running = False

        def last_event(self):
            return 0

        def start(self, ip, paths, preserve=False):
            return False

    state = {}
    assert en._keepalive(St(), state, logs.append,
                         "1.2.3.4", ["/A"]) is False
    assert sleeps == [3.0, 5.0]
    assert logs[-1] == "[推送] 重连未成功，30 秒后重试"
    # 30 秒内不再重试，避免每个采样周期都去撞一次机器人会话
    assert en._keepalive(St(), state, logs.append,
                         "1.2.3.4", ["/A"]) is False
    assert logs == ["[推送] 重连未成功，30 秒后重试"]


def test_keepalive_logs_success():
    from core import endurance as en
    logs = []

    class St:
        running = False

        def last_event(self):
            return 0

        def start(self, ip, paths, preserve=False, auto_restart=False):
            return True

    state = {}
    assert en._keepalive(St(), state, logs.append,
                         "1.2.3.4", ["/A"]) is True
    assert logs == ["[推送] 数据流已重新订阅"]


def test_keepalive_waits_for_first_push_before_restart(monkeypatch):
    """刚订阅还没收到第一条推送时给宽限，不能立刻判死重启（2026-11-26）。

    否则会陷入「开流 → 立刻重启 → 又没等到第一条」的循环，电量一直是 -1。
    """
    from core import endurance as en
    logs, sleeps = [], []
    monkeypatch.setattr(en.time, "sleep", lambda s: sleeps.append(s))

    class St:
        running = True

        def last_event(self):
            return 0

        def start(self, *a, **k):
            raise AssertionError("宽限期内不应重启")

    state = {}
    assert en._keepalive(St(), state, logs.append,
                         "1.2.3.4", ["/A"]) is False
    assert not logs and not sleeps
    # 再调一次仍在宽限期内
    assert en._keepalive(St(), state, logs.append,
                         "1.2.3.4", ["/A"]) is False
    assert not logs and not sleeps


def test_keepalive_restarts_after_grace_expires(monkeypatch):
    from core import endurance as en
    import time as _t
    logs, sleeps = [], []
    monkeypatch.setattr(en.time, "sleep", lambda s: sleeps.append(s))

    class St:
        running = True

        def last_event(self):
            return 0          # 订阅很久了仍然一条推送都没有

        def start(self, ip, paths, preserve=False, auto_restart=False):
            return True

    state = {"since": _t.time() - 100}
    assert en._keepalive(St(), state, logs.append,
                         "1.2.3.4", ["/A"]) is True
    assert sleeps == []                       # 第一次就成功, 无需退避睡眠
    assert logs == ["[推送] 数据流已重新订阅"]
    assert state["since"] > _t.time() - 5      # 重连后重新计宽限


def test_keepalive_refreshes_before_restarting():
    """推送停滞先重发订阅续期, 不重建会话(用户 2026-12-04)."""
    from core import endurance as en
    import time as _t
    logs = []

    class St:
        running = True

        def last_event(self):
            return _t.time() - 200

        def refresh_subscription(self):
            return True

        def start(self, *a, **k):
            raise AssertionError("续期有效时不应重建会话")

        def read(self, *a, **k):
            return {}

    state = {"since": _t.time() - 100}
    assert en._keepalive(St(), state, logs.append,
                         "1.2.3.4", ["/A"]) is False
    assert logs[-1].startswith("[推送] 推送停滞, 已重发订阅续期")
    assert state["refresh_tries"] == 1


def test_line_ts_uses_log_time_with_clock_offset():
    """设备日志时间带机器人时钟偏差校准；间隔按行内时间计算（2026-11-26）。"""
    import time as _t
    from core.endurance import _line_ts
    now = _t.time()
    lt = _t.localtime(now + 3600)      # 机器人时钟快 1 小时
    line = "%02d-%02d %02d:%02d:%02d.000/SW D/x" % (
        lt.tm_mon, lt.tm_mday, lt.tm_hour, lt.tm_min, lt.tm_sec)
    state = {}
    ts = _line_ts(line, now, state)
    assert abs(ts - now) < 2
    lt2 = _t.localtime(now + 3603)
    line2 = "%02d-%02d %02d:%02d:%02d.000/SW D/x" % (
        lt2.tm_mon, lt2.tm_mday, lt2.tm_hour, lt2.tm_min, lt2.tm_sec)
    ts2 = _line_ts(line2, now + 3, state)
    assert abs((ts2 - ts) - 3) < 0.01


def test_pct_text_hides_unknown_battery():
    from core.endurance import _pct_text
    assert _pct_text(-1) == "未知"
    assert _pct_text(None) == "未知"
    assert _pct_text(20) == "20%"


def test_keepalive_ap_mode_prioritizes_reconnect(monkeypatch):
    """AP 共存：本工具优先，重连 0/1/2 秒，失败后 5 秒再试。"""
    from core import endurance as en
    from core.apos import test_runtime as rt
    monkeypatch.setattr(rt, "autopack_running", lambda: True)
    sleeps, logs = [], []
    monkeypatch.setattr(rt.time, "sleep", lambda s: sleeps.append(s))

    class St:
        running = False

        def last_event(self):
            return 0

        def start(self, ip, paths, preserve=False):
            return False

    state = {}
    assert en._keepalive(St(), state, logs.append,
                         "1.2.3.4", ["/A"]) is False
    assert sleeps == [1.0, 2.0]
    assert any("优先保活" in line for line in logs)
    assert "5 秒后重试" in logs[-1]
    assert state["next_try"] > time.time()


def test_stream_fresh_ap_mode_uses_shorter_window(monkeypatch):
    """AP 共存时本工具优先：更早发现断流。"""
    from core import endurance as en
    from core.apos import test_runtime as rt
    monkeypatch.setattr(rt, "autopack_running", lambda: True)

    class St:
        def __init__(self, running, last):
            self.running = running
            self._last = last

        def last_event(self):
            return self._last

    now = time.time()
    assert en._stream_fresh(St(True, now - 10)) is True
    assert en._stream_fresh(St(True, now - 25)) is False


def test_stream_fresh_only_counts_recent_events():
    """静默会话不能当成可用通道（下发挡位会假成功，2026-11-26）。"""
    import time as _t
    from core.endurance import _stream_fresh

    class St:
        def __init__(self, running, last):
            self.running = running
            self._last = last

        def last_event(self):
            return self._last

    now = _t.time()
    assert _stream_fresh(St(True, now - 5)) is True
    assert _stream_fresh(St(True, now - 30)) is False
    assert _stream_fresh(St(False, now - 1)) is False
    assert _stream_fresh(St(True, 0)) is False


def test_poke_stream_reads_at_most_every_interval(monkeypatch):
    """保活读按 interval 限频（上位机同款，防止机器人 35 秒后停推）。"""
    import time as _t
    from core.apos import test_runtime as rt

    calls = []

    class St:
        def read(self, paths, timeout_ms=0):
            calls.append((list(paths), timeout_ms))
            return {}

    clock = {"now": _t.time()}
    monkeypatch.setattr(rt.time, "time", lambda: clock["now"])
    state = {}
    rt.poke_stream(St(), ["/A"], state)
    rt.poke_stream(St(), ["/A"], state)
    assert len(calls) == 1
    clock["now"] += 25
    rt.poke_stream(St(), ["/A"], state)
    assert len(calls) == 2
    assert calls[-1] == (["/A"], 1500)


def test_plan_settings_only_sends_changes():
    """吸力/水量只在下发值变化时发送（用户 2026-11-26）。"""
    from core.endurance import plan_settings
    applied = {"mode": "sweepMop", "fan": 4, "water": 3}
    assert plan_settings(applied, "sweepMop", 4, 3) == {}
    assert plan_settings(applied, "sweepMop", 2, 3) == {"fan": 2}
    assert plan_settings(applied, "sweepMop", 4, 1) == {"water": 1}
    assert plan_settings(applied, "sweepOnly", 4, 0) == {
        "mode": "sweepOnly", "water": 0}
    # 观测到偏离时定点强制恢复
    assert plan_settings(applied, "sweepMop", 4, 3, only=("fan",)) == {"fan": 4}
    assert plan_settings(applied, "sweepMop", 4, 3, only=("water",)) == {
        "water": 3}


def test_suite_total_timeout_scales_with_combos():
    """总超时 = 每组合 8 小时 × 组合数（用户 2026-11-26）。"""
    from core.endurance import suite_total_timeout
    assert suite_total_timeout(8 * 3600, 1) == 8 * 3600
    assert suite_total_timeout(8 * 3600, 8) == 64 * 3600
    assert suite_total_timeout(0, 3) == 3          # 至少 1 秒，避免 0 预算


def test_should_interrupt_return_for_mop_with_enough_battery():
    """电量充足时, 拖地模式触发回充/回洗要打断并继续清扫(用户 2026-12-02)."""
    from core.endurance import should_interrupt_return
    assert should_interrupt_return("sweepMop", "work_status_back_charge", 80, 20)
    assert should_interrupt_return("mopOnly", "work_status_wash_mop", 80, 20)
    assert should_interrupt_return("sweepThenMop",
                                   "work_status_base_station", 80, 20)
    assert should_interrupt_return("sweepThenMop",
                                   "work_status_collect_dust", 80, 20)
    # 仅扫模式中途回充也打断(用户 2026-12-02)
    assert should_interrupt_return("sweepOnly",
                                   "work_status_back_charge", 80, 20)
    assert should_interrupt_return("sweepOnly",
                                   "work_status_go_charge", 80, 20)
    # 仅扫没有回洗, 基站/洗拖布状态不按回洗处理
    assert not should_interrupt_return("sweepOnly",
                                       "work_status_wash_mop", 80, 20)
    # 低电/接近低电阈值: 让它回充结束测试
    assert not should_interrupt_return("sweepMop",
                                       "work_status_back_charge", 21, 20)
    # 电量未知不能贸然打断
    assert not should_interrupt_return("sweepMop",
                                       "work_status_back_charge", -1, 20)
    assert not should_interrupt_return("sweepMop",
                                       "work_status_total_clean", 80, 20)


def test_should_recover_station_error_when_battery_enough():
    """基站报错/基站任务暂停且电量充足时主动恢复, 不等人工解除(2026-12-02)."""
    from core.endurance import (RESTART_STATUSES,
                                should_recover_station)
    assert should_recover_station("work_status_base_station_pause", 80, 20)
    assert should_recover_station("work_status_error", 80, 20)
    assert not should_recover_station("work_status_error", 21, 20)
    assert not should_recover_station("work_status_error", -1, 20)
    assert not should_recover_station("work_status_charging", 80, 20)
    # 恢复后要能落入“重新下发清扫”的判定集合
    assert "work_status_base_station_pause" in RESTART_STATUSES


def test_interrupt_return_sends_targeted_stop_events():
    """回充/回洗/基站任务要停对事件, 否则新清扫下不下去(2026-12-02)."""
    from core.endurance import interrupt_return

    class Svc:
        def __init__(self):
            self.events = []

        def post_event(self, topic, event):
            self.events.append((topic, event))
            return True

    svc = Svc()
    assert interrupt_return(svc, "work_status_back_charge")
    assert svc.events == [("/event/task_manager", "stop_find_charger")]

    svc = Svc()
    assert interrupt_return(svc, "work_status_wash_mop")
    assert svc.events == [("/event/onboard_ui", "stop_wash_mop"),
                          ("/event/task_manager", "stop_clean"),
                          ("/event/task_manager", "app_sweeper_stop_clean")]

    svc = Svc()
    assert interrupt_return(svc, "work_status_base_station_pause")
    assert ("/event/onboard_ui", "stop_wash_mop") in svc.events
    assert ("/event/task_manager", "stop_clean") in svc.events
    assert ("/event/task_manager", "app_sweeper_stop_clean") in svc.events


def test_station_fault_events_are_recorded():
    """基站侧报错事件也要进故障记录(之前 is_fault_event 不收)."""
    from core.endurance import is_station_fault_event
    assert is_station_fault_event("station_clean_water_pump_short")
    assert is_station_fault_event("base_station_sewage_tank_block")
    assert is_station_fault_event("station_sewage_tank_out")
    assert not is_station_fault_event("station_clean_water_tank_in")
    assert not is_station_fault_event("go_back_mop_after_clean")


def test_status_labels_cover_wash_pause_and_translate_text():
    """洗拖布暂停等状态要显示中文；只有清扫中才检查/下发挡位(2026-12-02)."""
    from core.endurance import (_status_label, can_adjust_levels,
                                translate_status_text)
    assert _status_label("work_status_wash_mop") == "洗拖布"
    assert _status_label("work_status_wash_mop_pause") == "洗拖布暂停"
    assert translate_status_text(
        "状态：work_status_wash_mop_pause") == "状态：洗拖布暂停"
    assert can_adjust_levels("work_status_total_clean") is True
    assert can_adjust_levels("work_status_back_charge") is False
    assert can_adjust_levels("work_status_wash_mop") is False


def test_water_change_dedupes_transition_duplicates():
    """转场合成记录与设备日志撞车时只留一条(2026-12-02)."""
    from core.endurance import add_water_change
    changes = []
    assert add_water_change(changes, 100, "转场", 0) is True
    assert add_water_change(changes, 101, "转场", 0) is False
    assert add_water_change(changes, 120, "清扫中", 3) is True
    assert changes[-1] == {"ts": 120, "kind": "清扫中", "value": 3}


def test_report_pump_params_only_current_level_with_volume():
    """水泵参数只显示当前挡位, 出水时间与出水量在同一张表(2026-12-02)."""
    result = {
        "title": "扫拖 · 吸力4 · 水量3", "ip": "1.2.3.4",
        "mode": "sweepMop", "fan_level": 4, "water_level": 3,
        "low_battery": 20, "completed": True,
        "start_time": "2026-12-02 10:00:00",
        "end_time": "2026-12-02 11:00:00",
        "wall_seconds": 3600, "task_seconds": 3600,
        "water_sets": [
            {"ts": 1, "level": 0, "open_ms": 0, "period_ms": 0},
            {"ts": 2, "level": 1, "open_ms": 240, "period_ms": 45240},
            {"ts": 3, "level": 3, "open_ms": 240, "period_ms": 35240},
        ],
        "water_outflows": [
            {"start_ts": 10, "duration_s": 1.0, "interval_s": None,
             "water_ml": 0.1, "total_ml": 0.1, "level": 3},
            {"start_ts": 20, "duration_s": 0.3, "interval_s": 10,
             "water_ml": 0.2, "total_ml": 0.3, "level": 3},
        ],
        "water_changes": [{"ts": 5, "kind": "转场", "value": 0}],
        "pump_adc": {"baseline": 100, "peak": 160, "rise": 60,
                     "threshold": 10, "pulses": 2, "with_rise": 1,
                     "samples": 10},
        "samples": [], "events": [], "ten_percent": [],
    }
    text = render_report(result)
    section = text.split("水泵参数与出水量（当前挡位）", 1)[1]
    section = section.split("\n\n", 2)[1]
    assert "| 3 | 240 | 35240 | 2 | 0.30 |" in section
    assert "挡位 0" not in section and "挡位 1" not in section
    assert "水泵 ADC 监测（相对空闲基线）" in text
    assert "| 空闲基线 | 100 |" in text
    assert "| 检测到上升的脉冲 | 1/2 |" in text


def test_analyze_pump_adc_uses_idle_baseline():
    """水泵 ADC 有静态偏置时按空闲基线判断, 不能只看 >0(2026-12-02)."""
    from core.endurance import analyze_pump_adc
    samples = [(0, 100), (1, 101), (2, 100),
               (10, 100), (10.5, 160), (11, 160), (20, 100)]
    r = analyze_pump_adc(samples, [(10.0, 10.6)])
    assert r["baseline"] == 100
    assert r["peak"] == 160
    assert r["rise"] == 60
    assert r["with_rise"] == 1
    # 逐脉冲结果: 每个出水窗口是否有泵 ADC 上升
    assert r["rises"] == [{"rise": 60, "peak": 160, "ok": True}]
    # 基线和峰值都很低/几乎无变化 -> 不算上升
    r2 = analyze_pump_adc([(0, 0), (10, 5)], [(10, 10.5)])
    assert r2["with_rise"] == 0
    assert r2["rises"][0]["ok"] is False
    assert analyze_pump_adc([], []) == {}


def test_wash_wait_only_for_mop_modes():
    """拖地回站洗拖布不能当成任务完成去重启（用户 2026-11-26）。"""
    from core.endurance import RETURN_DONE_STATUSES, is_wash_wait
    assert is_wash_wait("sweepMop", "work_status_back_charge") is True
    assert is_wash_wait("mopOnly", "work_status_wash_mop") is True
    assert is_wash_wait("sweepThenMop", "work_status_base_station") is True
    # 仅扫不回洗；充电/低电回充是真正的结束条件，不是回洗等待
    assert is_wash_wait("sweepOnly", "work_status_back_charge") is False
    assert is_wash_wait("sweepMop", "work_status_charging") is False
    assert is_wash_wait("sweepMop", "work_status_total_clean") is False
    assert is_wash_wait("sweepMop", "work_status_error") is False
    # 回充成功进入充电/烘干 → 立即继续新的清扫任务
    assert is_wash_wait("sweepMop", "work_status_dry_mop") is False
    assert "work_status_dry_mop" in RETURN_DONE_STATUSES
    assert "work_status_charging" in RETURN_DONE_STATUSES
    assert "work_status_full_charging" in RETURN_DONE_STATUSES


def test_endurance_report_dir_is_root_and_button_unified():
    """★ 打开的是整个续航测试报告目录, 不是最新一份报告的子目录;
    按钮统一叫「打开测试报告目录」, 且不再打印"最近一次续航报告"日志
    (用户 2026-12-11)。"""
    import pytest
    pytest.importorskip("PySide6")
    from PySide6.QtWidgets import QApplication
    from core.driver import REPORT_SUBDIRS
    from gui.endurance_page import BASE_DIR, EndurancePage
    app = QApplication.instance() or QApplication([])
    p = EndurancePage(device=None, settings=None)
    try:
        root = os.path.join(BASE_DIR, "reports", REPORT_SUBDIRS["endurance"])
        assert p.open_report_btn.text() == "打开测试报告目录"
        assert p._report_dir() == root
        p._report = os.path.join(root, "某次报告", "x.xlsx")
        assert p._report_dir() == root, "目录不跟随最新报告"
        assert "最近一次续航报告" not in p.log.toPlainText()
    finally:
        p.shutdown()
