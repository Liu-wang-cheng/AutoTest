# -*- coding: utf-8 -*-
"""循环清扫：按组合轮换，清扫到下限电量回充，充到目标电量再继续。

用户需求（2026-11-27）：
  · 一轮完整的清扫 = 从开始清扫，直到进入充电/烘干/待机/休眠等结束状态；
  · 中途出现报错：记录事件名 + 中文含义，然后继续尝试启动清扫；
  · 连续 3 次启动后仍处于报错状态 → 结束循环清扫；
  · 可设置清扫次数，0 = 无限循环；
  · 每轮可使用不同的模式/吸力/水量（组合表轮换）。
"""
import json
import os
import re
import time
from datetime import datetime

from core.apos.faults import (event_name, iter_fault_events,
                              read_remote_fault_events)
from core.apos.service import ParamService
from core.apos.status import (CHARGING_STATUSES, CLEAN_STATUSES,
                              status_label as _status_label)
from core.apos.test_runtime import (battery as _battery,
                                    keepalive as _keepalive,
                                    open_test_io,
                                    start_preserve,
                                    status as _status,
                                    stream_fresh as _stream_fresh)
from core.driver import BASE_DIR, REPORT_SUBDIRS, test_log_path, unique_path
from core.endurance import (TASK_ACTIVE_STATUSES,
                            _abs_out_dir, _fmt_duration, _pct_text,
                            is_wash_wait, plan_settings)

#: 这些状态视为「一轮清扫结束」（用户 2026-11-27）。
#: ★ work_status_base_station 只是基站任务开始/过渡, 不算回充成功(用户 2026-12-01)。
ROUND_DONE_STATUSES = CHARGING_STATUSES | frozenset({
    "work_status_dry_mop", "work_status_idle", "work_status_dormant",
})

MAX_ERROR_RETRIES = 3

#: 只有回到基站/停稳后才允许开始下一轮（不能再在回充途中启动清扫）。
#: 烘干中(dry_mop)机器人已经到站停稳, 也算就绪(用户 2026-11-30);
#: 洗拖布(wash_mop)是正在进行的任务, 仍不在此列。
START_READY_STATUSES = CHARGING_STATUSES | frozenset({
    "work_status_idle", "work_status_dormant", "work_status_dry_mop",
})

#: 启动清扫后，进入这些状态也算“任务已接受”（扫拖会先回站洗拖布再清扫）
START_ACCEPT_STATUSES = frozenset({
    "work_status_back_charge", "work_status_go_charge",
    "work_status_base_station", "work_status_collect_dust",
    "work_status_wash_mop", "work_status_dry_mop",
})


def round_done(status):
    return status in ROUND_DONE_STATUSES


#: 执行方式: battery=按电量(到站即结束本轮); task=按清扫任务(完整任务才结束)
EXEC_MODES = {"battery": "按电量执行", "task": "按清扫任务执行"}


#: 需要持续确认的状态: 刚进入充电/烘干可能是瞬时抖动, 持续 10 秒才算进入
CONFIRM_STATUSES = frozenset({
    "work_status_charging", "work_status_full_charging",
    "work_status_dry_mop",
})
CONFIRM_SECONDS = 10.0


def status_confirmed(status, status_since, now, seconds=CONFIRM_SECONDS):
    """充电/烘干状态持续超过 seconds 才认为真正进入。"""
    if status not in CONFIRM_STATUSES:
        return True
    if not status_since:
        return False
    return now - status_since >= float(seconds)


def should_finish_round(exec_mode, status, battery, recharge_battery,
                        low_batt_return):
    """本轮是否结束。

    按电量: 只要有充电/烘干/待机等结束状态就结束。
    按任务: 低电中途回充不算结束, 要等充电后继续; 但回充失败进入待机/
    休眠说明回不去了, 本轮直接结束并开始下一个任务。
    """
    if not round_done(status):
        return False
    if status in ("work_status_idle", "work_status_dormant"):
        return True
    if (exec_mode == "task" and low_batt_return
            and status in CHARGING_STATUSES
            and 0 <= battery <= int(recharge_battery) + 2):
        return False
    return True


def start_after_failed_charge(status, battery, clean_battery,
                             recharge_battery):
    """回充失败停在待机/休眠, 且电量仍高于回充阈值时继续下一个任务。

    电量低于回充阈值属于低电回充失败, 由调用方按「重试 2 次后结束」处理。
    """
    return (status in ("work_status_idle", "work_status_dormant")
            and int(recharge_battery) <= battery < int(clean_battery))


def should_return_charge(battery, recharge_battery):
    return 0 <= battery < recharge_battery


def ready_to_start(battery, status, clean_battery):
    """电量 ≥ 清扫电量，且机器人已经回到基站/停稳，才允许开始下一轮。

    回充途中(back_charge/go_charge)、集尘/洗拖布任务中不启动，避免机器还没
    到站就被重新下发清扫；烘干中(dry_mop)已经到站停稳，可以开始。
    """
    return battery >= clean_battery and status in START_READY_STATUSES


def should_stop_existing(status):
    """开测前机器人是否还带着旧的清扫/暂停任务（需要先停掉再重开）。"""
    return status in TASK_ACTIVE_STATUSES


CLEAN_TYPE_TOTAL = "total"
CLEAN_TYPE_CURPOINT = "curpoint"      # 旧版「原地定点」(仅兼容已保存的配置)
CLEAN_TYPE_POINT = "point"            # 指定地点定点(用户 2026-11-28)
CLEAN_TYPE_ROOMS = "rooms"
CLEAN_TYPE_ZONES = "zones"

#: 定点清扫的默认方块边长(mm)与清扫遍数 —— 与 AP 上位机一致
POINT_SIDE = 1500
POINT_CLEAN_COUNT = 2


def parse_point(value):
    """定点坐标 mm: 支持 [x, y] / "x,y" / "定点(x, y)" / "(x, y)"。

    返回 [x, y] 或 []。
    """
    if isinstance(value, (list, tuple)):
        nums = list(value)
    else:
        text = re.sub(r"定点", "", str(value or ""))
        nums = [s for s in re.split(r"[,\s，()（）]+", text) if s]
    try:
        vals = [int(round(float(n))) for n in nums]
    except (TypeError, ValueError):
        return []
    return vals[:2] if len(vals) >= 2 else []


def point_area_entry(point, side=POINT_SIDE, count=POINT_CLEAN_COUNT,
                     start_id=9001):
    """定点 → 以该点为中心的方形区域条目(AP 的定点清扫就是 1.5m 见方扫 2 遍)。"""
    pt = parse_point(point)
    if not pt:
        return None
    half = max(50, int(side) // 2)   # 最小 100mm(parse_zones 下限)
    x, y = pt
    rect = [x - half, y - half, x + half, y + half]
    entry = zone_area_entries([rect], start_id=start_id)[0]
    entry["cleanCount"] = int(count)
    return entry


def parse_area_ids(value):
    """房间 ID: 支持 "1,2" / "1、2;3" / "房间1 房间2" / 列表。

    界面里显示成「房间1 房间2」(用户 2026-11-28)，这里把前缀和空白一起处理。
    """
    if isinstance(value, (list, tuple)):
        items = value
    else:
        text = re.sub(r"房间\s*", " ", str(value or ""))
        items = re.split(r"[,，、;；\s]+", text)
    out = []
    for item in items:
        try:
            n = int(str(item).strip())
        except (TypeError, ValueError):
            continue
        if n > 0 and n not in out:
            out.append(n)
    return out


def parse_zones(value):
    """划区矩形: 支持 "x1,y1,x2,y2" 列表 / "x1,y1,x2,y2;x1,y1,x2,y2" 文本。

    返回 [[x1, y1, x2, y2], ...]（毫米，左上/右下顺序已在内部归一化）。
    """
    if isinstance(value, str):
        raw = [part for part in re.split(r"[;；]", value) if part.strip()]
    elif isinstance(value, (list, tuple)):
        raw = list(value)
    else:
        raw = []
    out = []
    for item in raw:
        if isinstance(item, str):
            nums = [s for s in re.split(r"[,\s，]+", item) if s]
        else:
            nums = list(item or ())
        try:
            vals = [int(round(float(n))) for n in nums]
        except (TypeError, ValueError):
            continue
        if len(vals) != 4:
            continue
        x1, y1, x2, y2 = vals
        rect = [min(x1, x2), min(y1, y2), max(x1, x2), max(y1, y2)]
        if rect[2] - rect[0] < 100 or rect[3] - rect[1] < 100:
            continue        # 太小(小于 10cm)的区域机器人会忽略
        out.append(rect)
    return out


def combo_parts(combo):
    """(mode, fan, water, clean_type, area) —— 兼容旧三元组。

    area: 选区=房间 ID 列表; 划区=矩形列表; 定点=[x, y]; 其它=[]。
    """
    values = list(combo or ())
    values += [None] * (5 - len(values))
    mode, fan, water, ctype, area = values[:5]
    ctype = ctype or CLEAN_TYPE_TOTAL
    if ctype == CLEAN_TYPE_ZONES:
        return (mode, fan, water, ctype, parse_zones(area))
    if ctype in (CLEAN_TYPE_POINT, CLEAN_TYPE_CURPOINT):
        return (mode, fan, water, CLEAN_TYPE_POINT, parse_point(area))
    return (mode, fan, water, ctype, parse_area_ids(area))


def combo_label(combo):
    mode, fan, water, ctype, area = combo_parts(combo)
    text = "%s 吸力%s 水量%s" % (mode, fan, water)
    if ctype == CLEAN_TYPE_POINT:
        text += ("（定点 %d,%d）" % tuple(area) if area else "（未选定点）")
    elif ctype == CLEAN_TYPE_ROOMS:
        text += "（选区 %s）" % ",".join(str(x) for x in area)
    elif ctype == CLEAN_TYPE_ZONES:
        text += "（划区 %d 个）" % len(area)
    return text


def zone_area_entries(zones, start_id=9001):
    """矩形 → `/MapData/SetAreaInfo` 的 Areainfo 条目（AP 上位机同格式）。

    ★ id 用 9001 起（真机验证 2026-11-28）：AP 上位机临时区用 1，会和房间
      分段 id 撞；9001+ 机器人照样接受，`AreaIds` 下发也只命中 areaValue。
    """
    entries = []
    for i, zone in enumerate(parse_zones(zones)):
        x1, y1, x2, y2 = zone
        entries.append({
            "id": start_id + i,
            "cleanCount": 1,
            "vertexs": [[x1, y1], [x2, y1], [x2, y2], [x1, y2]],
        })
    return entries


def next_combo(combos, index):
    """按顺序取下一个组合（多组合轮换）。"""
    if not combos:
        return None
    return combos[index % len(combos)]


def _now():
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def _fault_cn(event):
    try:
        return event_name(event) or event
    except Exception:
        return event


#: 固件写出的清扫进度(AP 上位机同款): cleanedArea/cleanTimeSec/drawingMapArea
CLEAN_PROGRESS_PATHS = (
    "/tmp/run/last_record/map_cleaning_progress.json",
    "/userdata/run/last_record/map_cleaning_progress.json",
)


def parse_clean_progress(text, state):
    """解析清扫进度 JSON; 有字段就更新 state, 返回是否有更新."""
    import json
    try:
        data = json.loads(str(text or ""))
    except (TypeError, ValueError):
        return False
    if not isinstance(data, dict):
        return False
    updated = False
    area = data.get("cleanedArea")
    if isinstance(area, (int, float)):
        state["clean_m2"] = round(float(area), 2)
        updated = True
    secs = data.get("cleanTimeSec")
    if isinstance(secs, (int, float)):
        state["device_seconds"] = int(secs)
        updated = True
    draw = (data.get("drawingMapArea") or data.get("slamArea")
            or data.get("mapArea"))
    if isinstance(draw, (int, float)):
        state["slam_m2"] = round(float(draw), 2)
        updated = True
    return updated


def read_clean_progress(st, state, timeout_ms=1500):
    """用 SDK 文件读取轮询清扫进度(2 秒一次); 文件不存在返回 False."""
    reader = getattr(st, "read_file_bytes", None)
    if not callable(reader):
        return False
    for path in CLEAN_PROGRESS_PATHS:
        try:
            raw = reader(path, timeout_ms=int(timeout_ms))
        except Exception:
            continue
        if not raw:
            continue
        text = raw.decode("utf-8", "replace") if isinstance(raw, bytes) else raw
        if parse_clean_progress(text, state):
            return True
    return False


def parse_clean_area_line(line, state):
    """从机器人日志解析清扫面积, 更新 state 并返回是否有新数据。

    `get unclean area = 11.157500` 是剩余面积(m²);
    `unclean_area=[1115] total_area=[83] unclean_area_percent_=[11]`
    中 unclean 以 0.01m² 为单位, total 为整数 m²。
    """
    updated = False
    m = re.search(r"get unclean area\s*=\s*([\d.]+)", line)
    if m:
        try:
            state["unclean_m2"] = round(float(m.group(1)), 2)
            updated = True
        except ValueError:
            pass
    m = re.search(
        r"unclean_area=\[(\d+)\]\s+total_area=\[(\d+)\]"
        r"\s+unclean_area_percent_=\[(\d+)\]", line)
    if m:
        try:
            unclean = int(m.group(1)) / 100.0
            total = float(int(m.group(2)))
            percent = int(m.group(3))
            # ★ 部分固件的 total_area 不是平方米(实测 10.21: unclean=20.3,
            #   total_area=[3], percent=87 → total-unclean 为负, 面积恒 0)。
            #   优先用百分比反算总面积; 百分比无效时才信 total_area。
            if total <= 0 or total <= unclean:
                # total_area 不可信(实测 10.21: total=[3], unclean=20.3) →
                # 用百分比反算; 百分比也没有才退回 unclean(面积为 0)
                total = (round(unclean * 100.0 / percent, 2)
                         if percent > 0 else unclean)
            state.update(unclean_m2=round(unclean, 2), total_m2=total,
                         percent=percent,
                         clean_m2=round(max(0.0, total - unclean), 2))
            updated = True
        except ValueError:
            pass
    # 设备自己统计的「本次清扫时间」(秒), 比墙钟更准(暂停不计时)
    m = re.search(r"clean time:\s*(\d+)", line)
    if m:
        try:
            state["device_seconds"] = int(m.group(1))
            updated = True
        except ValueError:
            pass
    # 清扫栅格数 × 分辨率² = 已扫面积(设备 cleanlog 的 SWEEP_AREA 同口径);
    # 分辨率默认 0.05m(各机型 cleanlog RESOLUTION 实测均为 0.05)
    m = re.search(r"cur_clean_cnt:\s*(\d+)", line)
    if m:
        try:
            res = float(state.get("resolution") or 0.05)
            state["clean_m2"] = round(int(m.group(1)) * res * res, 2)
            updated = True
        except ValueError:
            pass
    return updated


def run_loop_clean(ip, combos, clean_battery=30, recharge_battery=20,
                   max_rounds=0, sample_interval=15.0,
                   out_dir=None, log_fn=None, stop_event=None,
                   on_state=None, stream=None, mcu=None,
                   exec_mode="battery"):
    """执行循环清扫，返回结果 dict。

    exec_mode: battery=按电量执行; task=按清扫任务执行(低电回充后续扫)。
    stop_event: threading.Event；GUI 点停止时置位，正常收尾。
    on_state: callable(dict)，约每秒回调一次实时状态。
    """
    exec_mode = str(exec_mode or "battery")
    if exec_mode not in EXEC_MODES:
        exec_mode = "battery"
    combos = [tuple(c) for c in (combos or []) if c]
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    base = (_abs_out_dir(out_dir) if out_dir else
            unique_path(_abs_out_dir(os.path.join(
                "reports", REPORT_SUBDIRS["loop"], "loop_%s" % stamp))))
    os.makedirs(base, exist_ok=True)
    run_log = test_log_path(BASE_DIR, "loop_clean", os.path.basename(base))
    on_log = log_fn

    def _log(msg):
        line = "[%s] %s" % (_now(), msg)
        try:
            with open(run_log, "a", encoding="utf-8") as f:
                f.write(line + "\n")
        except Exception:
            pass
        if on_log is not None:
            on_log(msg)

    def _stop():
        return stop_event is not None and stop_event.is_set()

    result = {"kind": "loop", "ip": ip, "clean_battery": clean_battery,
              "recharge_battery": recharge_battery, "max_rounds": max_rounds,
              "exec_mode": exec_mode,
              "combos": combos, "rounds": [], "errors": [], "events": [],
              "completed": False, "start_time": _now(), "end_reason": ""}

    # ★ 共用推送会话(用户 2026-11-27): 设备页传入 stream 时直接用, 不另开会话
    paths = ["/BatteryBattery/BatteryLevel", "/BatteryBattery/BatteryVol",
             "/CleanTask/CleanAppStatus", "/MotorFan/Speed"]
    # 复用设备页的 7809 流, 避免 AP 共存时多一条订阅
    st, mcu, own_stream, own_mcu = open_test_io(
        ip, stream=stream, mcu=mcu, paths=paths, attempts=3, delay=1.5)
    svc = ParamService(None, stream=st, mcu=mcu)

    applied = {"mode": None, "fan": None, "water": None}
    ka = {"last_restart": 0.0, "since": time.time()}
    last_mcu_ts = time.time()
    #: 清扫面积(机器人日志: total_area/unclean_area 单位 m²)
    area_state = {"total_m2": None, "unclean_m2": None,
                  "clean_m2": None, "percent": None}
    last_state_ts = 0.0
    current = None
    combo_idx = 0
    error_streak = 0
    last_retry = 0.0
    last_charge_try = 0.0
    last_wait_note = 0.0
    last_wash_note = 0.0
    last_resume_note = 0.0
    last_charge_fail_note = 0.0
    low_charge_retries = 0
    last_status_log = 0.0
    last_status = ""
    status_since = time.time()
    location_ok = False      # 本轮是否收到「定位成功，继续清扫」事件
    zone_used = set()        # 本次是否下发过临时划区(结束时清掉)

    def _rebuild_if_stale():
        if _stream_fresh(st):
            return
        ok = start_preserve(st, ip, paths)
        ka["since"] = time.time()
        ka["next_try"] = 0.0
        _log("[推送] 数据流%s" % ("已重建" if ok else "不可用"))

    def apply(combo, force=False, only=None):
        mode, fan, water, _ctype, _areas = combo_parts(combo)
        plan = plan_settings(applied, mode, fan, water, only)
        if force and not plan:
            plan = {"mode": mode, "fan": fan, "water": water}
        if not plan:
            return True
        _rebuild_if_stale()
        oks = {}
        if "mode" in plan:
            oks["mode"] = bool(svc.set_clean_mode(mode))
        if "water" in plan:
            oks["water"] = bool(svc.set_water_level(water))
        if "fan" in plan:
            oks["fan"] = bool(svc.set_fan_level(fan))
        for ch, ok in oks.items():
            if ok:
                applied[ch] = plan[ch]
        names = {"mode": "清扫模式", "fan": "吸力", "water": "水量"}
        desc = " ".join("%s=%s" % (names[ch], plan[ch])
                        for ch in ("mode", "fan", "water") if ch in plan)
        failed = [names[ch] for ch, ok in oks.items() if not ok]
        _log("[设置] 下发 %s%s" % (
            desc, "，下发失败: " + "、".join(failed) if failed else ""))
        return all(oks.values())

    def record_event(kind, detail="", round_no=None):
        item = {"ts": time.time(), "time": _now(), "round": round_no or "",
                "kind": kind, "detail": str(detail)}
        result["events"].append(item)
        return item

    def record_error(round_no, event, status, detail=""):
        item = {"ts": time.time(), "time": _now(), "round": round_no,
                "event": event, "name": _fault_cn(event),
                "status": status, "detail": str(detail)[:200]}
        result["errors"].append(item)
        record_event("报错", "%s（%s），状态 %s"
                     % (event, item["name"], _status_label(status)),
                     round_no)
        _log("[报错] 第 %s 轮 %s（%s）状态=%s"
             % (round_no or "-", event, item["name"],
                _status_label(status)))
        return item

    def capture_faults(round_no):
        nonlocal last_mcu_ts, location_ok
        if mcu is None:
            return
        now = time.time()
        lines = list(mcu.log_since(last_mcu_ts))
        for _t, line in lines:
            if "clean_location_success" in line:
                location_ok = True
            # 清扫面积: get unclean area = 11.157500(m²), 以及
            # clean_node: unclean_area=[1115] total_area=[83] percent=[11]
            parse_clean_area_line(line, area_state)
        # 故障事件统一提取(公共方法)
        for ev, f_line in iter_fault_events([ln for _t, ln in lines]):
            items = result["errors"]
            if not (items and items[-1]["event"] == ev
                    and now - items[-1]["ts"] < 5):
                record_error(round_no, ev,
                             _status(st), f_line.strip()[:200])
        last_mcu_ts = now

    def try_continue():
        """报错恢复：发继续清扫指令，等待重新进入清扫/回站状态。"""
        _log("[恢复] 发送继续清扫指令")
        try:
            svc.continue_clean()
        except Exception:
            pass
        end = time.time() + 15
        while time.time() < end:
            if _stop():
                return False
            s = _status(st)
            if s in CLEAN_STATUSES or s in START_ACCEPT_STATUSES:
                return True
            time.sleep(0.5)
        return False

    def ensure_idle(timeout=30.0):
        """下发新一轮前先回到空闲：当前还有清扫/暂停任务时先停止(用户 2026-11-28)。

        划区/选区清扫只有在空闲(或充电)状态下才会被任务管理器接受；带着旧任务
        直接下发要么被忽略，要么沿用旧任务，测试组合就不可控了。
        """
        s = _status(st)
        if not should_stop_existing(s):
            return True
        _log("[启动] 当前还有任务（%s），先停止转空闲再下发清扫"
             % _status_label(s))
        record_event("停止已有任务",
                     "下发清扫前检测到 %s，先停止转空闲"
                     % _status_label(s))
        try:
            svc.stop_clean()
            time.sleep(1)
            if _status(st) in TASK_ACTIVE_STATUSES:
                svc.post_event("/event/task_manager", "kill_all_nodes")
            svc.post_event("/event/task_node", "clear_last_clean_id")
        except Exception as e:
            _log("[启动] 停止已有任务失败: %s" % e)
        end = time.time() + timeout
        while time.time() < end:
            if _stop():
                return False
            s = _status(st)
            if not should_stop_existing(s):
                _log("[启动] 已回到空闲（%s）"
                     % (_status_label(s) or "未知"))
                return True
            time.sleep(1)
        _log("[启动] 等待转空闲超时（%s），本轮放弃启动"
             % (_status_label(_status(st)) or "未知"))
        return False

    def start_round(combo):
        mode, fan, water, ctype, area = combo_parts(combo)
        if not ensure_idle():
            return False
        # ★ 启动前只下发模式(决定清扫类型)；吸力/水量必须等机器人定位成功、
        #   真正进入清扫后再下发（用户 2026-11-27：提前下发会被启动流程覆盖）。
        if svc.set_clean_mode(mode):
            applied["mode"] = mode
        _log("[清扫] 启动 %s" % combo_label(combo))
        if ctype == CLEAN_TYPE_POINT:
            # 指定地点定点: 以该点为中心 1.5m 见方、扫 2 遍(与 AP 一致),
            # 走已验证的临时区域链路
            entry = point_area_entry(area)
            if entry is None:
                _log("[清扫] 定点启动失败：没有选择定点位置")
                return False
            if not svc.set_area_info([entry]):
                _log("[清扫] 定点启动失败：写区域信息失败")
                return False
            zone_used.add("point")
            if not svc.start_area_clean([entry["id"]]):
                _log("[清扫] 定点启动失败（区域 ID: %s）" % entry["id"])
                return False
        elif ctype == CLEAN_TYPE_ROOMS:
            # 房间走机器人自带分段(autoAreaValue): StartSegmentClean
            if not svc.start_segment_clean(area):
                _log("[清扫] 选区启动失败（房间 ID: %s）"
                     % ",".join(str(x) for x in area))
                return False
        elif ctype == CLEAN_TYPE_ZONES:
            entries = zone_area_entries(area)
            if not entries:
                _log("[清扫] 划区启动失败：没有有效区域")
                return False
            # AP 上位机同款链路：先写区域(SetAreaInfo)，再按区域 id 清扫
            if not svc.set_area_info(entries):
                _log("[清扫] 划区启动失败：写区域信息失败")
                return False
            zone_used.add("zones")
            if not svc.start_area_clean([e["id"] for e in entries]):
                _log("[清扫] 划区启动失败（区域 ID: %s）"
                     % ",".join(str(e["id"]) for e in entries))
                return False
        else:
            svc.start_total_clean()
        end = time.time() + 30
        while time.time() < end:
            if _stop():
                break
            s = _status(st)
            if s in CLEAN_STATUSES or s in START_ACCEPT_STATUSES:
                return True
            time.sleep(0.5)
        return False

    def cleanup():
        try:
            svc.stop_clean()
            time.sleep(1)
            if _status(st) in TASK_ACTIVE_STATUSES:
                svc.post_event("/event/task_manager", "kill_all_nodes")
            svc.post_event("/event/task_node", "clear_last_clean_id")
            _log("[清理] 已停止并清除当前清扫任务（防断点续扫）")
        except Exception as e:
            _log("[清理] 失败: %s" % e)

    # 开测前若机器人已在清扫/暂停：不沿用旧任务，先停掉再按测试组合重开，
    # 保证每一轮的起始状态、模式与挡位都可控（用户 2026-11-27）。
    wait_end = time.time() + 10
    while not _status(st) and time.time() < wait_end and not _stop():
        time.sleep(0.5)
    initial_status = _status(st)
    if should_stop_existing(initial_status):
        _log("[启动] 检测到已有任务（%s），先停止再重新开始"
             % _status_label(initial_status))
        record_event("停止旧任务",
                     "开测前检测到 %s，已停止并按测试组合重新开始"
                     % _status_label(initial_status))
        cleanup()
        wait_end = time.time() + 15
        while (time.time() < wait_end and not _stop()
               and should_stop_existing(_status(st))):
            time.sleep(0.5)
        _log("[启动] 旧任务已停止（当前状态 %s）"
             % (_status_label(_status(st)) or "未知"))

    # 7809 文本流可能漏掉具体硬件事件; 故障状态下再用 SSH 补读 shm 事件名
    remote_fault_seen = set()
    try:
        remote_fault_seen = set(read_remote_fault_events(ip))
    except Exception:
        pass
    remote_fault_ts = 0.0
    last_progress_ts = 0.0

    try:
        while True:
            if _stop():
                result["end_reason"] = "用户停止"
                break
            if max_rounds and len(result["rounds"]) >= max_rounds:
                result["end_reason"] = "达到设定清扫次数（%d）" % max_rounds
                break
            now = time.time()
            _keepalive(st, ka, _log, ip, paths)
            battery = _battery(st)
            status = _status(st)
            cleaning = status in CLEAN_STATUSES
            if status == "work_status_error" and now - remote_fault_ts > 60:
                remote_fault_ts = now
                try:
                    for ev in read_remote_fault_events(ip):
                        if ev in remote_fault_seen:
                            continue
                        remote_fault_seen.add(ev)
                        record_error(current["no"] if current else None,
                                     ev, status, "设备 shm 事件日志")
                except Exception:
                    pass
            if status != last_status:
                status_since = now
                kind = None
                if cleaning and last_status not in CLEAN_STATUSES:
                    kind = "开始清扫"
                elif status in ("work_status_back_charge",
                                "work_status_go_charge"):
                    kind = "开始回充"
                elif status in CHARGING_STATUSES:
                    kind = "充电"
                elif status == "work_status_wash_mop":
                    kind = "洗拖布"
                elif status == "work_status_collect_dust":
                    kind = "集尘"
                elif status == "work_status_dry_mop":
                    kind = "烘干"
                elif status == "work_status_base_station":
                    kind = "基站任务"
                elif status in ("work_status_pause",
                                "work_status_base_station_pause",
                                "work_status_back_charge_pause"):
                    kind = "暂停"
                elif status in ("work_status_idle", "work_status_dormant"):
                    kind = "待机"
                if kind:
                    record_event(kind, _status_label(status),
                                 current["no"] if current else None)
                last_status = status
            capture_faults(current["no"] if current else None)
            # 清扫中每 2 秒读一次固件进度文件(面积/时间以设备为准)
            if cleaning and now - last_progress_ts >= 2.0:
                last_progress_ts = now
                try:
                    read_clean_progress(st, area_state)
                except Exception:
                    pass

            if now - last_status_log >= 60:
                last_status_log = now
                _log("[状态] 第 %s 轮 电量 %s 状态 %s 本轮已扫 %s 累计 %s "
                     "清扫面积 %s 报错 %d"
                     % (current["no"] if current else "-",
                        _pct_text(battery), _status_label(status) or "未知",
                        _fmt_duration((now - current["start_ts"])
                                      if current else 0),
                        _fmt_duration(
                            result.get("clean_seconds", 0)
                            + (current.get("clean_seconds", 0)
                               if current else 0)),
                        ("%.2f m²" % area_state["clean_m2"])
                        if area_state.get("clean_m2") is not None else "—",
                        len(result["errors"])))

            if on_state is not None and now - last_state_ts >= 1.0:
                last_state_ts = now
                on_state({
                    "battery": battery, "status": status,
                    "round": current["no"] if current else 0,
                    "rounds": len(result["rounds"]),
                    "combo": current["combo"] if current else None,
                    "round_seconds": (now - current["start_ts"])
                    if current else 0,
                    "errors": len(result["errors"]),
                    "total_seconds": (result.get("clean_seconds", 0)
                                      + (current.get("clean_seconds", 0)
                                         if current else 0)),
                    "clean_area_m2": area_state.get("clean_m2"),
                    "clean_time_s": area_state.get("device_seconds"),
                    "slam_area_m2": area_state.get("slam_m2"),
                })

            # ── 清扫中 ──
            if current is not None and cleaning:
                error_streak = 0
                current["cleaned_once"] = True
                if (not current.get("settings_sent")
                        and (location_ok
                             or now - current["start_ts"] > 15)):
                    current["settings_sent"] = True
                    apply(current["combo"])
                    _log("[设置] 已定位成功并开始清扫，下发吸力/水量")
                current["clean_seconds"] = (current.get("clean_seconds", 0)
                                            + (now - current["last_ts"]))
                current["last_ts"] = now
                if should_return_charge(battery, recharge_battery):
                    current["low_batt_return"] = True
                    if not current.get("return_sent"):
                        current["return_sent"] = True
                        if exec_mode == "task":
                            # 按任务执行: 低电只回充, 不结束当前任务;
                            # 充到清扫电量后继续同一轮清扫。
                            _log("[回充] 电量 %s < 回充电量 %s%%，回充后继续"
                                 "当前清扫任务" % (_pct_text(battery),
                                                 recharge_battery))
                            svc.start_find_charger()
                        else:
                            _log("[回充] 电量 %s < 回充电量 %s%%，发送回充"
                                 % (_pct_text(battery), recharge_battery))
                            svc.stop_clean()
                            svc.start_find_charger()
                time.sleep(0.5)
                continue

            # ── 有当前轮、但暂时不在清扫（回洗/结束/报错） ──
            if current is not None:
                mode = current["combo"][0]
                if status == "work_status_error":
                    if now - last_retry > 10:
                        last_retry = now
                        error_streak += 1
                        record_error(current["no"], "work_status_error",
                                     status)
                        if error_streak >= MAX_ERROR_RETRIES:
                            result["end_reason"] = (
                                "连续 %d 次清扫处于报错状态，结束循环"
                                % MAX_ERROR_RETRIES)
                            break
                        record_event("继续清扫",
                                     "第 %d 次尝试" % error_streak,
                                     current["no"])
                        _log("[恢复] 第 %d 次尝试继续清扫" % error_streak)
                        if try_continue():
                            current["last_ts"] = time.time()
                    time.sleep(1)
                    continue
                if (exec_mode == "task" and current.get("low_batt_return")
                        and not cleaning):
                    if status in ("work_status_back_charge",
                                  "work_status_go_charge"):
                        if now - last_resume_note >= 60:
                            last_resume_note = now
                            _log("[回充] 低电回充中，到站充电后继续当前任务")
                        current["last_ts"] = now
                        time.sleep(2)
                        continue
                    if (status in CHARGING_STATUSES
                            and status_confirmed(status, status_since, now)):
                        if 0 <= battery < clean_battery:
                            if now - last_resume_note >= 60:
                                last_resume_note = now
                                _log("[回充] 已到站，等待充到清扫电量 %d%%"
                                     "（当前 %s）"
                                     % (clean_battery, _pct_text(battery)))
                            current["last_ts"] = now
                            time.sleep(2)
                            continue
                        _log("[回充] 电量 %s 已满足，继续当前清扫任务"
                             % _pct_text(battery))
                        if try_continue():
                            current.update(low_batt_return=False,
                                           return_sent=False,
                                           settings_sent=False)
                            current["last_ts"] = time.time()
                            continue
                        _log("[回充] 继续清扫未生效，重新下发当前组合")
                        if start_round(current["combo"]):
                            current.update(low_batt_return=False,
                                           return_sent=False,
                                           settings_sent=False)
                            current["last_ts"] = time.time()
                            continue
                    time.sleep(2)
                    continue
                if is_wash_wait(mode, status):
                    # 回洗可能持续几分钟, 不能每 2 秒刷一条; 首次 + 每 60 秒
                    if now - last_wash_note >= 60:
                        last_wash_note = now
                        _log("[回洗] 等待机器人自动继续清扫（%s）"
                             % _status_label(status))
                    current["last_ts"] = now
                    time.sleep(2)
                    continue
                if (should_finish_round(exec_mode, status, battery,
                                        recharge_battery,
                                        current.get("low_batt_return"))
                        and status_confirmed(status, status_since, now)):
                    # 点扫拖会先洗拖布/回站，未真正清扫过之前不能算一轮完成
                    if not current.get("cleaned_once"):
                        if now - current["start_ts"] < 180:
                            time.sleep(2)
                            continue
                        record_error(current["no"], "start_failed", status,
                                     "启动后 3 分钟未进入清扫")
                        current = None
                        error_streak += 1
                        if error_streak >= MAX_ERROR_RETRIES:
                            result["end_reason"] = (
                                "连续 %d 次启动清扫失败，结束循环"
                                % MAX_ERROR_RETRIES)
                            break
                        time.sleep(5)
                        continue
                    current["end_ts"] = now
                    current["end_time"] = _now()
                    current["end_battery"] = battery
                    current["end_status"] = status
                    current["seconds"] = now - current["start_ts"]
                    result["clean_seconds"] = (result.get("clean_seconds", 0)
                                               + current.get("clean_seconds",
                                                             0))
                    result["rounds"].append(current)
                    record_event("轮次完成",
                                 "%s 吸力%s 水量%s，%s，状态 %s，电量 %s"
                                 % (current["combo"][0], current["combo"][1],
                                    current["combo"][2],
                                    _fmt_duration(current["seconds"]),
                                    _status_label(status), _pct_text(battery)),
                                 current["no"])
                    _log("[轮次 %d] 完成：%s 吸力%s 水量%s，%s，结束状态 %s，"
                         "电量 %s"
                         % (current["no"], current["combo"][0],
                            current["combo"][1], current["combo"][2],
                            _fmt_duration(current["seconds"]),
                            _status_label(status), _pct_text(battery)))
                    current = None
                    error_streak = 0
                    combo_idx += 1
                    time.sleep(1)
                    continue
                # 其它中间状态：等
                time.sleep(1)
                continue

            # ── 无当前轮：等待回充/开始下一轮 ──
            if status in ("work_status_back_charge",
                          "work_status_go_charge"):
                if now - last_wait_note > 60:
                    last_wait_note = now
                    _log("[等待] 机器人回充中，等待到站后再开始下一轮")
                time.sleep(2)
                continue
            if status == "work_status_error":
                combo = next_combo(combos, combo_idx)
                if now - last_retry > 10:
                    last_retry = now
                    error_streak += 1
                    record_error(0, "work_status_error", status)
                    if error_streak >= MAX_ERROR_RETRIES:
                        result["end_reason"] = (
                            "连续 %d 次清扫处于报错状态，结束循环"
                            % MAX_ERROR_RETRIES)
                        break
                    if combo:
                        _log("[恢复] 第 %d 次尝试继续清扫" % error_streak)
                        if not try_continue():
                            # 没有可继续的任务时才新开一轮
                            start_round(combo)
                time.sleep(1)
                continue

            force_next = start_after_failed_charge(
                status, battery, clean_battery, recharge_battery)
            if force_next and now - last_charge_fail_note > 60:
                last_charge_fail_note = now
                _log("[启动] 回充失败停在%s，继续下一个任务（电量 %s）"
                     % (_status_label(status), _pct_text(battery)))
            # 低电回充失败停在待机/休眠: 最多重试 2 次, 仍失败结束后续测试
            if (status in ("work_status_idle", "work_status_dormant")
                    and 0 <= battery < recharge_battery):
                if low_charge_retries >= 2:
                    result["end_reason"] = "低电回充失败（重试 2 次）"
                    _log("[回充] 低电回充连续失败 %d 次，结束后续测试"
                         % low_charge_retries)
                    break
                if now - last_charge_try > 30:
                    low_charge_retries += 1
                    last_charge_try = now
                    _log("[回充] 回充失败停在%s，重试第 %d/2 次"
                         % (_status_label(status), low_charge_retries))
                    svc.start_find_charger()
                time.sleep(2)
                continue
            if low_charge_retries and (status in CHARGING_STATUSES
                                       or battery >= clean_battery):
                low_charge_retries = 0
            if (not force_next and battery >= 0
                    and battery < recharge_battery):
                if ("charging" not in status and status not in (
                        "work_status_back_charge", "work_status_go_charge")):
                    if now - last_charge_try > 60:
                        last_charge_try = now
                        _log("[等待] 电量 %s < 回充电量 %s%%，发送回充"
                             % (_pct_text(battery), recharge_battery))
                        svc.start_find_charger()
                time.sleep(2)
                continue

            combo = next_combo(combos, combo_idx)
            if combo is None:
                result["end_reason"] = "没有可用的清扫组合"
                break
            if not force_next and (
                    not ready_to_start(battery, status, clean_battery)
                    or not status_confirmed(status, status_since, now)):
                time.sleep(1)
                continue
            # 开始新的一轮
            location_ok = False
            current = {"no": len(result["rounds"]) + 1, "combo": combo,
                       "start_ts": time.time(), "start_time": _now(),
                       "last_ts": time.time(), "start_battery": battery,
                       "clean_seconds": 0.0, "return_sent": False,
                       "low_batt_return": False,
                       "cleaned_once": False, "settings_sent": False}
            _log("[轮次 %d] 开始：电量 %s，组合 %s 吸力%s 水量%s"
                 % (current["no"], _pct_text(battery), combo[0], combo[1],
                    combo[2]))
            if not start_round(combo):
                record_error(current["no"], "start_failed", _status(st),
                             "启动清扫超时")
                error_streak += 1
                current = None
                if error_streak >= MAX_ERROR_RETRIES:
                    result["end_reason"] = ("连续 %d 次启动清扫失败，结束循环"
                                            % MAX_ERROR_RETRIES)
                    break
                time.sleep(5)
                continue
            error_streak = 0
            record_event("启动清扫任务",
                         "%s 吸力%s 水量%s，电量 %s"
                         % (combo[0], combo[1], combo[2],
                            _pct_text(battery)), current["no"])
            time.sleep(1)
    finally:
        cleanup()
        if zone_used:
            # 划区写的是 areaValue(手动区域，整体替换)；结束时清掉，
            # 避免测试用的矩形一直留在 APP 地图上（AP 上位机同款行为）。
            try:
                if svc.clear_area_info():
                    _log("[清理] 已清除临时划区")
            except Exception as e:
                _log("[清理] 清除临时划区失败: %s" % e)
        if own_stream:
            st.stop()          # 共享流不归本函数管, 交给设备页
        if own_mcu and mcu is not None:
            mcu.stop()         # 共享 7809 流由设备页管理

    record_event("结束", result.get("end_reason") or "")
    result["completed"] = bool(result["rounds"])
    result["end_time"] = _now()
    result.setdefault("clean_seconds", 0)
    try:
        from tools.loop_report import build_report
        result["report"] = build_report(
            result, os.path.join(base, "循环清扫_报告.xlsx"))
        _log("[报告] %s" % result["report"])
    except Exception as e:
        result["report"] = None
        _log("[报告] 生成异常: %s" % e)
    with open(os.path.join(base, "rounds.json"), "w", encoding="utf-8") as f:
        json.dump(result, f, ensure_ascii=False, indent=1)
    _log("[完成] 循环清扫结束：%d 轮，%s"
         % (len(result["rounds"]), result.get("end_reason", "")))
    try:
        from core.endurance import prune_runs
        prune_runs(root=os.path.dirname(base), protect=[base], log_fn=_log)
    except Exception:
        pass
    return result, base
