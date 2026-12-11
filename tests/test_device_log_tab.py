# -*- coding: utf-8 -*-
"""设备参数页 → 设备日志子页: 状态变化/触发事件解析与展示(不连真机)."""
import time

import pytest

from core.apos import faults
from gui.device_log_tab import DeviceLogTab


@pytest.fixture
def app():
    from PySide6.QtWidgets import QApplication
    return QApplication.instance() or QApplication([])


class FakeSvc:
    status = "work_status_charging"
    battery = 88

    def latest(self):
        return {"ok": {"/CleanTask/CleanAppStatus": {"CleanAppStatus": self.status},
                       "/BatteryBattery/BatteryLevel": self.battery}}


class FakeMcu:
    def __init__(self, lines=None):
        self.lines = lines or []

    def log_since(self, _ts):
        return [(time.time(), x) for x in self.lines]


class FakeDevice:
    connected = True

    def __init__(self, lines=None):
        self.service = FakeSvc()
        self._mcu = FakeMcu(lines)

    def shared_mcu(self):
        return self._mcu


def _text(tab, row, col):
    return tab.table.item(row, col).text()


def test_records_status_change_and_fault_event(app):
    line = ("2026/12/10 10:00:00 1307/application_frame.cpp "
            "event:error_battery_high_temperture, beep:0580")
    dev = FakeDevice([line])
    tab = DeviceLogTab(device=dev)
    tab.refresh()
    assert "充电" in tab.state_label.text()
    rows = [(tab.table.item(r, 1).text(), tab.table.item(r, 2).text(),
             tab.table.item(r, 3).text())
            for r in range(tab.table.rowCount())]
    # 首帧同时记录当前状态与调试流里的触发事件
    assert ("充电", "充电中", "work_status_charging") in rows
    assert ("报错故障", "电池充电高温报警",
            "error_battery_high_temperture") in rows
    assert "电量 88%" in tab.table.item(0, 4).text() or any(
        "电量 88%" in tab.table.item(r, 4).text()
        for r in range(tab.table.rowCount()))
    tab.timer.stop()


def test_memory_cleaner_is_memory_not_cleaning(app):
    """★ event_memory_cleaner 是内存信息, 不能因为名字带 clean 归到「清扫」
    (用户 2026-12-11)。"""
    from gui.device_log_tab import (CATEGORIES, _event_detail, event_category,
                                    event_display_name)
    assert event_category("event_memory_cleaner") == "内存"
    assert "内存" in CATEGORIES
    assert event_display_name("event_memory_cleaner", "") == "内存信息"
    line = ("2026/12/11 08:55:23 1213/autopack_manage I/event_memory_cleaner: "
            "Current memory free 18044KB, Memory cleaner 11980KB")
    assert "剩余内存 18044KB" in _event_detail(line)
    dev = FakeDevice([line])
    tab = DeviceLogTab(device=dev)
    tab.refresh()
    rows = [(tab.table.item(r, 1).text(), tab.table.item(r, 2).text(),
             tab.table.item(r, 3).text())
            for r in range(tab.table.rowCount())]
    assert ("内存", "内存信息", "event_memory_cleaner") in rows
    assert not any(cat == "清扫" and "memory" in raw
                   for cat, _n, raw in rows)
    tab.timer.stop()


def test_status_categories_and_filter(app):
    dev = FakeDevice()
    tab = DeviceLogTab(device=dev)
    dev.service.status = "work_status_wash_mop"
    tab.refresh()
    dev.service.status = "work_status_dry_mop"
    tab.refresh()
    assert _text(tab, 0, 1) == "烘干"
    assert _text(tab, 1, 1) == "洗拖布"
    tab.filter_combo.setCurrentText("洗拖布")
    assert tab.table.rowCount() == 1
    assert _text(tab, 0, 1) == "洗拖布"
    tab.timer.stop()


def test_event_dedup_and_internal_events_skipped(app):
    lines = ["... event:error_fan_stuck ...",
             "... event:error_fan_stuck ...",
             "... event:slam_node_stop ..."]
    tab = DeviceLogTab(device=FakeDevice(lines))
    tab.refresh()
    names = [tab.table.item(r, 3).text()
             for r in range(tab.table.rowCount())]
    assert names.count("error_fan_stuck") == 1
    assert "slam_node_stop" not in names
    tab.timer.stop()


def test_pause_and_clear(app):
    dev = FakeDevice(["... event:error_fan_stuck ..."])
    tab = DeviceLogTab(device=dev)
    tab.refresh()
    tab._toggle_pause()
    tab._clear()
    tab.refresh()
    assert tab.table.rowCount() == 0
    tab._toggle_pause()
    tab.refresh()
    assert tab.table.rowCount() >= 1
    tab.timer.stop()


def test_full_charging_is_mansdian(app):
    dev = FakeDevice()
    dev.service.status = "work_status_full_charging"
    tab = DeviceLogTab(device=dev)
    tab.refresh()
    assert _text(tab, 0, 1) == "充电"
    assert _text(tab, 0, 2) == "满电状态"
    tab.timer.stop()


def test_back_charge_keeps_recharge_category(app):
    dev = FakeDevice()
    dev.service.status = "work_status_back_charge"
    tab = DeviceLogTab(device=dev)
    tab.refresh()
    assert _text(tab, 0, 1) == "回充"
    tab.timer.stop()


def test_base_station_counts_as_recharge(app):
    dev = FakeDevice()
    dev.service.status = "work_status_base_station"
    tab = DeviceLogTab(device=dev)
    tab.refresh()
    assert _text(tab, 0, 1) == "回充"
    tab.timer.stop()


def test_idle_and_scheduled_go_to_other(app):
    dev = FakeDevice(["... event:schedule_clean_start ..."])
    dev.service.status = "work_status_idle"
    tab = DeviceLogTab(device=dev)
    tab.refresh()
    rows = [(tab.table.item(r, 1).text(), tab.table.item(r, 2).text())
            for r in range(tab.table.rowCount())]
    assert ("其他", "待机") in rows
    assert any(cat == "其他" and "schedule_clean_start" in
               tab.table.item(r, 3).text()
               for r in range(tab.table.rowCount()) for cat in
               [tab.table.item(r, 1).text()])
    tab.timer.stop()


def test_clean_events_split_by_type(app):
    lines = ["... event:app_sweeper_start_total_clean ...",
             "... event:app_sweeper_start_area_clean ...",
             "... event:app_sweeper_start_segment_clean ...",
             "... event:app_sweeper_start_curpoint_clean ..."]
    tab = DeviceLogTab(device=FakeDevice(lines))
    tab.refresh()
    cats = {tab.table.item(r, 1).text()
            for r in range(tab.table.rowCount())}
    assert {"全局清扫", "划区清扫", "选区清扫", "定点清扫"} <= cats
    names = {tab.table.item(r, 2).text()
             for r in range(tab.table.rowCount())}
    assert {"开始全局清扫", "开始划区清扫",
            "开始选区清扫", "开始定点清扫"} <= names
    tab.timer.stop()


def test_clean_status_name_follows_type(app):
    dev = FakeDevice(["... event:app_sweeper_start_total_clean ..."])
    dev.service.status = "work_status_total_clean"
    tab = DeviceLogTab(device=dev)
    tab.refresh()
    rows = [(tab.table.item(r, 1).text(), tab.table.item(r, 2).text())
            for r in range(tab.table.rowCount())]
    assert ("全局清扫", "全局清扫中") in rows
    tab.timer.stop()


def test_erp_mode_events_are_shown(app):
    lines = ["... event:force_change_erp_mode, mode:enter ...",
             "... event:force_change_erp_mode, mode:exit ..."]
    tab = DeviceLogTab(device=FakeDevice(lines))
    tab.refresh()
    names = {tab.table.item(r, 2).text()
             for r in range(tab.table.rowCount())}
    assert {"进入ERP模式", "退出ERP模式"} <= names
    tab.timer.stop()


def test_parse_history_last_24h_and_utc_offset():
    from datetime import datetime
    from gui.device_log_tab import parse_history_text
    text = "\n".join([
        "2026/12/10 03:30:00 1/debug_proxy I/work_status_charging: { log : cps_change }",
        "2026/12/10 03:31:00 1/debug_proxy E/error_battery_high_temperture: null",
        "2026/12/10 03:32:00 1/application_frame event:force_change_erp_mode, mode:enter",
        "2026/12/08 00:00:00 1/debug_proxy I/work_status_idle: { log : cps_change }",
        "2026/12/10 03:33:00 1/debug_proxy I/work_status_full_charging: { log : cps_change }",
    ])
    rows = parse_history_text(text, hours=24, now=datetime(2026, 12, 10, 12, 0, 0))
    pairs = [(r["category"], r["name"]) for r in rows]
    assert ("充电", "充电中") in pairs          # 03:30 UTC -> 11:30 北京
    assert ("报错故障", "电池充电高温报警") in pairs
    assert ("其他", "进入ERP模式") in pairs
    assert ("充电", "满电状态") in pairs
    assert not any(r["time"].startswith("2026-12-08") for r in rows)


def test_clean_progress_events_are_not_logged(app):
    lines = ["... event:unclean_percent ...",
             "... event:unclean_percent ...",
             "... event:clean_percent ..."]
    tab = DeviceLogTab(device=FakeDevice(lines))
    tab.refresh()
    raws = [tab.table.item(r, 3).text()
            for r in range(tab.table.rowCount())]
    assert not any("unclean" in x or "clean_percent" in x for x in raws)
    tab.timer.stop()


def test_area_clean_done_is_not_mislabeled_as_zone(app):
    tab = DeviceLogTab(device=FakeDevice(
        ["... event:current_area_clean_done ..."]))
    tab.refresh()
    pairs = {(tab.table.item(r, 1).text(),
              tab.table.item(r, 2).text())
             for r in range(tab.table.rowCount())}
    assert ("清扫", "区域清扫完成") in pairs
    assert not any("划区" in name for _cat, name in pairs)
    tab.timer.stop()


def test_late_clean_type_event_enriches_status_row(app):
    dev = FakeDevice([])
    dev.service.status = "work_status_area_clean"
    tab = DeviceLogTab(device=dev)
    tab.refresh()
    assert ("清扫", "清扫中") in {
        (tab.table.item(r, 1).text(), tab.table.item(r, 2).text())
        for r in range(tab.table.rowCount())}
    dev._mcu.lines = ["... event:app_sweeper_start_segment_clean ..."]
    tab.refresh()
    pairs = {(tab.table.item(r, 1).text(), tab.table.item(r, 2).text())
             for r in range(tab.table.rowCount())}
    assert ("选区清扫", "选区清扫中") in pairs
    tab.timer.stop()


def test_history_clean_start_sets_type(app):
    from datetime import datetime
    from gui.device_log_tab import parse_history_text
    text = chr(10).join([
        "2026/12/10 03:30:00 1/debug_proxy I/clean_start: { areaFillType : FILL_TYPE_AUTO, areaMask : AREA_MASK_NORMAL, cleanRange : CLEAN_RANGE_AREA, cleanStartFrom : CLEAN_START_FROM_APP, cleanType : CLEAN_TYPE_SWEEP, isTimerWorkStart : false }",
        "2026/12/10 03:30:02 1/debug_proxy I/work_status_area_clean: { log : cps_change }",
    ])
    rows = parse_history_text(text, hours=24, now=datetime(2026, 12, 10, 12, 0, 0))
    pairs = {(r["category"], r["name"]) for r in rows}
    assert ("选区清扫", "开始选区清扫") in pairs
    assert ("选区清扫", "选区清扫中") in pairs


def test_live_status_enriched_from_history(app):
    dev = FakeDevice([])
    dev.service.status = "work_status_area_clean"
    tab = DeviceLogTab(device=dev)
    tab.refresh()
    tab._on_history_done([{
        "time": "2026-12-10 11:30:00", "category": "选区清扫",
        "name": "开始选区清扫", "raw": "clean_start", "detail": ""}])
    pairs = {(tab.table.item(r, 1).text(), tab.table.item(r, 2).text())
             for r in range(tab.table.rowCount())}
    assert ("选区清扫", "选区清扫中") in pairs
    tab.timer.stop()


def test_recharge_and_localization_failures_are_shown(app):
    lines = ["2026/12/10 04:00:00 1/debug_proxy I/back_charger_fail: { }",
             "2026/12/10 04:01:00 1/debug_proxy I/clean_lost_pose: { }"]
    tab = DeviceLogTab(device=FakeDevice(lines))
    tab.refresh()
    pairs = {(tab.table.item(r, 1).text(), tab.table.item(r, 3).text(),
              tab.table.item(r, 2).text())
             for r in range(tab.table.rowCount())}
    assert ("报错故障", "back_charger_fail", "回充失败事件") in pairs
    assert any(raw == "clean_lost_pose" and cat == "报错故障"
               for cat, raw, _name in pairs)
    tab.timer.stop()


def test_build_map_events_are_shown(app):
    lines = ["... event:start_build_map ...",
             "... event:build_map_done ...",
             "... event:explore_map_done ..."]
    tab = DeviceLogTab(device=FakeDevice(lines))
    tab.refresh()
    names = {tab.table.item(r, 2).text()
             for r in range(tab.table.rowCount())}
    assert "开始建图" in names
    assert names & {"建图完成"}
    tab.timer.stop()


def test_long_detail_wraps_instead_of_single_clipped_line(app):
    """长说明必须换行(用户 2026-12-10 实测 firmware_upgrade_fail 一行被截断)。

    窗口较窄时说明列放不下整行, 行高要按换行后的内容长高, 不能停在单行高度。
    """
    tab = DeviceLogTab()
    tab.resize(700, 320)
    tab.show()
    app.processEvents()
    tab._add_row("报错故障", "固件升级失败事件", "firmware_upgrade_fail",
                 "2026/12/10 06:56:41 1039/debug_proxy "
                 "I/firmware_upgrade_fail: null")
    app.processEvents()
    single = tab.table.fontMetrics().height()
    assert tab.table.rowHeight(0) > single * 1.5, (
        f"说明太长但没有换行: 行高 {tab.table.rowHeight(0)}, 单行 {single}")
    assert "firmware_upgrade_fail" in _text(tab, 0, 4)
    tab.timer.stop()


def test_config_flag_is_not_fault_event(app):
    """配置项里带 failed 的字段名不能被当成故障事件(用户 2026-12-11 实测)."""
    from gui.device_log_tab import event_ids_in_line
    line = ("12-11 14:30:0.638/SW D/go_back_station_new_structure.cpp:580 "
            "GO_BACK_STA base_station_max_dis_: 60, dust_collector_bit_: 7, "
            "is_stop_recharge_when_relocate_failed_: 1")
    assert event_ids_in_line(line) == []
    # JSON 字段 error_code 不是事件
    assert event_ids_in_line('12-11 14:30:5 debug "error_code" : 65,') == []
    # 状态行不算触发事件(由状态记录单独处理)
    assert event_ids_in_line(
        "12-11 14:30:1/debug_proxy I/work_status_charging: { log : x }") == []
    assert "back_charger_fail" in event_ids_in_line(
        "12-11 14:30:1/debug_proxy I/back_charger_fail: {}")


def test_copy_multiple_selected_rows(app):
    """设备日志支持按行多选后一次复制多行(用户 2026-12-11)."""
    from PySide6.QtWidgets import QApplication, QTableWidgetSelectionRange
    tab = DeviceLogTab()
    tab._add_row("充电", "充电中", "work_status_charging", "")
    tab._add_row("充电", "满电状态", "work_status_full_charging", "")
    tab.table.setRangeSelected(QTableWidgetSelectionRange(0, 0, 1, 4), True)
    tab._copy_current_row()
    text = QApplication.clipboard().text()
    assert "\n" in text and "work_status_charging" in text
    assert "work_status_full_charging" in text
    tab.timer.stop()


def test_fault_event_names_are_chinese():
    assert "电池充电高温" in faults.event_name("error_battery_high_temperture")
