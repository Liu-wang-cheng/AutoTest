# -*- coding: utf-8 -*-
"""小区域划区清扫导航到点(回充/重定位共用).

下发 0.15~0.2m 小区域划区清扫, 机器人原生任务会自动下桩并导航; 到达判定用
`move_area` 导航节点完成事件 / 清扫完成事件, 位姿只做精度记录和兜底。

约定:
- 只有下发指令的步骤之间间隔 `step_gap_s`(默认 3s);
- 到达轮询、回充/清扫状态等待等实时检测步骤不额外加间隔;
- 到达后默认立即清空区域信息转空闲, 避免机器人继续走远。
"""
import math
import re
import time

from core.apos.status import (CLEAN_STATUSES, IDLE_STATUSES, SUCCESS_STATUSES,
                              status_label)
from core.loop_clean import point_area_entry

STEP_GAP_S = 3.0
NAV_TOL_M = 0.25
_STATUS_READ_AT = 0.0
_DONE_STATUSES = SUCCESS_STATUSES | {
    # 到达兜底只看"清扫完成转回充"; 空闲/休眠/对桩中不算到点
    "work_status_back_charge", "work_status_go_charge",
}


def _stopped(stopped):
    if stopped is None:
        return False
    if callable(stopped):
        return bool(stopped())
    return bool(getattr(stopped, "is_set", lambda: False)())


def sleep(seconds, stopped):
    """可被停止事件打断的 sleep; 返回 False 表示被停止."""
    end = time.time() + max(0.0, float(seconds))
    while time.time() < end:
        if _stopped(stopped):
            return False
        time.sleep(min(0.2, max(0.0, end - time.time())))
    return True


def read_status(st):
    """当前清扫状态; 推送值可能停在旧状态, 每 2s 直接读一次兜底."""
    global _STATUS_READ_AT
    value = st.values().get("/CleanTask/CleanAppStatus")
    if isinstance(value, dict):
        value = value.get("CleanAppStatus")
    text = str(value or "")
    now = time.time()
    if not text or now - _STATUS_READ_AT >= 2.0:
        _STATUS_READ_AT = now
        try:
            data = st.read(["/CleanTask/CleanAppStatus"], timeout_ms=1500) or {}
        except Exception:
            data = {}
        raw = data.get("/CleanTask/CleanAppStatus")
        if isinstance(raw, dict):
            raw = raw.get("CleanAppStatus")
        if raw:
            text = str(raw)
    return text


def read_pose(st):
    try:
        data = st.call_service("/MapData/GetSlamPose", {}, timeout_ms=5000) or {}
    except Exception:
        return {}
    pose = data.get("data") if isinstance(data, dict) else {}
    return pose if isinstance(pose, dict) and pose.get("Result") else {}


def parse_nav_pose(line):
    """从导航调试日志解析 cur_pose_, 兼容两种格式.

    target_navigator:      cur_pose_ = (-0.00, 0.00, 2.28)
    move_clean_navigator:  cur_pose_(0.278372,-2.230347)
    """
    m = re.search(
        r"cur_pose_\s*=\s*\(([-\d.]+),\s*([-\d.]+),\s*([-\d.]+)\)", line)
    if m:
        return (float(m.group(1)), float(m.group(2)))
    m = re.search(r"cur_pose_\(([-\d.]+),\s*([-\d.]+)\)", line)
    if m:
        return (float(m.group(1)), float(m.group(2)))
    return None


def pose_deviation_m(pose, target_m):
    if not pose:
        return None
    try:
        return math.hypot(float(pose.get("X")) - float(target_m[0]),
                          float(pose.get("Y")) - float(target_m[1]))
    except (TypeError, ValueError):
        return None


def wait_idle(st, timeout=25.0, stopped=None):
    """等机器人回到空闲/成功态; 返回是否等到."""
    end = time.time() + max(0.0, float(timeout))
    while time.time() < end:
        if _stopped(stopped):
            return False
        if read_status(st) in IDLE_STATUSES | SUCCESS_STATUSES:
            return True
        sleep(0.5, stopped)
    return False


def navigate_area_clean(st, svc, target, log, stopped=None, timeout=180.0,
                        mcu=None, side_mm=150, step_gap_s=STEP_GAP_S,
                        start_retries=1, monitor=None,
                        clear_on_arrival=True, cleanup_on_failure=True,
                        done_statuses=None, arrive_tol_m=None):
    """小区域划区清扫导航到 target(m), 返回结果 dict.

    monitor(status, pose, batch, elapsed) 可返回非空字符串作为中止原因,
    供重定位测试检查建图/回充/故障/定位失败等专有状态。
    返回: arrived / reason / pose / deviation_m / status / event / target_mm
    """
    target_m = (float(target[0]), float(target[1]))
    center = (int(round(target_m[0] * 1000)),
              int(round(target_m[1] * 1000)))
    # 到位门槛: 小区域(回充 150mm/重定位 200mm)统一按 0.3m 严格判定;
    # 大面积清扫时按区域半宽自适应, 允许在区域边缘附近到点
    area_half = float(side_mm) / 2000.0
    # 共用方法, 容差由调用方决定: 重定位默认 0.3m, 回充显式传 0.2m
    base_tol = (float(arrive_tol_m) if arrive_tol_m is not None else 0.3)
    arrive_tol = max(base_tol, area_half * 1.1)
    clean_tol = max(base_tol, area_half * 1.2)
    status_tol = max(base_tol, area_half * 0.95)
    entry = point_area_entry(center, side=side_mm, count=1)
    task_ok = False
    ok_area = ok_start = False
    # 从下发启动前开始留日志时间戳, 否则 move_area 的启动日志可能
    # 早于 start_area_clean 返回时刻而被 log_since 漏掉
    start_ts = time.time()
    for attempt in range(1, max(1, int(start_retries)) + 1):
        ok_area = svc.set_area_info([entry]) if entry else False
        sleep(step_gap_s, stopped)
        ok_start = svc.start_area_clean([9001])
        task_ok = bool(ok_area and ok_start)
        if task_ok:
            break
        log("[导航] 划区清扫下发失败(区域 %s/启动 %s), 重试 %d/%d"
            % (ok_area, ok_start, attempt, start_retries))
        sleep(step_gap_s, stopped)
    log("[导航] %.2fm 划区清扫目标=(%.2f, %.2f), 区域=%s, 启动=%s"
        % (side_mm / 1000.0, target_m[0], target_m[1], ok_area, ok_start))
    fallback_pose = None
    if not task_ok:
        # APOS 上传流重建时 set_area_info/start_area_clean 可能返回 False,
        # 但指令已经到机器人(2026-12-07 实测: 机器人几秒就扫完/回充了).
        # 不能原地等 25 秒 —— 立刻看位姿, 没到就继续主循环观察, 由位姿/
        # 清扫路径事件判断到达; 不因命令回执直接判失败。
        log("[导航] 划区清扫下发未确认, 立刻用位姿确认…")
        pp = read_pose(st)
        if pp:
            # read_pose 返回 dict(X/Y/Phi/Result); 之前误用 pp[0] 触发
            # KeyError: 0, 导致整轮回充测试以“启动失败: 0”退出
            try:
                px = float(pp.get("X"))
                py = float(pp.get("Y"))
            except (TypeError, ValueError):
                px = py = None
            if px is not None and py is not None \
                    and (abs(px) > 1e-6 or abs(py) > 1e-6):
                dev = pose_deviation_m({"X": px, "Y": py}, target_m)
                if dev is not None and dev <= arrive_tol:
                    fallback_pose = (px, py)
                    log("[导航] 位姿已在目标区域(偏差 %.2fm), 按到达处理" % dev)
        if fallback_pose is None:
            log("[导航] 位姿未到目标, 继续观察清扫路径/状态, 不直接判失败")
            # 命令可能已发出; 60 秒内等位姿/清扫路径兜底, 超时才失败
            timeout = min(float(timeout) if timeout else 60.0, 60.0)

    t0 = time.time()
    last_log_ts = start_ts
    nav_pose = None
    entered = False
    finish_evt = ""
    area_node_done = False
    area_arrived = False
    arrival_event = ""
    clean_path_seen = False
    node_done_logged = False
    clean_far_logged = False
    last_node_name = ""
    pending_node_done = False
    pending_done_ts = 0.0
    arrived = False
    if fallback_pose is not None:
        nav_pose = fallback_pose
        arrived = True
    reason = ""
    status = ""
    done = done_statuses if done_statuses is not None else _DONE_STATUSES
    # timeout<=0 表示不限时(导航到点一直等, 由不可达/故障/用户停止中止)
    endless = timeout is None or float(timeout) <= 0
    while not arrived and (endless or time.time() - t0 < float(timeout)):
        if _stopped(stopped):
            reason = "用户停止"
            break
        batch = []
        if mcu is not None:
            batch = [ln for _ts, ln in mcu.log_since(last_log_ts)]
            for line in batch:
                pose = parse_nav_pose(line)
                if pose is not None:
                    nav_pose = pose
                low = line.lower()
                # area_clean_start 是任务开始; 小区域可能一秒内结束,
                # 轮询状态会漏, 这里也作为“已进入清扫”的判据
                if "area_clean_start" in low:
                    entered = True
                # 进入 zigzag 清扫路径也作为到点兜底: 机器人已在目标区域
                # 开始沿路径清扫(用户 2026-12-04)
                if ("enter zigzag path type" in low
                        or "motion_path_follow_zigzag" in low):
                    clean_path_seen = True
                # navigator_node_done 的 payload 在后续行; 不能拿上一个
                # 节点的 node_name 直接套用(会把 go_back_station 等误判成
                # move_area), 必须等本次 done 的 node_name
                m_node = re.search(r'"node_name"\s*:\s*"([^"]+)"', line)
                if m_node:
                    last_node_name = m_node.group(1)
                    if pending_node_done:
                        if last_node_name == "move_area":
                            area_node_done = True
                            arrival_event = (arrival_event
                                             or "navigator_node_done")
                        pending_node_done = False
                if "navigator_arrive_target_area" in low:
                    # 导航器"到达目标区域"事件: 到点瞬间就发, 不等到清扫结束
                    area_arrived = True
                    arrival_event = "navigator_arrive_target_area"
                if "navigator_node_done" in low:
                    pending_node_done = True
                    pending_done_ts = time.time()
                    if "move_area" in low:
                        area_node_done = True
                        pending_node_done = False
                        arrival_event = (arrival_event
                                         or "navigator_node_done")
                if area_node_done and not node_done_logged:
                    node_done_logged = True
                    log("[导航] 收到 move_area 节点完成, 等待位姿校验")
                for ev in ("clean_finish", "point_clean_finish",
                           "cur_point_clean_finish", "area_clean_finish",
                           "navigator_node_done", "task_node_done"):
                    if ev in low:
                        finish_evt = ev
                        break
            if (pending_node_done
                    and time.time() - pending_done_ts > 2.0):
                pending_node_done = False
            last_log_ts = time.time()
        status = read_status(st)
        if status in CLEAN_STATUSES:
            entered = True
        if monitor is not None:
            hit = monitor(status, nav_pose, batch, time.time() - t0)
            if hit:
                reason = str(hit)
                break
        # 有 monitor 的调用方(重定位)自带故障确认/恢复逻辑, 由它返回原因;
        # 这里立即中止会跳过"先发继续清扫观察 10 秒"的恢复机会(用户 2026-12-08)
        if status == "work_status_error" and monitor is None:
            reason = "机器人故障(%s)" % (status_label(status) or status)
            break
        nav_dist = pose_deviation_m(
            {"X": nav_pose[0], "Y": nav_pose[1]} if nav_pose else {}, target_m)
        if nav_dist is None:
            pp = read_pose(st)
            if abs(float(pp.get("X") or 0)) > 1e-6 \
                    or abs(float(pp.get("Y") or 0)) > 1e-6:
                nav_pose = (float(pp.get("X")), float(pp.get("Y")))
                nav_dist = pose_deviation_m(
                    {"X": nav_pose[0], "Y": nav_pose[1]}, target_m)
        # 小区域几秒就扫完, 不能只等事件/状态; 位姿进目标容差立即算到达
        pose_reached = nav_dist is not None and nav_dist <= arrive_tol
        if pose_reached:
            arrival_event = arrival_event or "位姿到达"
        clean_evt = finish_evt in (
            "clean_finish", "point_clean_finish",
            "cur_point_clean_finish", "area_clean_finish")
        node_evt = finish_evt in ("navigator_node_done", "task_node_done")
        # 1) 导航器"到达目标区域"事件(最快最准); 但必须先校验位姿,
        #    否则上一任务残留/异常事件会在机器人还在基站时误判到点
        reached = bool(pose_reached)
        if area_arrived:
            if nav_dist is None or nav_dist > arrive_tol:
                pp = read_pose(st)
                if abs(float(pp.get("X") or 0)) > 1e-6 \
                        or abs(float(pp.get("Y") or 0)) > 1e-6:
                    nav_pose = (float(pp.get("X")), float(pp.get("Y")))
                    nav_dist = pose_deviation_m(
                        {"X": nav_pose[0], "Y": nav_pose[1]}, target_m)
            if nav_dist is None or nav_dist <= arrive_tol:
                reached = True
            else:
                log("[导航] 忽略到达事件: 位姿偏差 %.2fm > %.2fm"
                    % (nav_dist, arrive_tol))
                area_arrived = False
        if area_node_done:
            if nav_dist is None or nav_dist > arrive_tol:
                # 日志里还没有位姿时先读一次, 避免"节点完成但实际差很远"
                pp = read_pose(st)
                if abs(float(pp.get("X") or 0)) > 1e-6 \
                        or abs(float(pp.get("Y") or 0)) > 1e-6:
                    nav_pose = (float(pp.get("X")), float(pp.get("Y")))
                    nav_dist = pose_deviation_m(
                        {"X": nav_pose[0], "Y": nav_pose[1]}, target_m)
            if nav_dist is None or nav_dist <= arrive_tol:
                reached = True
            else:
                log("[导航] 忽略 move_area 完成: 位姿偏差 %.2fm > %.2fm"
                    % (nav_dist, arrive_tol))
                area_node_done = False
        # 2) 兜底: 进入 zigzag 清扫路径 = 已到目标区域开始清扫
        if not reached and clean_path_seen and entered:
            if nav_dist is None or nav_dist <= arrive_tol:
                reached = True
                arrival_event = arrival_event or "进入清扫路径(兜底)"
        # 2.1) 兜底: 清扫结束事件; 位姿明显不在目标附近时不采纳
        if not reached and clean_evt and entered:
            if nav_dist is None or nav_dist <= clean_tol:
                reached = True
                arrival_event = arrival_event or (finish_evt + "(兜底)")
            elif not clean_far_logged:
                clean_far_logged = True
                log("[导航] 清扫结束兜底被忽略: 位姿偏差 %.2fm > %.2fm"
                    % (nav_dist, clean_tol))
        # 3) 其它 navigator/task node 只有位姿到目标附近才算
        if not reached and node_evt and nav_dist is not None \
                and nav_dist <= NAV_TOL_M:
            reached = True
        # 4) 状态兜底: 清扫完成并转到回充状态, 且位姿在目标附近;
        #    空闲/休眠/对桩中都不算到点
        if not reached and entered and status in done:
            if (nav_pose is None or nav_dist is None
                    or nav_dist > status_tol):
                # 日志位姿可能停在旧值, 兜底前强制读一次实时位姿
                pp = read_pose(st)
                if abs(float(pp.get("X") or 0)) > 1e-6 \
                        or abs(float(pp.get("Y") or 0)) > 1e-6:
                    nav_pose = (float(pp.get("X")), float(pp.get("Y")))
                    nav_dist = pose_deviation_m(
                        {"X": nav_pose[0], "Y": nav_pose[1]}, target_m)
            reached = nav_dist is None or nav_dist <= status_tol
            if reached:
                arrival_event = arrival_event or "清扫完成转回充(兜底)"
        if reached:
            arrived = True
            break
        sleep(1, stopped)
    elapsed = time.time() - t0
    if arrived and nav_pose is None:
        pp = read_pose(st)
        if abs(float(pp.get("X") or 0)) > 1e-6 \
                or abs(float(pp.get("Y") or 0)) > 1e-6:
            nav_pose = (float(pp.get("X")), float(pp.get("Y")))
    deviation = pose_deviation_m(
        {"X": nav_pose[0], "Y": nav_pose[1]} if nav_pose else {}, target_m)
    if arrived:
        log("[导航] 已到达目标区域: 状态=%s, 事件=%s, 节点位姿=%s, 偏差=%s"
            % (status_label(status) or status or "?",
               arrival_event or finish_evt or "-",
               ("(%.2f, %.2f)" % nav_pose) if nav_pose else "?",
               ("%.2fm" % deviation) if deviation is not None else "?"))
        log("[精度] 目标=(%.2f, %.2f), 到达=%s, 偏差=%s"
            % (target_m[0], target_m[1],
               ("(%.2f, %.2f)" % nav_pose) if nav_pose else "?",
               ("%.3fm" % deviation) if deviation is not None else "?"))
        if clear_on_arrival:
            # 到点直接暂停, 让机器人停住; 不碰任务管理器, 也不 stop_clean.
            # 机器人随后按正常回充流程回基站(用户 2026-12-03).
            try:
                st.post_event("/event/task_manager", "pause_clean_task", {})
            except Exception:
                pass
    else:
        if cleanup_on_failure:
            try:
                svc.stop_clean()
            except Exception:
                pass
            wait_idle(st, 25.0, stopped)
            try:
                svc.clear_area_info()
            except Exception:
                pass
        log("[导航] 划区清扫%s%s" % (
            "中止" if reason and reason != "用户停止" else "超时",
            ("：" + reason) if reason else ""))
    return {"arrived": arrived, "reason": reason, "pose": nav_pose,
            "deviation_m": deviation, "status": status,
            "event": arrival_event or finish_evt,
            "target_mm": center, "elapsed": elapsed}
