# -*- coding: utf-8 -*-
"""故障模拟目录（首批常用项）。
机器人侧没有“直接设置故障”的属性；厂商 AutopackDebugger 的模拟按钮都是发一个
APOS 事件：

    /Common/SetCmd = {Cmd: "PostEvent",
                      Params: {Topic: ..., Event: ..., Params: {}}}

`UploadStream.post_event()` 负责发送。这里只收录首批常用、可在设备参数里观察到
变化的故障；验证通过后再按厂商的 100+ 条指令补全。
"""
import os
import re

from core.apos.event_names_cn import ONBOARD_EVENT_NAMES

#: 小组名（UI 分组用）
GROUP_HARDWARE = "硬件故障"
GROUP_SENSOR = "传感器"
GROUP_CLEAN = "清洁/水箱"
GROUP_SYSTEM = "电量与状态"

#: key -> {name, group, topic, event, hint}
FAULTS = [
    {"key": "fan_stuck", "name": "风机堵转", "group": GROUP_HARDWARE,
     "topic": "/hardware/error", "event": "error_fan_stuck"},
    {"key": "left_wheel_stuck", "name": "左轮堵转", "group": GROUP_HARDWARE,
     "topic": "/hardware/error", "event": "error_left_wheel_stuck"},
    {"key": "right_wheel_stuck", "name": "右轮堵转", "group": GROUP_HARDWARE,
     "topic": "/hardware/error", "event": "error_right_wheel_stuck"},
    {"key": "side_brush_stuck", "name": "边刷堵转", "group": GROUP_HARDWARE,
     "topic": "/hardware/error", "event": "error_side_brush_stuck"},
    {"key": "middle_brush_stuck", "name": "中刷堵转", "group": GROUP_HARDWARE,
     "topic": "/hardware/error", "event": "error_middle_brush_stuck"},
    {"key": "drop", "name": "地检异常", "group": GROUP_SENSOR,
     "topic": "/hardware/error", "event": "error_drop"},
    {"key": "collision_stuck", "name": "前撞异常", "group": GROUP_SENSOR,
     "topic": "/hardware/error", "event": "error_collision_stuck"},
    {"key": "dust_box_water_box_out", "name": "尘盒/水箱取出",
     "group": GROUP_CLEAN,
     "topic": "/event/robot_monitor", "event": "dust_box_water_box_out"},
    {"key": "water_box_empty", "name": "水箱缺水", "group": GROUP_CLEAN,
     "topic": "/hardware/error", "event": "error_water_box_empty"},
    {"key": "garbage_box_full", "name": "垃圾盒已满", "group": GROUP_CLEAN,
     "topic": "/event/onboard_ui", "event": "garbage_box_full"},
    {"key": "low_battery_clean_on_charger",
     "name": "低电量提示清洁", "group": GROUP_SYSTEM,
     "topic": "/event/onboard_ui",
     "event": "low_battery_to_clean_on_charger"},
]

_BY_KEY = {f["key"]: f for f in FAULTS}
_FAULT_EVENTS = {f["event"] for f in FAULTS}


def is_fault_event(event):
    """故障类事件：常用故障 + error_* 硬件异常 + 被困。其它业务/状态事件不算。"""
    e = str(event or "").strip()
    return (e in _FAULT_EVENTS or e.startswith("error_")
            or "trapped" in e)


def is_station_fault(event):
    """基站侧故障事件名(如 station_clean_water_pump_short)。"""
    e = str(event or "").lower()
    if "station" not in e:
        return False
    return any(k in e for k in ("error", "fault", "block", "short", "open",
                                "not_in", "out", "full", "stuck",
                                "detergent", "no_"))


#: 日志里可能出现的非事件字段(不能当故障名)
_GENERIC_ERROR_TOKENS = frozenset({
    "error", "error_code", "error_id", "error_msg", "error_time",
    "error_flag", "error_count", "error_status", "is_error",
    "has_error", "turidity_error", "error_type",
})

_EVENT_FIELD_RE = re.compile(
    r"(?:Recv event_id\s+|tpc:[^\n]*?id[:=]\s*"
    r"|[\"']?event_id[\"']?\s*[:=]\s*"
    r"|[\"']?event[\"']?\s*[:=]\s*)[\"']?([a-z][a-z0-9_]+)")


def fault_event_from_log_line(line):
    """从 7809 文本日志行提取故障事件名; 兼容多种日志格式。

    先按 event_id/event 字段取, 再兜底扫整行的 error_*/已知事件名。
    只返回故障类事件, 找不到返回 ""。
    """
    text = str(line or "")
    low = text.lower()
    for tok in _EVENT_FIELD_RE.findall(text):
        if tok in _GENERIC_ERROR_TOKENS:
            continue
        if is_fault_event(tok) or is_station_fault(tok):
            return tok
    for tok in re.findall(r"\b(error_[a-z0-9_]+)\b", low):
        if tok not in _GENERIC_ERROR_TOKENS:
            return tok
    # 蜂鸣/语音类日志行常把事件名直接拼在文本里(如 play beep error_xxx)
    if "beep" in low:
        for tok in re.findall(r"[a-z][a-z0-9_]{3,}", low):
            if tok in _GENERIC_ERROR_TOKENS or tok == "beep":
                continue
            if is_fault_event(tok) or is_station_fault(tok):
                return tok
    for tok in EVENT_NAMES:
        if (is_fault_event(tok) or is_station_fault(tok)) and tok in low:
            return tok
    return ""


def iter_fault_events(lines):
    """逐行产出 (故障事件名, 原始日志行), 供需要日志明细的调用方使用."""
    for line in lines or []:
        ev = fault_event_from_log_line(line)
        if ev:
            yield ev, line


def fault_events_in_lines(lines):
    """从一批 7809 日志行里提取故障事件名(去重、保持出现顺序)。

    重定位/回充/续航/循环清扫都要从调试流里找故障事件, 统一走这里,
    避免各自维护一份逐行匹配循环。
    """
    out = []
    for ev, _line in iter_fault_events(lines):
        if ev not in out:
            out.append(ev)
    return out


def read_remote_fault_events(ip, timeout=6):
    """SSH 读取机器人 shm 事件日志里的故障事件名。

    ★ 7809 文本流并不打印所有硬件事件(实测 /hardware/error 的
      error_wheel_lift_error 等只在 /tmp/shm/hardware_error 里), 故障状态
      能拿到但具体事件名缺失。这里用 strings 扫事件日志补齐, 只返回故障类
      事件名; SSH 不可用时返回 []。
    """
    from core.apos.map_data import _connect
    client, _err = _connect(ip, timeout)
    if client is None:
        return []
    try:
        cmd = ("strings /tmp/shm/hardware_error /tmp/shm/event_* "
               "2>/dev/null | grep -aoE '[a-z][a-z0-9_]{3,}' | sort -u")
        _in, out, _err = client.exec_command(cmd, timeout=timeout)
        text = out.read().decode("utf-8", "replace")
    except Exception:
        return []
    finally:
        try:
            client.close()
        except Exception:
            pass
    events = []
    for tok in text.split():
        if (is_fault_event(tok) or is_station_fault(tok)) \
                and tok not in events:
            events.append(tok)
    return events


def fault_event_list(expected=None):
    """AI 解析/故障验证只针对故障类事件(用户 2026-11-12)。"""
    return [p for p in presets(expected) if is_fault_event(p["event"])]

#: 厂商模拟指令里的准确主题(用户 2026-11-11：界面不再让用户选，工具自动判断)。
#: 从 AutopackDebugger 的 Simulation.PostEvent 反编译结果提取；不在表里的
#: 事件退回 infer_topic() 的按名猜测。
EVENT_TOPICS = {
    "app_sweeper_standby_timeout_go_back": "/event/onboard_ui",
    "back_charger_fail": "/event/onboard_ui",
    "back_charger_lost_pose": "/event/onboard_ui",
    "back_wash_paused": "/event/onboard_ui",
    "base_station_sewage_tank_block": "/event/onboard_ui",
    "base_station_without_dust_cover": "/event/onboard_ui",
    "charge_ok_resume_clean": "/event/onboard_ui",
    "charge_ok_resume_explore_map": "/event/onboard_ui",
    "clean_cannot_arrive": "/event/onboard_ui",
    "clean_finish": "/event/onboard_ui",
    "clean_lost_pose": "/event/onboard_ui",
    "collect_dust_done": "/event/onboard_ui",
    "collect_dust_full": "/event/onboard_ui",
    "collect_dust_no_bag": "/event/onboard_ui",
    "collect_dust_no_fan": "/event/onboard_ui",
    "distribution_network_timeout": "/event/network",
    "config_wifi_success": "/event/network",
    "config_wifi_begin": "/event/network",
    "network_config": "/event/network",
    "network_config_voice": "/event/network",
    "wifi_reset": "/event/network",
    "wifi_reset_smart_mode": "/event/network",
    "network_manager_reset_tuya_t4": "/event/network",
    "network_manager_reset_xiaomi_normal": "/event/network",
    "net_connect": "/event/onboard_ui",
    "dry_mop_fan_error": "/event/onboard_ui",
    "dust_box_water_box_out": "/event/robot_monitor",
    "enter_silent_mode": "/event/onboard_ui",
    "error_battery_discharge_high_temperature": "/hardware/error",
    "error_battery_discharge_low_temperature": "/hardware/error",
    "error_battery_disconnect": "/hardware/error",
    "error_battery_high_temperture": "/hardware/error",
    "error_battery_low_temperture": "/hardware/error",
    "error_collision_stuck": "/hardware/error",
    "error_double_rotate_rag_motor_open_short_circuit": "/hardware/error",
    "error_double_rotate_rag_motor_stuck": "/hardware/error",
    "error_drop": "/hardware/error",
    "error_fan_stuck": "/hardware/error",
    "error_front_wall_dirty": "/hardware/error",
    "error_garbage_box_full_out": "/hardware/error",
    "error_kit_arm_motor_err": "/hardware/error",
    "error_kit_fan_err": "/hardware/error",
    "error_kit_l_rotate_rag_motor_err": "/hardware/error",
    "error_kit_left_wheel_err": "/hardware/error",
    "error_kit_lidar_err": "/hardware/error",
    "error_kit_lidar_obscured": "/hardware/error",
    "error_kit_lidar_speed": "/hardware/error",
    "error_kit_lidar_stuck": "/hardware/error",
    "error_kit_lidar_tilt": "/hardware/error",
    "error_kit_line_laser_error": "/hardware/error",
    "error_kit_middle_brush_err": "/hardware/error",
    "error_kit_mop_motor_err": "/hardware/error",
    "error_kit_pwm_water_pump_err": "/hardware/error",
    "error_kit_r_rotate_rag_motor_err": "/hardware/error",
    "error_kit_right_wheel_err": "/hardware/error",
    "error_kit_rotate_rag_motor_err": "/hardware/error",
    "error_kit_side_brush_err": "/hardware/error",
    "error_kit_universal_wheel_err": "/hardware/error",
    "error_kit_vibration_motor_err": "/hardware/error",
    "error_kit_water_pump_err": "/hardware/error",
    "error_l_rotate_rag_motor_stuck": "/hardware/error",
    "error_left_wheel_stuck": "/hardware/error",
    "error_lidar_protective_cover": "/hardware/error",
    "error_line_laser_wall_follow_error": "/hardware/error",
    "error_middle_brush_not_in_place": "/hardware/error",
    "error_middle_brush_stuck": "/hardware/error",
    "error_mop_motor_stuck": "/hardware/error",
    "error_physical_trapped": "/hardware/error",
    "error_psd_dirty": "/hardware/error",
    "error_pwm_water_pump_stuck": "/hardware/error",
    "error_r_rotate_rag_motor_stuck": "/hardware/error",
    "error_right_wheel_stuck": "/hardware/error",
    "error_rocker_switch_off": "/hardware/error",
    "error_rotate_rag_motor_stuck": "/hardware/error",
    "error_sewage_tank_full": "/hardware/error",
    "error_side_brush_stuck": "/hardware/error",
    "error_side_brush_telescoping_in": "/hardware/error",
    "error_side_brush_telescoping_out": "/hardware/error",
    "error_three_in_one_mop_motor_open_short_circuit": "/hardware/error",
    "error_three_in_one_mop_motor_stuck": "/hardware/error",
    "error_tilt_do_task": "/hardware/error",
    "error_ultrasonic_carpet_err": "/hardware/error",
    "error_vibration_motor_stuck": "/hardware/error",
    "error_virtual_trapped": "/hardware/error",
    "error_water_box_empty": "/hardware/error",
    "exit_silent_mode": "/event/onboard_ui",
    "explore_map_finish_back_charger": "/event/onboard_ui",
    "firmware_upgrade_fail": "/event/onboard_ui",
    "forbid_mode_not_resume_clean": "/event/onboard_ui",
    "garbage_box_full": "/event/onboard_ui",
    "incorrect_wifi_passwd": "/event/network",
    "line_laser_avoid_obstacle_dirty": "/hardware/error",
    "line_laser_wall_follow_dirty": "/hardware/error",
    "low_bat_need_recharge": "/event/robot_monitor",
    "low_bat_poweroff": "/event/onboard_ui",
    "low_bat_time_task_disable": "/event/onboard_ui",
    "low_battery_to_clean": "/event/onboard_ui",
    "low_battery_to_clean_on_charger": "/event/onboard_ui",
    "mop_in": "/event/robot_monitor",
    "mop_out": "/event/robot_monitor",
    "opt_during_upgrade": "/event/onboard_ui",
    "pickup": "/hardware/error",
    "restart_work_and_build_map": "/event/onboard_ui",
    "restart_work_and_explore_map": "/event/onboard_ui",
    "robot_battery_temperature_error": "/hardware/error",
    "rug_start_error": "/hardware/error",
    "start_form_forbid_area": "/hardware/error",
    "station_clean_water_pump_fault": "/event/onboard_ui",
    "station_clean_water_pump_open": "/event/onboard_ui",
    "station_clean_water_pump_short": "/event/onboard_ui",
    "station_detergent_not_enough": "/event/onboard_ui",
    "station_sewage_pump_fault": "/event/onboard_ui",
    "station_sewage_pump_open": "/event/onboard_ui",
    "station_sewage_pump_short": "/event/onboard_ui",
    "station_water_valve_open": "/event/onboard_ui",
    "station_water_valve_short": "/event/onboard_ui",
    "time_task_disable": "/event/onboard_ui",
    "time_task_disable_in_silent_mode": "/event/onboard_ui",
    "time_to_work_start": "/event/onboard_ui",
    "time_total_clean_start": "/event/onboard_ui",
    "try_poweroff_on_charger": "/event/onboard_ui",
    "water_box_mop_in": "/event/robot_monitor",
    # ── 2026-12-08 从 APOSSDKHelp 补齐的 18 个 PostEvent(之前漏收) ──
    "request_save_data": "/event/autopack_manager",
    "map_segmentation_split": "/event/map_manager",
    "force_change_erp_mode": "/event/task_node",
    "start_dust_collect": "/event/task_manager",
    "start_drain": "/event/app_sweeper",
    "start_self_clean": "/event/task_manager",
    "control_start_dry_mop": "/event/app_sweeper",
    "control_stop_dry_mop": "/event/app_sweeper",
    "control_start_wash_mop": "/event/app_sweeper",
    "control_stop_wash_mop": "/event/app_sweeper",
    "app_sweeper_start_disassemble_mop": "/event/task_manager",
    "force_pattern_clean_type": "/event/component_ctrl",
    "change_dry_mop_duration": "/event/component_ctrl",
    "change_wash_mop_period": "/event/component_ctrl",
    "change_wash_mop_temp": "/event/component_ctrl",
    "change_dust_params": "/event/app_sweeper",
    "app_sweeper_set_rewash_mode_switch": "/event/component_ctrl",
    "control_add_water": "/event/onboard_ui",
}

#: 带参数的 PostEvent: 事件 -> {参数名: 类型}。厂商 SDK 里这些参数是必填的,
#: 只发事件名设备不会执行(2026-12-08 从 APOSSDKHelp 方法体提取)。
EVENT_PARAM_SCHEMA = {
    "request_save_data": {"node_name": "string"},
    "map_segmentation_split": {"splitVal": "int", "pointX1": "int",
                               "pointY1": "int", "pointX2": "int",
                               "pointY2": "int"},
    "force_change_erp_mode": {"mode": "string"},
    "start_dust_collect": {"is_open_dust_collect": "bool",
                           "is_dust_collect_keyboard_active": "bool"},
    "force_pattern_clean_type": {"clean_type": "string"},
    "change_dry_mop_duration": {"data": "int"},
    "change_wash_mop_period": {"data": "int"},
    "change_wash_mop_temp": {"data": "int"},
    "change_dust_params": {"need_dust_collect_time": "int"},
    "app_sweeper_set_rewash_mode_switch": {"switch": "bool"},
    "control_add_water": {"AddWaterControl": "int"},
}

#: 参数有安全默认值的, 界面上直接触发时自动带上; 其余需要人工填参数。
EVENT_DEFAULT_PARAMS = {
    "start_dust_collect": {"is_open_dust_collect": True,
                           "is_dust_collect_keyboard_active": False},
    "force_change_erp_mode": {"mode": "enter"},
    "app_sweeper_set_rewash_mode_switch": {"switch": True},
    "control_add_water": {"AddWaterControl": 7},
}


#: 「模拟故障事件」按钮先放的电池保护事件(用户 2026-12-09)。
#: 具体触发方式后续确定, 先固定清单供界面/测试使用。
BATTERY_PROTECTION_EVENTS = (
    ("error_battery_high_temperture", "电池充电高温"),
    ("error_battery_low_temperture", "电池充电低温"),
    ("error_battery_discharge_high_temperature", "电池放电高温"),
    ("error_battery_discharge_low_temperature", "电池放电低温"),
)


def default_event_params(event):
    """触发事件时自动携带的参数(没有参数返回 {})。"""
    return dict(EVENT_DEFAULT_PARAMS.get(str(event or "").strip()) or {})


def event_param_schema(event):
    """该事件需要哪些参数; 没有参数返回 {}。"""
    return dict(EVENT_PARAM_SCHEMA.get(str(event or "").strip()) or {})


_LED_KEYS = ("rgb_led__home", "rgb_led__start", "rgb_led__power",
             "rgb_led__error", "rgb_led__ring")


#: 设备实际处理时可能换成另一个事件名播报/亮灯(实测 2026-11-12)
EVENT_ALIASES = {
    "low_bat_need_recharge": ("low_battery_find_charger",),
}


def parse_verification(lines, event):
    """从设备日志里解析某故障的语音序号/灯显/故障码。

    lines: [(ts, text)]（McuStream.log_since 的返回）。
    返回 {beep, led: {key: effect}, code, matched: [相关日志行]}。
    """
    import re
    beep = None
    file_beep = None          # fileName: 0923.mp3 —— 仅兜底, beep 优先
    code = None               # 数字故障码(优先)
    code_alt = None           # E_xxx / error_code 兜底
    push_codes = []           # NP 日志 "Push alert: 840" —— ZY2L 的数字故障码
    first_match_ts = None
    led = {}
    # ★ ZY2L 等固件: 事件本身没有灯显数据(`<LedWrite> event_id: error_x
    #   data: {}`), 真正点灯的是随后的 work_status_error 状态灯显块
    #   (2026-12-11 真机日志实测: error_fan_stuck → work_status_error
    #    red_flick)。单独收集, 本事件自己的灯显为空时兜底使用。
    status_led = {}
    in_status_block = False
    await_status_ts = None    # 本事件开始处理灯显的时间(之后 3 秒内的状态灯显归它)
    matched = []
    evidence = []
    in_led_block = False
    # 精确匹配事件名, 避免 charging 命中 work_status_charging 这类干扰;
    # 同时接受设备实际响应时使用的别名事件(如 low_bat_need_recharge →
    # low_battery_find_charger 才有播报/灯显)。
    names = [str(event)] + list(EVENT_ALIASES.get(str(event), ()))
    ev_re = re.compile(
        r"(?<![A-Za-z0-9_])(?:" + "|".join(re.escape(n) for n in names)
        + r")(?![A-Za-z0-9_])")
    for _ts, line in lines:
        low = line.lower()
        # ZY2L 的数字故障码在 NP 日志里: `Push alert: 840`; 这行不带事件名,
        # 先收集 (收到时间, 数字), 循环结束后按"本事件首次出现之后"取第一条
        m_push = re.search(r"push\s*alert\s*:\s*(\d+)", line, re.I)
        if m_push:
            push_codes.append((_ts, m_push.group(1), line))
        # 本事件刚处理完灯显 → 随后 3 秒内的 work_status_* 灯显块就是它的灯效
        # (ZY2L: 事件自身 data:{}，真正点灯的状态事件跟在后面)
        m_status = re.search(r"event_id:\s*(work_status_\w+)", line)
        if (await_status_ts is not None and m_status
                and any(k in low for k in ("ledwrite", "led_show_base",
                                           "lights_effect_set"))):
            if _ts <= await_status_ts + 3.0:
                _parse_led_line(line, status_led)
                evidence.append(line)
                # data:{} 没有续行; 有 data: { 才开块等 JSON 续行
                in_status_block = "data: {}" not in line
                in_led_block = False
            await_status_ts = None
            continue
        if ev_re.search(line):
            if first_match_ts is None:
                first_match_ts = _ts
            matched.append(line)
            if ("ledpreprocess" in low or "led_show_base" in low
                    or "ledwrite" in low):
                await_status_ts = _ts
            # 只保留能说明"事件名/语音/灯显/故障码"的日志行; 过滤 id/JSON 回声
            if ("application_frame" in low
                    or "led_show_base" in low or "rgb_led" in low
                    or "musicplay" in low or "filename:" in low
                    or "code=" in low or "keylog" in low
                    or "last_error_msg" in low or "error_code" in low
                    or "push alert" in low):
                evidence.append(line)
            # 只解析**本事件**的灯显, 避免上一条事件/状态恢复的灯显串进来
            if any(k in line for k in ("led_show_base", "rgb_led",
                                       "lights_effect_set", "RGB LED")):
                _parse_led_line(line, led)
            # 灯显明细是后续几行 JSON: data: { / "rgb_led__home" : "white1_breathing"
            if "led_show_base" in low and "data:" in low:
                in_led_block = True
            # 两种固件日志都见过: `beep:066` / `beep: 0923` / `beep:`(空)
            m = re.search(r"beep:\s*(\d+)", line)
            if m and beep is None:
                beep = m.group(1)
            # 语音号也可能只出现在音乐播放行; 先记下, 最后没有 beep 才用它
            m = re.search(r"fileName:\s*(\d+)\.mp3", line)
            if m and file_beep is None:
                file_beep = m.group(1)
            # 故障码: 先认数字 `code=926`; 有的项目/固件(ZY2L)不打数字,
            # 只在 NP 日志里报 `last_error_msg = E_SUCTIONFAN_ERROR` —— 这就是
            # AP 上位机显示的故障码, 必须兜底解析, 否则 ZY2L 永远是空(用户 2026-12-10)
            m = re.search(r"code=(\d+)", line)
            if m and code is None:
                code = m.group(1)
            if code_alt is None:
                m = re.search(r"error_?code\s*[:=]\s*([A-Za-z0-9_]+)",
                              line, re.I)
                if not m:
                    m = re.search(r"last_error_msg\s*=\s*([A-Za-z0-9_]+)",
                                  line, re.I)
                if m:
                    code_alt = m.group(1)
        elif in_status_block:
            # 状态灯显块(data: { 之后的几行 JSON)没有事件名;
            # 块内还夹着 LedPreProcess/LedWrite 前导行, 不能直接当结束
            if re.search(r'"rgb_led__\w+"\s*:\s*"', line):
                evidence.append(line)
                _parse_led_line(line, status_led)
            elif ("ledpreprocess" in low or "led_show_base" in low
                  or "ledwrite" in low):
                pass        # 状态块自身的说明行(LedPreProcess / LedWrite)
            elif ('"rgb_led__' in line or line.strip().startswith("}")
                  or "-->>" in line or "event_id:" in low):
                in_status_block = False
        elif in_led_block:
            # 灯显 JSON 的续行没有事件名, 但它们就是该事件的灯显参数
            if re.search(r'"rgb_led__\w+"\s*:\s*"', line):
                evidence.append(line)
                _parse_led_line(line, led)
            else:
                in_led_block = False
    # Push alert 按"本事件首次出现之后的第一条"取, 避免把窗口里前一条事件的
    # 推送码算进来; 事件名一次都没匹配到时, 只有窗口内唯一一条才采用
    push_code = None
    if push_codes and first_match_ts is not None:
        # ★ 只有事件名真的匹配到, 才能把窗口内的 Push alert 归给它; 否则一条
        #   无关告警会被当成目标事件已触发(电池模拟等会假通过)。
        for ts, num, line in push_codes:
            if ts >= first_match_ts:
                push_code, push_line = num, line
                break
        if push_code is not None:
            evidence.append(push_line)
    # 事件自身没有灯显数据时, 用随后的状态灯显块兜底(ZY2L 实测行为)
    if not led and status_led:
        led = dict(status_led)
    return {"beep": beep or file_beep, "led": led,
            "code": code or push_code or code_alt,
            "matched": matched[-8:], "evidence": evidence[-12:]}


def _parse_led_line(line, led):
    """解析一行里的灯效键值(仅在该事件的灯显块里调用)。"""
    import re
    for key in _LED_KEYS:
        m = re.search(r'"%s"\s*:\s*"([^"]*)"' % key, line)
        if m and m.group(1) and key not in led:
            led[key] = m.group(1)
    if "RGB LED show_mode" in line and "show" not in led:
        led["show"] = line.strip()[-80:]


def other_event_responses(lines, event, aliases=()):
    """时间窗内其它事件的播报, 用于解释“触发后没捕获到本事件”。

    返回 {event_name: beep}（只统计 application_frame/MusicPlay 的播报行）。
    """
    import re
    known = {str(event)} | set(aliases or ())
    known |= set(EVENT_ALIASES.get(str(event), ()))
    out = {}
    for _ts, line in lines:
        low = line.lower()
        if "application_frame" not in low and "musicplay" not in low:
            continue
        m = re.search(r"event(?:_id)?:?\s*([A-Za-z0-9_]+)", line)
        if not m:
            continue
        name = m.group(1)
        if name in known:
            continue
        b = re.search(r"beep:\s*(\d+)", line)
        f = re.search(r"fileName:\s*(\d+)\.mp3", line)
        beep = (b.group(1) if b else (f.group(1) if f else ""))
        if beep and name not in out:
            out[name] = beep
    return out


def highlight_log_line(line):
    """日志行转 RichText：事件名/语音序号/灯显/故障码加颜色（其余保持原样）。

    用户 2026-11-11：日志里对应的参数内容要标记出来。
    """
    import html
    import re
    s = html.escape(str(line or ""))

    def mark(pattern, color):
        nonlocal s

        def repl(m):
            return (f'<span style="color:{color};font-weight:600">'
                    f'{m.group(0)}</span>')

        s = re.sub(pattern, repl, s)

    mark(r"event(?:_id)?:?\s*[A-Za-z0-9_]+", "#2563eb")   # 事件名
    mark(r"beep:\s*\d+", "#d97706")                        # 语音序号
    mark(r"fileName:\s*\d+\.mp3", "#d97706")               # 语音文件兜底
    mark(r"&quot;rgb_led__\w+&quot;\s*:\s*&quot;\w+&quot;",
         "#7c3aed")                                        # 灯显
    mark(r"code=\d+", "#dc2626")                           # 故障码
    # ZY2L: 数字故障码在 NP 推送日志里; E_xxx 是同一故障的字符串码
    mark(r"(?i)push\s*alert:\s*\d+", "#dc2626")
    mark(r"last_error_msg\s*=\s*[A-Za-z0-9_]+", "#dc2626")
    return s


def load_event_config(path):
    """读取出包的事件配置 JSON → {identifier: {name,sound,led}}。

    配置里每个事件: sound.identifier 是期望语音序号; rgb_hardware_function_set
    给出各灯设备(rgb_led__start/home) 的期望灯效。
    """
    import json
    with open(path, encoding="utf-8") as f:
        data = json.load(f)
    out = {}
    for item in data if isinstance(data, list) else []:
        if not isinstance(item, dict):
            continue
        ident = str(item.get("identifier") or "").strip()
        if not ident:
            continue
        led = {}
        led_names = {}
        for dev in item.get("rgb_hardware_function_set") or []:
            if not isinstance(dev, dict):
                continue
            effect_obj = dev.get("rgb_light_effect") or {}
            effect = effect_obj.get("identifier")
            dev_id = dev.get("identifier")
            if dev_id and effect:
                led[dev_id] = effect
                led_names[dev_id] = {
                    "device": str(dev.get("name") or dev_id),
                    "effect": str(effect_obj.get("name") or effect),
                    "effect_id": effect,
                }
        out[ident] = {
            "name": str(item.get("name") or ident),
            "sound": str((item.get("sound") or {}).get("identifier") or ""),
            "led": led,
            "led_names": led_names,
        }
    return out


#: 机器人灯效标识 → 中文(显示用; HS4 词表有更准确的名字时仍以词表为准)
EFFECT_NAMES = {
    "all_off": "关闭",
    "white_on": "白灯常亮", "white_flick": "白灯快闪",
    "white_slow_flick": "白灯慢闪", "white_breathing": "白灯呼吸",
    "white_slow_3": "白灯慢闪3次", "white_flick_3": "白灯快闪3次",
    "red_on": "红灯常亮", "red_flick": "红灯快闪",
    "red_breathing": "红灯呼吸", "red_slow_flick": "红灯慢闪",
    "red_flick_3": "红灯快闪3次", "red_alt_3": "红灯交替闪3次",
    "blue_flick": "蓝灯快闪", "blue_slow_flick": "蓝灯慢闪",
    "pink_on": "粉灯常亮", "pink_flick": "粉灯快闪",
}

_COLOR_NAMES = {
    "white": "白灯", "red": "红灯", "green": "绿灯", "blue": "蓝灯",
    "yellow": "黄灯", "pink": "粉灯", "purple": "紫灯", "orange": "橙灯",
    "cyan": "青灯",
}
_MODE_NAMES = {
    "on": "常亮", "off": "关闭", "flick": "快闪", "slow_flick": "慢闪",
    "slow": "慢闪", "breathing": "呼吸", "slow_breathing": "慢呼吸",
    "alt": "交替闪",
}


def effect_name(effect):
    """灯效 identifier → 中文; 兼容白灯有多个灯珠(white1/white2/white3)。

    例: white1_on → 白灯常亮、red_flick_3 → 红灯快闪3次、
        white1_on_3s → 白灯常亮3秒。
    """
    e = str(effect or "").strip()
    if not e:
        return ""
    if e in EFFECT_NAMES:
        return EFFECT_NAMES[e]
    m = re.match(r"([a-z]+)\d*(?:_(.+))?$", e)
    if not m:
        return e
    color = _COLOR_NAMES.get(m.group(1))
    if not color:
        return e
    rest = m.group(2) or ""
    mode_m = re.match(
        r"(on|off|flick|slow_flick|slow|breathing|slow_breathing|alt)"
        r"(?:_(\d+)(s?))?$", rest)
    if not mode_m:
        return e
    text = color + _MODE_NAMES.get(mode_m.group(1), mode_m.group(1))
    if mode_m.group(2):
        unit = "秒" if mode_m.group(3) == "s" else "次"
        text += mode_m.group(2) + unit
    return text


def parse_onboard_ui(data):
    """机器人 `/oem/bin/app/config/onboard_ui.json` → 事件期望配置。

    用户 2026-12-08: 不再依赖手动传 AP 事件配置, 优先用机器人内部
    `event_map`(每条事件带 beep_action 语音号 + rgb_ui_show 灯效)。
    返回结构与 load_event_config 一致: {event: {name,sound,led,led_names,...}}。
    """
    ps = (data or {}).get("property_set") or {}
    em = ps.get("event_map") or {}
    from core.apos.status import status_label
    out = {}
    for topic, items in em.items():
        for it in items or []:
            if not isinstance(it, dict):
                continue
            ev = str(it.get("event") or "").strip()
            if not ev:
                continue
            # 电量显示类事件(10% 一档的充电电量灯效)不是灯显语音测试项, 过滤
            if re.match(r"between_\d+per_and_\d+per_charging_power$", ev):
                continue
            sound = str(it.get("beep_action") or "").strip()
            raw_led = it.get("rgb_ui_show") or {}
            led = {str(k): str(v) for k, v in raw_led.items() if v}
            if not sound and not led:
                # 与灯显语音无关的动作事件, 不进验证清单
                continue
            name = ONBOARD_EVENT_NAMES.get(ev)
            if not name and ev.startswith("work_status_"):
                name = status_label(ev) or ev
            if not name:
                name = event_name(ev) or ev
            info = out.setdefault(ev, {
                "name": name, "sound": "", "led": {}, "led_names": {},
                "topic": topic, "must_play": False,
            })
            if sound and not info["sound"]:
                info["sound"] = sound
            info["must_play"] = info["must_play"] or bool(
                it.get("must_play"))
            if led:
                info["led"].update(led)
                for dev, eff in led.items():
                    info["led_names"][dev] = {
                        "device": _short_device_name("", dev),
                        "effect": effect_name(eff),
                        "effect_id": eff,
                    }
    return out


#: 不同固件/机型的 onboard_ui 路径(2026-12-08 实测: 新固件在 /oem,
#: 老固件/APK 化固件在 /tmp/approm; 前者是后者的链接/副本)
ONBOARD_UI_PATHS = (
    "/oem/bin/app/config/onboard_ui.json",
    "/tmp/approm/config/onboard_ui.json",
    "/oem/bin/approm/config/onboard_ui.json",
)


def _robot_event_cache_path():
    # 取模块属性而不是 `from ... import BASE_DIR`: 后者是模块级绑定, 测试里
    # patch core.driver.BASE_DIR 对已绑定的副本无效(见 tests/test_conftest_guard)
    from core import driver
    return os.path.join(driver.BASE_DIR, "config", "fault_events",
                        "robot_onboard_ui.json")


def save_robot_event_config(expect, meta=None):
    """把机器人事件配置写入本机事件库(跨重启/未连接时也能识别事件)."""
    import json
    import os
    import time
    path = _robot_event_cache_path()
    os.makedirs(os.path.dirname(path), exist_ok=True)
    data = {"version": 1,
            "saved_at": time.strftime("%Y-%m-%d %H:%M:%S"),
            "meta": meta or {},
            "events": expect or {}}
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=1)
    os.replace(tmp, path)
    return path


def load_cached_robot_event_config():
    """读取上次保存的机器人事件库; 没有/损坏返回 {}."""
    import json
    try:
        with open(_robot_event_cache_path(), encoding="utf-8") as f:
            data = json.load(f)
    except Exception:
        return {}
    events = data.get("events") if isinstance(data, dict) else None
    return events if isinstance(events, dict) else {}


def load_robot_event_config(ip, timeout=8):
    """SSH 读取机器人内部灯显语音配置, 返回事件期望配置(失败抛异常)."""
    import json

    from core.apos.map_data import _connect
    client, err = _connect(ip, timeout)
    if client is None:
        raise RuntimeError("SSH 连接失败: %s" % (err or "未知错误"))
    text = ""
    err_txt = ""
    try:
        for path in ONBOARD_UI_PATHS:
            _in, out, errf = client.exec_command(
                "cat %s 2>/dev/null" % path, timeout=timeout)
            text = out.read().decode("utf-8", "replace")
            if text.strip():
                break
            err_txt = errf.read().decode("utf-8", "replace").strip()
    finally:
        try:
            client.close()
        except Exception:
            pass
    if not text.strip():
        raise RuntimeError(
            "机器人没有找到灯显语音配置(%s): %s"
            % (" / ".join(ONBOARD_UI_PATHS), err_txt or "空文件"))
    return parse_onboard_ui(json.loads(text))


def _short_device_name(name, dev_id=""):
    """配置里是「RGB回充灯设备」这种长名; 显示时用「回充灯 / 电源灯」。"""
    if dev_id == "rgb_led__home":
        return "回充灯"
    if dev_id == "rgb_led__start":
        return "电源灯"
    s = str(name or "")
    if s.startswith("RGB"):
        s = s[3:]
    if s.endswith("设备"):
        s = s[:-2]
    return s or dev_id


def led_name_maps(expected):
    """汇总配置里的灯设备/灯效中文名: ({dev_id: 中文名}, {effect_id: 中文名})。"""
    dev_names = {}
    effect_names = {}
    for exp in (expected or {}).values():
        for dev, info in (exp.get("led_names") or {}).items():
            dev_names.setdefault(
                dev, _short_device_name(info.get("device"), dev))
            eid = str(info.get("effect_id") or "")
            cn = str(info.get("effect") or "")
            # 旧事件库/配置里 effect 可能还是原始 identifier, 用内置词表兜底
            if not cn or cn == eid:
                cn = effect_name(eid)
            effect_names.setdefault(eid, cn)
    return dev_names, effect_names


def led_display(led, expected=None):
    """{rgb_led__home: red_slow_flick} → "RGB回充灯设备=红灯慢闪"（中文）。"""
    dev_names, effect_names = led_name_maps(expected)
    # 统一顺序: 电源灯在前, 回充灯在后(用户 2026-11-16)
    order = {"rgb_led__start": 0, "rgb_led__home": 1}
    parts = []
    for dev, effect in sorted(
            (led or {}).items(),
            key=lambda kv: (order.get(kv[0], 2), str(kv[0]))):
        dev_text = (dev_names.get(dev) or _short_device_name("", dev)
                    or str(dev))
        effect_text = (effect_names.get(effect) or effect_name(effect)
                       or str(effect))
        parts.append(f"{dev_text}={effect_text}")
    return "、".join(parts)


def compare(actual, expected, event):
    """实际解析结果 vs 事件配置。返回 {ok, problems, expected}。

    ok: True=一致 / False=不一致 / None=无法判定（配置里没有该事件，
    或配置里没有配语音/灯显）。触发事件本身就是实际行为，不需要人工
    再"以实测为准"（用户 2026-11-11）。
    """
    exp = dict((expected or {}).get(event) or {})
    if not exp:
        return {"ok": None, "problems": ["AP平台未配置该事件"],
                "expected": None}
    want = exp.get("sound") or ""
    want_led = exp.get("led") or {}
    if not want and not want_led:
        # 配置里有这个事件，但没配语音/灯显（用户 2026-11-11：应显示"未配置"）
        return {"ok": None, "problems": ["AP平台未配置语音/灯显"],
                "expected": exp}
    problems = []
    got = str(actual.get("beep") or "")

    def _vno(value):
        import re
        m = re.search(r"\d+", str(value or ""))
        return int(m.group(0)) if m else None

    accepts = [want] + list(exp.get("acceptable_sounds") or [])
    accept_nos = {_vno(x) for x in accepts if _vno(x) is not None}
    want_label = "/".join(str(x) for x in accepts if str(x).strip())
    if want and _vno(got) not in accept_nos:
        problems.append(
            f"语音序号 期望 {want_label}, 实际 {got or '未捕获'}")
    want_led = exp.get("led") or {}
    got_led = actual.get("led") or {}
    dev_names, effect_names = led_name_maps(expected)
    for dev, effect in want_led.items():
        got_effect = got_led.get(dev)
        if got_effect != effect:
            dev_text = dev_names.get(dev, dev)
            want_text = effect_names.get(effect, effect)
            got_text = effect_names.get(got_effect, got_effect) or "未捕获"
            problems.append(
                f"{dev_text} 期望 {want_text}, 实际 {got_text}")
    return {"ok": not problems, "problems": problems, "expected": exp}


def infer_topic(event):
    """按事件名猜主题：厂商模拟表里没有的事件才用这个兜底。"""
    e = str(event or "").strip()
    if any(k in e for k in ("wifi", "network")):
        return "/event/network"
    if e.startswith("error") or e.startswith("pickup"):
        return "/hardware/error"
    if any(k in e for k in ("dust_box", "water_box_out", "tank")):
        return "/event/robot_monitor"
    return "/event/onboard_ui"


def topic_for(event):
    """触发某事件应使用的主题：优先厂商模拟表，其次按名猜测。

    界面不再暴露主题选择（用户 2026-11-11）：调用方只管给事件名。
    """
    e = str(event or "").strip()
    return EVENT_TOPICS.get(e) or infer_topic(e)


def has_simulation(event):
    """该事件是否有厂商给出的模拟指令(没有的话设备可能不响应 PostEvent)。"""
    return str(event or "").strip() in EVENT_TOPICS


#: 事件配置里没有中文名的事件，用这张表兜底（用户 2026-11-11：没有中文名的翻译掉）
EVENT_NAMES = {
    "app_sweeper_standby_timeout_go_back": "扫拖机待机超时回充",
    "back_charger_fail": "回充失败事件",
    "back_charger_lost_pose": "回充定位失败事件",
    "back_wash_paused": "暂停回洗拖布事件",
    "base_station_sewage_tank_block": "基站污水箱堵住事件",
    "base_station_without_dust_cover": "基站未装尘袋盖",
    "charge_ok_resume_clean": "充电已完成继续清扫事件",
    "charge_ok_resume_explore_map": "充电已完成继续探索建图事件",
    "clean_cannot_arrive": "清扫区域无法到达事件",
    "clean_finish": "清扫完成事件",
    "config_wifi_success": "连接网络成功事件",
    "config_wifi_begin": "开始配置网络事件",
    "network_config": "重置网络事件",
    "network_config_voice": "重置网络语音事件",
    "wifi_reset": "WiFi 已重置事件",
    "wifi_reset_smart_mode": "智能配网事件",
    "network_manager_reset_tuya_t4": "切换涂鸦 T4 IOT 事件",
    "network_manager_reset_xiaomi_normal": "切换米家 IOT 事件",
    "net_connect": "网络已连接事件",
    "clean_lost_pose": "清扫定位失败事件",
    "collect_dust_done": "集尘完成事件",
    "collect_dust_full": "工作站尘袋已满事件",
    "collect_dust_no_bag": "工作站未安装尘袋事件",
    "collect_dust_no_fan": "工作站风机异常事件",
    "distribution_network_timeout": "配网超时事件",
    "dry_mop_fan_error": "烘干风机故障事件",
    "dust_box_water_box_out": "尘盒水箱移除事件",
    "enter_silent_mode": "进入勿扰模式事件",
    "error_battery_discharge_high_temperature": "电池放电高温",
    "error_battery_discharge_low_temperature": "电池放电低温",
    "error_battery_disconnect": "电池未连接异常",
    "error_battery_high_temperture": "电池充电高温报警",
    "error_battery_low_temperture": "电池充电低温报警",
    "error_collision_stuck": "前撞异常",
    "error_double_rotate_rag_motor_open_short_circuit":
        "双旋转抹布电机开路或短路",
    "error_double_rotate_rag_motor_stuck": "双旋转抹布电机卡住",
    "error_drum_telescopic_motor_stuck": "滚筒伸缩电机堵转",
    "error_drop": "地检异常",
    "error_fan_stuck": "风机卡住",
    "error_front_wall_dirty": "检测到正前方避障传感器脏事件",
    "error_garbage_box_full_out": "取出已满尘盒事件",
    "error_kit_arm_motor_err": "机械臂电机异常",
    "error_kit_fan_err": "风机开路或短路",
    "error_kit_l_rotate_rag_motor_err": "左拖布开路或短路",
    "error_kit_left_wheel_err": "左轮开路或短路",
    "error_kit_lidar_err": "雷达异常事件",
    "error_kit_lidar_obscured": "雷达被遮挡事件",
    "error_kit_lidar_speed": "雷达控速异常事件",
    "error_kit_lidar_stuck": "雷达堵转事件",
    "error_kit_lidar_tilt": "开始建图倾斜报错事件",
    "error_kit_line_laser_error": "线激光串口通信异常",
    "error_kit_middle_brush_err": "中刷开路或短路",
    "error_kit_mop_motor_err": "拖布电机异常",
    "error_kit_pwm_water_pump_err": "水泵电机开路或短路",
    "error_kit_r_rotate_rag_motor_err": "右拖布开路或短路",
    "error_kit_right_wheel_err": "右轮开路或短路",
    "error_kit_rotate_rag_motor_err": "旋转拖布电机异常",
    "error_kit_side_brush_err": "边刷开路或短路",
    "error_kit_universal_wheel_err": "万向轮异常",
    "error_kit_vibration_motor_err": "振动电机异常",
    "error_kit_water_pump_err": "水泵异常",
    "error_l_rotate_rag_motor_stuck": "左拖布卡住",
    "error_left_wheel_stuck": "左轮卡住",
    "error_lidar_protective_cover": "雷达上盖异常",
    "error_line_laser_wall_follow_error": "沿墙线激光异常",
    "error_middle_brush_not_in_place": "中扫未安装到位",
    "error_middle_brush_stuck": "中刷卡住",
    "error_mop_motor_stuck": "拖布电机堵转",
    "error_physical_trapped": "机器被困事件",
    "error_psd_dirty": "沿墙传感器异常",
    "error_pwm_water_pump_stuck": "PWM 水泵堵转",
    "error_r_rotate_rag_motor_stuck": "右拖布卡住",
    "error_right_wheel_stuck": "右轮卡住",
    "error_rocker_switch_off": "请打开船型开关",
    "error_rotate_rag_motor_stuck": "旋转拖布电机堵转",
    "error_self_test_monitor_drop_false_trigger": "自检地检误触发异常",
    "error_sewage_tank_full": "污水箱已满",
    "error_side_brush_stuck": "边刷卡住",
    "error_side_brush_telescoping": "边刷伸缩异常",
    "error_side_brush_telescoping_in": "伸缩边刷无法收回",
    "error_side_brush_telescoping_out": "伸缩边刷无法外摆",
    "error_three_in_one_mop_motor_open_short_circuit":
        "三合一拖布电机开路/短路",
    "error_three_in_one_mop_motor_stuck": "三合一拖布电机堵转",
    "error_tilt_do_task": "请勿倾斜面上启动事件",
    "error_ultrasonic_carpet_err": "超声波故障",
    "error_vibration_motor_stuck": "振动电机堵转",
    "error_virtual_trapped": "机器禁区被困事件",
    "error_water_box_empty": "检测到水箱中水量不足事件",
    "error_wheel_lift_error": "越障辅助轮异常",
    "error_wheel_lift_left_open_short_circuit": "左越障辅助轮开路或短路",
    "error_wheel_lift_right_open_short_circuit": "右越障辅助轮开路或短路",
    "exit_silent_mode": "退出勿扰模式事件",
    "explore_map_finish_back_charger": "探索建图完成后回充事件",
    "firmware_upgrade_fail": "固件升级失败事件",
    "forbid_mode_not_resume_clean": "禁区模式未恢复清扫",
    "garbage_box_full": "尘盒满请清理尘盒事件",
    "incorrect_wifi_passwd": "配网验证错误事件",
    "line_laser_avoid_obstacle_dirty": "线激光避障传感器被遮挡",
    "line_laser_wall_follow_dirty": "线激光沿墙传感器被遮挡",
    "low_bat_need_recharge": "低电量请充电",
    "low_bat_poweroff": "低电关机事件",
    "low_bat_time_task_disable": "低电量定时任务禁用",
    "low_battery_to_clean": "电量太低无法启动清扫事件",
    "low_battery_to_clean_on_charger": "电量太低无法在充电桩上启动清扫事件",
    "mop_in": "拖布安装事件",
    "mop_out": "拖布移除事件",
    "opt_during_upgrade": "升级中，请勿操作事件",
    "pickup": "离地检测异常",
    "restart_work_and_build_map": "定位失败,重新建图事件",
    "restart_work_and_explore_map": "定位失败,重新探索建图事件",
    "robot_battery_temperature_error": "电池包温度异常",
    "rug_start_error": "地毯启动报错事件",
    "start_form_forbid_area": "在禁区中无法启动工作事件",
    "station_clean_water_pump_fault": "基站清水泵故障",
    "station_clean_water_pump_open": "基站清水泵开路",
    "station_clean_water_pump_short": "基站清水泵短路",
    "station_detergent_not_enough": "基站清洁液不足",
    "station_sewage_pump_fault": "基站污水泵故障",
    "station_sewage_pump_open": "基站污水泵开路",
    "station_sewage_pump_short": "基站污水泵短路",
    "station_water_valve_open": "基站电磁阀开路",
    "station_water_valve_short": "基站电磁阀短路",
    "time_task_disable": "定时任务已禁用",
    "time_task_disable_in_silent_mode": "静音模式下定时任务禁用",
    "time_to_work_start": "预约清扫开始事件",
    "time_total_clean_start": "累计清扫开始",
    "try_poweroff_on_charger": "充电桩上无法关机事件",
    "water_box_mop_in": "水箱拖布安装",
    # 2026-12-08 从 APOSSDKHelp 补的 18 个 PostEvent
    "request_save_data": "请求保存数据",
    "map_segmentation_split": "地图分区拆分",
    "force_change_erp_mode": "强制切换ERP模式",
    "start_dust_collect": "开始集尘",
    "start_drain": "开始排水",
    "start_self_clean": "开始自清洁",
    "control_start_dry_mop": "开始烘干拖布",
    "control_stop_dry_mop": "停止烘干拖布",
    "control_start_wash_mop": "开始洗拖布",
    "control_stop_wash_mop": "停止洗拖布",
    "app_sweeper_start_disassemble_mop": "开始拆卸拖布",
    "force_pattern_clean_type": "强制指定清扫类型",
    "change_dry_mop_duration": "修改烘干时长",
    "change_wash_mop_period": "修改洗拖布周期",
    "change_wash_mop_temp": "修改洗拖布水温",
    "change_dust_params": "修改集尘参数",
    "app_sweeper_set_rewash_mode_switch": "设置重洗模式开关",
    "control_add_water": "控制加水",
}


def event_name(event, expected=None):
    """事件的中文名：配置里的名称 > 内置翻译 > identifier。"""
    e = str(event or "").strip()
    info = (expected or {}).get(e) or {}
    return (str(info.get("name") or "").strip() or EVENT_NAMES.get(e)
            or ONBOARD_EVENT_NAMES.get(e) or e)


def _preset_group(event):
    """给补充事件分个类，下拉里都带分组前缀。"""
    e = str(event or "").lower()
    if "network" in e or "wifi" in e or "distribution" in e:
        return "网络与配网"
    if "trapped" in e:            # 机器被困属于状态类, 不是硬件故障
        return "状态故障"
    if (e.startswith("error") or "dirty" in e or "trapped" in e
            or "stuck" in e or "lidar" in e):
        return GROUP_HARDWARE
    if any(k in e for k in ("dust", "mop", "water", "tank", "station",
                            "clean", "wash", "rag", "brush", "collect",
                            "dry", "detergent", "pump", "sewage", "valve")):
        return GROUP_CLEAN
    if (e.startswith(("low_bat", "charge", "back_charger", "try_poweroff"))
            or "battery" in e):
        return GROUP_SYSTEM
    return "状态与任务"


def presets(expected=None):
    """「常用故障」下拉的全部条目：先列常用项，再补厂商模拟指令里的其它事件。

    返回 [{label, event, group, name}]；配置里有中文名就用中文名，
    否则用内置翻译（用户 2026-11-11：剩下的也补齐）。
    """
    out = []
    seen = set()
    for f in FAULTS:
        out.append({"label": f'{f["group"]} · {f["name"]}',
                    "event": f["event"], "group": f["group"],
                    "name": f["name"]})
        seen.add(f["event"])
    extra = []
    for event in sorted(EVENT_TOPICS):
        if event in seen:
            continue
        info = (expected or {}).get(event) or {}
        name = str(info.get("name") or "").strip() or EVENT_NAMES.get(event) \
            or event
        group = _preset_group(event)
        extra.append({"label": f"{group} · {name}", "event": event,
                      "group": group, "name": name})
    order = [GROUP_HARDWARE, GROUP_SENSOR, GROUP_CLEAN, GROUP_SYSTEM,
             "网络与配网", "状态故障", "状态与任务"]
    extra.sort(key=lambda p: (order.index(p["group"])
                              if p["group"] in order else len(order),
                              p["name"]))
    return out + extra


def get(key):
    """按 key 取故障定义；不存在返回 None。"""
    return _BY_KEY.get(str(key or ""))


def groups():
    """[(小组名, [fault...])]，保持 FAULTS 里的顺序。"""
    out = []
    for f in FAULTS:
        for name, items in out:
            if name == f["group"]:
                items.append(f)
                break
        else:
            out.append((f["group"], [f]))
    return out
