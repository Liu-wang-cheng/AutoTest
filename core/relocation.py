# -*- coding: utf-8 -*-
"""重定位测试：按实际房间分区取点, 逐点做「到点清扫 → 保存地图 → 删除 →
加载刚保存的地图 → 重新清扫 → 机器人重定位」并判定定位是否成功/准确。

每点流程(2026-11-30 定稿, 用户确认):
  1. **第 1 个点**: 导航到目标点, 定位成功并到达即算第一次, 不做地图操作;
  2. **第 2 点起**:
     · 到点后保持清扫 10 秒, 然后 `pause_clean_task` + `stop_clean` + 等空闲
       (地图操作必须在空闲状态做, 否则 upload_bkmap 会被忽略);
     · **原生保存当前地图**:
       `/event/task_manager` `app_sweeper_multi_map_save_map`
       → `/userdata/store/maps/<mapID>/map/<mapID>.bkmap`,
         路径注册在 `/userdata/store/maps/maps_info.json`;
     · **删除当前地图**: `/event/map_manager` `delete_map` (mapID→0);
     · **加载刚保存的 bkmap**: `/event/map_manager` `upload_bkmap`
       `{"bkmap_path": <maps_info 里的 bkmapPath>}`;
     · **重新开始清扫** → 机器人先重定位再清扫;
  3. **重定位不设工具侧超时**: 只认机器人自己的结果 ——
       · 成功: `relocation success` / `SLAM SVM MATCH SUCCESS` /
               `Done! location_type_[n]` / `MLS_DONE`;
       · 失败: `MLS_FAIL` / `Relocation Unsucess` / `relocation fail` /
               `Relocation time out` / `location_failed`;
  4. 双判据: 日志成功 **且** 重定位瞬间 `global_pose` 与暂停前位姿偏差
     <= 阈值(默认 0.2m);
  5. 定位方式按重定位期间实际位移区分原地/探索。
"""
import hashlib
import json
import math
import os
import re
import time
from datetime import datetime

from core.apos.charger_zone import charger_mm as _charger_mm
from core.apos.faults import (event_name, fault_events_in_lines,
                              read_remote_fault_events)
from core.apos.map_data import (MAP_TAR_PATH, active_map_id, get_map_id,
                                invalidate_shared_map, map_info, maps_info,
                                maps_info_path, parse_map_tar, read_active_map)

# 兼容旧名字: 地图读取统一挪到 map_data(所有页面共用同一条读取路径)
_map_info = map_info
_active_map_id = active_map_id
_get_map_id = get_map_id
_maps_info = maps_info
_maps_info_path = maps_info_path
from core.apos.mcu import McuStream
from core.apos.service import ParamService
from core.apos.status import (CLEAN_STATUSES, IDLE_STATUSES,
                              status_label as _status_label)
from core.apos.stream import UploadStream
from core.apos.test_runtime import set_sweep_only, status as _status
from core.driver import (BASE_DIR, REPORT_SUBDIRS, test_log_path,
                         unique_path)
from core.endurance import _abs_out_dir, _fmt_duration, _now
from core.area_clean_nav import (STEP_GAP_S as NAV_STEP_GAP_S,
                                 navigate_area_clean,
                                 read_status as nav_read_status)
from core.charge_guard import (battery_pct as _guard_battery_pct,
                               wait_charge_to, wait_ready_before_test)
from core.loop_clean import point_area_entry

#: 默认参数
POINT_COUNT = 30
NAV_TIMEOUT_S = 0.0            # 不设导航超时(用户 2026-12-04): 0=一直等到达
NAV_RETRIES = 3                # 同一点连续导航失败上限(达到即跳过)
MOVE_TARGET_TOL_M = 0.25       # move_target 到点容差(比定点清扫导航更精确)
ARRIVE_TOL_M = 1.05            # 到达点位容差(点是小区域, 停在区域内即可)
POSE_TOL_M = 0.20              # 重定位后位姿与目标偏差阈值
POINT_SIDE_MM = 1500           # 重定位后重新清扫/判定区域边长(与 AP 一致)
NAV_SIDE_MM = 300              # 导航到点使用 300mm 区域(用户 2026-12-04)
RESUME_SIDE_MM = 300           # 重定位后重新下发清扫区域 300mm×300mm

_STREAM_PATHS = ("/CleanTask/CleanAppStatus",
                 "/BatteryBattery/BatteryLevel")

#: 重定位方式: 探索定位(日志里 move_location 会走 explore)
_EXPLORE_MARKERS = ("start explore relocation",
                    "start explore simple relocation",
                    "mls_explore_location",
                    "location_type_[1]")
_INPLACE_MARKERS = ("location_type_[0]",)
#: 匹配成功的瞬间(早于 move_location 的 GO_BACK/Done):
#: 「定位移动距离」只统计到这一刻, 之后机器人回位/去清扫目标点的转场
#: 不能算进来(用户 2026-12-01)
_MATCH_MARKERS = (
    "slam svm match success",
    "slam_match_success_ = lidar_match_result_success",
    "clean_location_success",
    "clean_explore_relocation_success",
)
_SUCCESS_MARKERS = (
    "slam svm match success",
    "slam_match_success_ = lidar_match_result_success",
    "clean_location_success",
    "clean_explore_relocation_success",
    "done! location_type_[",
    "mls_done",
    "relocation success",
)
#: 定位阶段正常结束(简单定位/原地定位不一定打 SVM 匹配日志)
_FINISH_MARKERS = (
    "ns_location finish",
    "cleanstatushandler - ns_location finish",
    "slam_node_location_done",
    "navigator_node_done",
)
#: 真正表示"重定位任务结束"的标记; SVM 匹配成功只说明本次匹配成功,
#: 固件可能还会继续探索/二次匹配, 不能立刻结束/停机
_TASK_DONE_MARKERS = _FINISH_MARKERS + (
    "done! location_type_[",
    "mls_done",
    "relocation success",
)
#: 单次匹配尝试失败: 固件会继续探索/重试, 不能当最终失败
_ATTEMPT_FAIL_MARKERS = (
    "lidar_match_result_failed",
    "slam_match_success_ = lidar_match_result_failed",
)
_FAIL_MARKERS = (
    "relocation fail",
    "relocation unsucess",
    "relocation time out",
    "fail to relocate",
    "location_failed",
    "mls_fail",
)
#: 需要人工解除的硬件故障: 离地/地检异常/越障辅助轮异常, 触发即停止测试
_FATAL_FAULTS = frozenset({
    "pickup", "error_drop", "error_self_test_monitor_drop_false_trigger",
    "error_wheel_lift_error", "error_wheel_lift_left_open_short_circuit",
    "error_wheel_lift_right_open_short_circuit",
})
#: 测试自身暂停任务产生的状态事件, 不是机器人硬件故障, 不计入
#: "连续3次故障"重试/停止判定(用户 2026-12-04)
_FAULT_EVENTS_IGNORE = frozenset({
    "error_status_pause_auto_test_running",
})
#: 启动重定位: 清扫任务内部也是发这个事件(键名来自机器人日志实测)
RELOCATION_EVENT = {
    "node_name": "move_location",
    "cleanresume": False,
    "is_car_move": False,
    "need_explore": True,
    "operation": "nomal",
}

#: 到点后先清扫多少秒, 再暂停去操作地图
CLEAN_SETTLE_S = 10
#: 地图操作之间的间隔(秒): 太快会出时序问题(用户 2026-11-30)
GAP_S = 5.0
#: 重定位成功后等机器人重新进入清扫路径(zigzag)的超时(秒)
#: 重定位后等待回目标区域的上限; 0=不限(用户 2026-12-04: 只由设备
#: 报不可达/机器人报错/回充/用户停止中止, 不按时间截断)
RESUME_TIMEOUT_S = 0.0
#: 重新进入清扫路径时, 位姿离目标点的允许偏差(区域半对角线约 1.06m)
RESUME_DEV_TOL_M = 2.0
#: 原生保存当前地图(打包成已注册 bkmap), 走 task_manager 事件
SAVE_MAP_EVENT = ("/event/task_manager", "app_sweeper_multi_map_save_map")


# ── 纯函数: 点位采样 ──────────────────────────────────────────────

def _forbid_areas(map_data):
    """从地图 area_info 里取禁区多边形列表。"""
    areas = (map_data or {}).get("areas") or {}
    if isinstance(areas, dict):
        return areas.get("forbidAreaValue") or []
    return []


def _grid_world_mm(col, row, meta):
    res = float(meta.get("resolution") or 0.05)
    x0 = float(meta.get("x_min") or 0.0)
    y0 = float(meta.get("y_min") or 0.0)
    return (int(round((x0 + (col + 0.5) * res) * 1000)),
            int(round((y0 + (row + 0.5) * res) * 1000)))


def _seg_world_mm(x, y, meta):
    res = float(meta.get("resolution") or 0.05)
    x0 = float(meta.get("x_min") or 0.0)
    y0 = float(meta.get("y_min") or 0.0)
    return (int(round((x0 + (x + 0.5) * res) * 1000)),
            int(round((y0 + (y + 0.5) * res) * 1000)))


def room_id_at(map_data, x_mm, y_mm):
    """世界坐标(毫米)所在房间 id; 不在房间/未知区域返回 0.

    优先用 App 分区栅格(grid, 值 1..N = 房间 id), 回退分割图 segment。
    用于"同房间连续 3 点不可达则排除该房间"(用户 2026-12-04)。
    """
    if not isinstance(map_data, dict):
        return 0
    sources = ((map_data.get("grid"), map_data),
               (map_data.get("segment"), map_data.get("segment_meta")))
    for arr, meta in sources:
        if not arr or not isinstance(meta, dict):
            continue
        w = int(meta.get("width") or 0)
        h = int(meta.get("height") or 0)
        res = float(meta.get("resolution") or 0.05)
        if w <= 0 or h <= 0 or res <= 0:
            continue
        col = int(math.floor(
            (float(x_mm) / 1000.0 - float(meta.get("x_min") or 0.0)) / res))
        row = int(math.floor(
            (float(y_mm) / 1000.0 - float(meta.get("y_min") or 0.0)) / res))
        if not (0 <= col < w and 0 <= row < h):
            continue
        try:
            v = int(arr[row * w + col])
        except (IndexError, ValueError):
            continue
        if v not in (0, 15, 127, 255):
            return v
    return 0


def _grid_free(grid, meta, x_mm, y_mm, radius_cells=2):
    """世界坐标(mm)周围 radius 格是否都可通行。

    地图值: 0=障碍, 127=未知/图外, 1..126=可通行 —— 只有 1..126 算自由。
    占用栅格与分割图分辨率/原点可能不同, 用各自的 meta 换算。
    """
    if not grid or not meta:
        return True
    w = int(meta.get("width") or 0)
    h = int(meta.get("height") or 0)
    res = float(meta.get("resolution") or 0.05)
    x0 = float(meta.get("x_min") or 0.0)
    y0 = float(meta.get("y_min") or 0.0)
    if w <= 0 or h <= 0 or res <= 0:
        return True
    col = int((x_mm / 1000.0 - x0) / res)
    row = int((y_mm / 1000.0 - y0) / res)
    r = int(radius_cells)
    if col < r or row < r or col >= w - r or row >= h - r:
        return False
    for dy in range(-r, r + 1):
        base = (row + dy) * w
        for dx in range(-r, r + 1):
            # 地图值: 0=障碍, 127=未知/图外, 1..126=可通行
            if grid[base + col + dx] in (0, 127):
                return False
    return True


def _point_in_poly(x, y, pts):
    inside = False
    n = len(pts)
    j = n - 1
    for i in range(n):
        xi, yi = pts[i][0], pts[i][1]
        xj, yj = pts[j][0], pts[j][1]
        if ((yi > y) != (yj > y)) and \
                (x < (xj - xi) * (y - yi) / (yj - yi + 1e-12) + xi):
            inside = not inside
        j = i
    return inside


def _in_forbid(x_mm, y_mm, forbid_areas):
    for area in forbid_areas or ():
        if not isinstance(area, dict):
            continue
        if area.get("active") not in ("forbid", True):
            continue
        pts = area.get("vertexs") or []
        if len(pts) >= 3 and _point_in_poly(x_mm, y_mm, pts):
            return True
    return False


def _dist_seg2(px, py, ax, ay, bx, by):
    """点到线段的最短距离平方."""
    dx, dy = bx - ax, by - ay
    if dx == 0 and dy == 0:
        return (px - ax) ** 2 + (py - ay) ** 2
    t = ((px - ax) * dx + (py - ay) * dy) / float(dx * dx + dy * dy)
    t = max(0.0, min(1.0, t))
    cx, cy = ax + t * dx, ay + t * dy
    return (px - cx) ** 2 + (py - cy) ** 2


def _near_forbid(x_mm, y_mm, forbid_areas, margin_mm=300):
    """点是否在禁区内, 或距禁区边界不足 margin(毫米)."""
    m2 = float(margin_mm) ** 2
    for area in forbid_areas or ():
        if not isinstance(area, dict):
            continue
        if area.get("active") not in ("forbid", True):
            continue
        pts = area.get("vertexs") or []
        if len(pts) < 3:
            continue
        if _point_in_poly(x_mm, y_mm, pts):
            return True
        n = len(pts)
        for i in range(n):
            ax, ay = pts[i][0], pts[i][1]
            bx, by = pts[(i + 1) % n][0], pts[(i + 1) % n][1]
            if _dist_seg2(x_mm, y_mm, ax, ay, bx, by) <= m2:
                return True
    return False


def _farthest_points(cands, k):
    """房间内最远点采样: 先取靠中心的一个, 之后每次取离已选点最远的。"""
    k = int(k)
    if k <= 0 or not cands:
        return []
    if k >= len(cands):
        return list(cands)
    cx = sum(p[0] for p in cands) / float(len(cands))
    cy = sum(p[1] for p in cands) / float(len(cands))
    first = min(cands, key=lambda p: (p[0] - cx) ** 2 + (p[1] - cy) ** 2)
    chosen = [first]
    chosen_set = {first}
    nearest = [float("inf")] * len(cands)
    # 用第一个点更新最近距离
    for i, p in enumerate(cands):
        nearest[i] = (p[0] - first[0]) ** 2 + (p[1] - first[1]) ** 2
    while len(chosen) < k:
        idx = max(range(len(cands)), key=lambda i: nearest[i])
        p = cands[idx]
        if p in chosen_set:
            break
        chosen.append(p)
        chosen_set.add(p)
        for i, q in enumerate(cands):
            d = (q[0] - p[0]) ** 2 + (q[1] - p[1]) ** 2
            if d < nearest[i]:
                nearest[i] = d
    return chosen


def _allocate_rooms(rooms, count):
    """先给每个房间 1 个点, 剩余按候选面积比例分配。"""
    items = [(k, v) for k, v in rooms.items() if v]
    if not items:
        return {}
    items.sort(key=lambda kv: len(kv[1]), reverse=True)
    if count <= len(items):
        return {k: 1 for k, _v in items[:count]}
    alloc = {k: 1 for k, _v in items}
    remaining = count - len(items)
    total = sum(len(v) for _k, v in items) or 1
    quotas = {k: len(v) * float(remaining) / total for k, v in items}
    for k in alloc:
        alloc[k] += int(quotas[k])
    # 四舍五入的余数按小数部分从大到小补
    rem = count - sum(alloc.values())
    if rem > 0:
        order = sorted(quotas.items(),
                       key=lambda kv: kv[1] - int(kv[1]), reverse=True)
        for k, _q in order:
            if rem <= 0:
                break
            alloc[k] += 1
            rem -= 1
    # 单房间最多不超过它的候选数
    for k, _v in items:
        alloc[k] = min(alloc[k], len(rooms[k]))
    # 若因上限缩水, 补给还有余量的房间
    short = count - sum(alloc.values())
    while short > 0:
        grew = False
        for k, _v in items:
            if short <= 0:
                break
            if alloc[k] < len(rooms[k]):
                alloc[k] += 1
                short -= 1
                grew = True
        if not grew:
            break
    return alloc


def sample_points(segment, seg_meta, count=POINT_COUNT, min_dist_m=1.0,
                  edge_cells=4, grid=None, grid_meta=None,
                  forbid_areas=None, exclude=None, blocked=None,
                  block_radius_mm=1000, exclude_rooms=None,
                  forbid_margin_mm=300, charger_pose=None,
                  charger_clear_mm=300):
    """从房间分割图里采样 count 个覆盖各房间的点位(毫米坐标)。

    候选格: 分割 id 不是 0/15/255, 且上下左右 edge_cells 格内仍是同一房间
    (避开墙边/门口)。传入 grid/grid_meta 时再要求点位周围都是自由格(127);
    传入 forbid_areas 时排除禁区多边形; exclude 里的坐标(毫米)不再选
    (区域不可达自动换点时用)。

    点位分配: **每个房间至少 1 个点**, 其余按各房间候选数量(面积)比例分配,
    房间内用最远点采样铺开 —— 保证 30 个点覆盖整张地图的实际分区。

    不传 grid/forbid 时保持旧的全局最小间距贪心(兼容单测/旧调用)。
    """
    if not segment or not seg_meta or count <= 0:
        return []
    w = int(seg_meta.get("width") or 0)
    h = int(seg_meta.get("height") or 0)
    res = float(seg_meta.get("resolution") or 0.05)
    x0 = float(seg_meta.get("x_min") or 0.0)
    y0 = float(seg_meta.get("y_min") or 0.0)
    if w <= 2 * edge_cells or h <= 2 * edge_cells or res <= 0:
        return []
    edge = int(edge_cells)
    step = 2
    excl = {(int(x), int(y)) for x, y in (exclude or ())}
    blocked = [(float(x), float(y)) for x, y in (blocked or ())]
    ex_rooms = {int(v) for v in (exclude_rooms or ())}
    br2 = float(block_radius_mm) ** 2
    charger_xy = _charger_mm(charger_pose)
    charger_r2 = float(charger_clear_mm) ** 2

    def _blocked(xm, ym):
        return any((xm - bx) ** 2 + (ym - by) ** 2 <= br2
                   for bx, by in blocked)
    rooms = {}
    if grid and grid_meta:
        # 栅格图里的 1..N 就是 App 的实际房间分区(room id), 按房间取候选点
        gw = int(grid_meta.get("width") or 0)
        gh = int(grid_meta.get("height") or 0)
        if gw <= 2 * edge or gh <= 2 * edge:
            return []
        seg_ids = {v for v in set(segment) if v not in (0, 15, 255)}
        grid_ids = {v for v in set(grid) if v != 127}
        room_ids = seg_ids & grid_ids
        if not room_ids:
            room_ids = {v for v in grid_ids if 0 < v < 127}
        # 墙边留足余量: 至少 8 格(40cm)内都还是同一房间, 避免选到
        # 太靠墙/门口的点导致无法到达(用户 2026-12-04)
        clear = max(int(edge), 8)
        offs = sorted({-clear, -clear // 2, 0, clear // 2, clear})
        for row in range(clear, gh - clear, step):
            base = row * gw
            for col in range(clear, gw - clear, step):
                v = grid[base + col]
                if v not in room_ids or v in ex_rooms:
                    continue
                ok = True
                for dy in offs:
                    r = (row + dy) * gw
                    for dx in offs:
                        if grid[r + col + dx] != v:
                            ok = False
                            break
                    if not ok:
                        break
                if not ok:
                    continue
                xm, ym = _grid_world_mm(col, row, grid_meta)
                if excl and (int(xm), int(ym)) in excl:
                    continue
                if forbid_areas and _near_forbid(
                        xm, ym, forbid_areas, forbid_margin_mm):
                    continue
                if charger_xy is not None and \
                        (xm - charger_xy[0]) ** 2 + \
                        (ym - charger_xy[1]) ** 2 <= charger_r2:
                    continue
                if blocked and _blocked(xm, ym):
                    continue
                rooms.setdefault(v, []).append((xm, ym))
    else:
        for y in range(edge, h - edge, step):
            base = y * w
            for x in range(edge, w - edge, step):
                v = segment[base + x]
                if v in (0, 15, 255) or v in ex_rooms:
                    continue
                ok = True
                for dy in (-edge, 0, edge):
                    row = (y + dy) * w
                    for dx in (-edge, 0, edge):
                        if segment[row + x + dx] != v:
                            ok = False
                            break
                    if not ok:
                        break
                if not ok:
                    continue
                xm, ym = _seg_world_mm(x, y, seg_meta)
                if excl and (int(xm), int(ym)) in excl:
                    continue
                if forbid_areas and _near_forbid(
                        xm, ym, forbid_areas, forbid_margin_mm):
                    continue
                if charger_xy is not None and \
                        (xm - charger_xy[0]) ** 2 + \
                        (ym - charger_xy[1]) ** 2 <= charger_r2:
                    continue
                if blocked and _blocked(xm, ym):
                    continue
                rooms.setdefault(v, []).append((xm, ym))
    if not rooms:
        return []
    if not grid and not forbid_areas:
        # 旧行为: 全局最小间距贪心(用分割格坐标, 避免大图 O(n²) 过慢)
        cand = []
        for y in range(edge, h - edge, step):
            base = y * w
            for x in range(edge, w - edge, step):
                v = segment[base + x]
                if v in (0, 15, 255) or v in ex_rooms:
                    continue
                ok = True
                for dy in (-edge, 0, edge):
                    row = (y + dy) * w
                    for dx in (-edge, 0, edge):
                        if segment[row + x + dx] != v:
                            ok = False
                            break
                    if not ok:
                        break
                if ok:
                    if excl or blocked or charger_xy is not None:
                        xm, ym = _seg_world_mm(x, y, seg_meta)
                        if excl and (int(xm), int(ym)) in excl:
                            continue
                        if charger_xy is not None and \
                                (xm - charger_xy[0]) ** 2 + \
                                (ym - charger_xy[1]) ** 2 <= charger_r2:
                            continue
                        if blocked and _blocked(xm, ym):
                            continue
                    cand.append((x, y))
        pts = []
        for md in (min_dist_m, 0.8, 0.6, 0.4, 0.25, 0.0):
            md_cells = max(0.0, md / res)
            pts = []
            for x, y in cand:
                if md_cells <= 0 or all(
                        (x - px) ** 2 + (y - py) ** 2 >= md_cells ** 2
                        for px, py in pts):
                    pts.append((x, y))
                    if len(pts) >= count:
                        break
            if len(pts) >= count:
                break
        return [(int(round((x0 + (x + 0.5) * res) * 1000)),
                 int(round((y0 + (y + 0.5) * res) * 1000)))
                for x, y in pts[:count]]

    alloc = _allocate_rooms(rooms, count)
    out = []
    for room_id in sorted(alloc):
        out.extend(_farthest_points(rooms[room_id], alloc[room_id]))
    # 空间排序, 让点位顺序更顺路
    out.sort(key=lambda p: (p[1] // 500, p[0]))
    return out[:count]


def plan_points(map_data, count=POINT_COUNT):
    """按当前地图自动生成 count 个目标点位(排除禁区/墙边, 覆盖各房间)。

    GUI「生成点位」和测试开跑前采样共用, 保证预览点位与实际测试一致。
    """
    map_data = map_data or {}
    return sample_points(map_data.get("segment"),
                         map_data.get("segment_meta"), count,
                         grid=map_data.get("grid"), grid_meta=map_data,
                         forbid_areas=_forbid_areas(map_data),
                         forbid_margin_mm=300,
                         charger_pose=map_data.get("charger_pose"),
                         charger_clear_mm=300)


# ── 纯函数: 重定位日志解析/判定 ───────────────────────────────────

def parse_relocation_logs(lines, info=None):
    """从设备日志行解析重定位信息(可多批合并: 传入上一轮的 info)。

    返回 {started, method, success, failed, match_pct, reason, evidence}。
    """
    info = info or {}
    info.setdefault("started", False)
    info.setdefault("method", "")
    info.setdefault("success", False)
    info.setdefault("finished", False)
    info.setdefault("failed", False)
    info.setdefault("match_pct", None)
    info.setdefault("reason", "")
    info.setdefault("evidence", [])
    info.setdefault("attempt_failures", [])
    info.setdefault("pose", None)
    info.setdefault("task_done", False)
    last_pose = None
    for line in lines or ():
        low = str(line).lower()
        m = re.search(r"(?:global_pose|fusion_pose)[^()]*\(\s*"
                      r"(-?[0-9.]+),\s*(-?[0-9.]+)", low)
        if m:
            try:
                last_pose = {"Result": True, "X": float(m.group(1)),
                             "Y": float(m.group(2))}
            except ValueError:
                pass
        if ("clean_relocation" in low or "location_start" in low
                or "slam_node_location" in low
                or "node_name:move_location" in low):
            info["started"] = True
        if any(k in low for k in _EXPLORE_MARKERS):
            info["method"] = "探索定位"
        elif any(k in low for k in _INPLACE_MARKERS):
            info["method"] = info["method"] or "原地定位"
        m = re.search(r"relocation match percentage:\s*([0-9.]+)", low)
        if m:
            try:
                info["match_pct"] = float(m.group(1))
            except ValueError:
                pass
        if any(k in low for k in _SUCCESS_MARKERS):
            info["success"] = True
            info["finished"] = True
            info["failed"] = False
            info["reason"] = ""
            if last_pose is not None:
                info["pose"] = last_pose
            info["evidence"].append(line.strip()[:200])
        elif any(k in low for k in _FINISH_MARKERS):
            info["finished"] = True
            info["evidence"].append(line.strip()[:200])
        if any(k in low for k in _TASK_DONE_MARKERS):
            info["task_done"] = True
        # 单次匹配失败只记录, 固件会重试; 后面若成功仍算成功
        for marker in _ATTEMPT_FAIL_MARKERS:
            if marker in low:
                info["attempt_failures"].append(line.strip()[:160])
                info["evidence"].append(line.strip()[:200])
                break
        for marker in _FAIL_MARKERS:
            if marker in low:
                info["failed"] = True
                info["success"] = False
                if not info.get("reason"):
                    info["reason"] = line.strip()[:160]
                info["evidence"].append(line.strip()[:200])
                break
    # 没有出现探索定位标记但定位完成/成功 -> 就是原地定位成功了
    if not info.get("method") and (info.get("success") or info.get("finished")):
        info["method"] = "原地定位"
    info["evidence"] = info["evidence"][-12:]
    return info


def pose_deviation_m(pose, target_mm):
    """位姿(米)与目标点(毫米)的距离; 位姿无效返回 None。"""
    if not isinstance(pose, dict) or not pose.get("Result"):
        return None
    try:
        x = float(pose.get("X")) * 1000.0
        y = float(pose.get("Y")) * 1000.0
    except (TypeError, ValueError):
        return None
    return math.hypot(x - float(target_mm[0]), y - float(target_mm[1])) / 1000.0


def pose_distance_m(a, b):
    """两个位姿(米)之间的距离; 任一无效返回 None。"""
    for p in (a, b):
        if not isinstance(p, dict) or not p.get("Result"):
            return None
    try:
        return math.hypot(float(a.get("X")) - float(b.get("X")),
                          float(a.get("Y")) - float(b.get("Y")))
    except (TypeError, ValueError):
        return None


def relocation_method(parsed_method="", max_move_m=None):
    """定位方式: 机器人重定位期间是否真的移动过。

    固件里 `move_location` 的日志对两种方式都会打 "Start explore relocation",
    所以不能只靠日志文本。用重定位期间(相对到点位姿)的最大位移判断:
    基本没动 -> 原地定位; 明显移动(去探索) -> 探索定位。
    """
    if max_move_m is not None:
        try:
            return "探索定位" if float(max_move_m) > 0.30 else "原地定位"
        except (TypeError, ValueError):
            pass
    return parsed_method or "未知"


def reported_deviation(explored, endpoint_dev, max_move=None, moved=False):
    """报告「定位移动距离」列显示的数值。

    - 原地定位: 重定位结束时位姿相对基准位姿的净位移;
    - 探索定位: 定位期间机器人**实际移动的最大距离**(用户 2026-12-01;
      探索位移本来就不作失败判据, 显示移动距离更有参考价值), 终点净位移
      由调用方另存 `endpoint_dev` 追溯。
    """
    if explored:
        if not moved or max_move is None:
            return None
        return round(float(max_move), 3)
    return round(float(endpoint_dev), 3) if endpoint_dev is not None else None


def pose_in_area(pose, center_mm, side_mm=POINT_SIDE_MM):
    """位姿是否落在以 center_mm 为中心、边长为 side_mm 的矩形区域内。

    机器人到点是在 1.5×1.5m 区域内清扫, 会优先走到区域边缘开始, 所以
    “是否在区域内”比“离中心/暂停点多远”更符合实际(用户 2026-12-01)。
    """
    if not isinstance(pose, dict) or not pose.get("Result"):
        return None
    try:
        x = float(pose.get("X")) * 1000.0
        y = float(pose.get("Y")) * 1000.0
    except (TypeError, ValueError):
        return None
    half = float(side_mm) / 2.0
    return (abs(x - float(center_mm[0])) <= half
            and abs(y - float(center_mm[1])) <= half)


def judge_relocation(parsed, pose, target, pose_tol_m=POSE_TOL_M,
                     explored_m=None, area_center=None,
                     area_side_mm=POINT_SIDE_MM):
    """双判据: 日志成功 + 位姿在目标清扫区域内。

    target 可以是 (x_mm, y_mm) 或一个参考位姿 dict(推荐传“到点时的位姿”,
    这样偏差衡量的是重定位本身的准确度, 而不是机器人停在区域边缘的距离)。

    area_center: 目标点(mm)。原地定位时优先用“位姿是否落在目标
    1.5×1.5m 清扫区域内”判定 —— 机器人会走到区域边缘清扫, 用离中心/
    暂停点的距离判会误杀(用户 2026-12-01)。不传时退回旧的偏差阈值逻辑。

    explored_m: 重定位期间相对参考位姿的最大位移。固件的“探索定位”会
    驱动机器人去找特征(实测可达 5~13m), 这时终点位姿和暂停点本来就不是
    同一个物理位置, 偏差只反映探索移动, 不能当精度判据; 只要固件报成功
    (且调用方校验地图一致), 就判成功并把偏差标为“探索位移”。
    """
    if isinstance(target, dict):
        deviation = pose_distance_m(pose, target)
    else:
        deviation = pose_deviation_m(pose, target)
    if parsed.get("failed"):
        return {"success": False, "deviation": deviation, "explored": False,
                "reason": parsed.get("reason") or "机器人报告重定位失败"}
    if not (parsed.get("success") or parsed.get("finished")):
        return {"success": False, "deviation": deviation, "explored": False,
                "reason": "未捕获到重定位完成信号"}
    try:
        explored = (explored_m is not None and float(explored_m) > 0.30)
    except (TypeError, ValueError):
        explored = False
    if explored:
        return {"success": True, "deviation": deviation, "explored": True,
                "reason": ""}
    if area_center is not None:
        in_area = pose_in_area(pose, area_center, area_side_mm)
        if in_area is None:
            return {"success": False, "deviation": None, "explored": False,
                    "reason": "重定位后读不到位姿"}
        if in_area:
            return {"success": True, "deviation": deviation,
                    "explored": False, "reason": ""}
        return {"success": False, "deviation": deviation, "explored": False,
                "reason": "重定位后位姿不在目标 %.1f×%.1f m 清扫区域内"
                          % (float(area_side_mm) / 1000.0,
                             float(area_side_mm) / 1000.0)}
    if deviation is None:
        return {"success": False, "deviation": None, "explored": False,
                "reason": "重定位后读不到位姿"}
    if deviation > float(pose_tol_m):
        return {"success": False, "deviation": deviation, "explored": False,
                "reason": "位姿偏差 %.2fm 超过阈值 %.2fm"
                          % (deviation, float(pose_tol_m))}
    return {"success": True, "deviation": deviation, "explored": False,
            "reason": ""}


def judge_cleaning_resume(resume_path, resume_dev,
                          dev_tol_m=RESUME_DEV_TOL_M):
    """重定位成功后必须重新进入清扫路径(zigzag)。

    正常重定位成功后固件会接着清扫: 原地定位马上续扫, 探索定位先回到
    目标区域再进入 zigzag。若超时没进清扫路径, 或者进入时位姿离目标点
    很远(在别处清扫), 都说明清扫任务没有真正恢复。
    """
    if not resume_path:
        return False, "重定位成功但超时未进入清扫路径"
    if resume_dev is not None and resume_dev > float(dev_tol_m):
        return False, "重新清扫起点偏离目标 %.2fm" % resume_dev
    return True, ""


# ── 运行器 ────────────────────────────────────────────────────────

def _pose(st):
    try:
        data = st.call_service("/MapData/GetSlamPose", {}, timeout_ms=8000)
    except Exception:
        return {}
    return (data or {}).get("data") or {}


def _pose_reset_like(pose, target_mm):
    """位姿贴近地图原点(<0.2m)但目标离原点很远时, 视为复位值。

    地图重载/重定位瞬间 global_pose 可能停在原点附近(非精确 0),
    `_pose_usable` 会误认为有效, 算出来就是"到原点的距离"。
    """
    if not _pose_usable(pose):
        return False
    try:
        x = float(pose.get("X") or 0) * 1000.0
        y = float(pose.get("Y") or 0) * 1000.0
        t = math.hypot(float(target_mm[0]), float(target_mm[1]))
        return math.hypot(x, y) < 200.0 and t > 2000.0
    except (TypeError, ValueError):
        return False


def _pose_usable(pose):
    """重定位过程中位姿会被复位成精确的 (0,0,0), 这种不算有效采样。

    阈值取极小值而不是 0.01: 桩/地图原点附近的真实位姿可能就是 (0.006,-0.004),
    不能被当成复位值误杀。
    """
    if not isinstance(pose, dict) or not pose.get("Result"):
        return False
    try:
        return not (abs(float(pose.get("X") or 0)) < 1e-6
                    and abs(float(pose.get("Y") or 0)) < 1e-6)
    except (TypeError, ValueError):
        return False



#: 兼容旧名字: 故障事件提取统一走 core.apos.faults.fault_events_in_lines
_fault_events_in = fault_events_in_lines


def _map_fingerprint(map_data):
    """地图内容指纹(栅格+分割图+尺寸/原点), 判断重定位后是否被重建。"""
    h = hashlib.sha1()
    h.update(map_data.get("grid") or b"")
    h.update(map_data.get("segment") or b"")
    h.update(("%sx%s@%s,%s,%s"
              % (map_data.get("width"), map_data.get("height"),
                 map_data.get("resolution"), map_data.get("x_min"),
                 map_data.get("y_min"))).encode("utf-8"))
    return h.hexdigest()




def _save_map_snapshot(base, map_data, mapid=""):
    """把本次测试用的地图(栅格+分割图+元数据)存进报告目录。

    Excel 报告要用它画「目标点位图」并标注每个点的序号/结果; 测试结束后
    机器人地图可能被重建/替换, 所以开测时就把快照落到报告目录里。
    """
    try:
        import base64
        import zlib
        grid = bytes(map_data.get("grid") or b"")
        if not grid:
            return ""
        obj = {
            "map_id": str(mapid or ""),
            "width": int(map_data.get("width") or 0),
            "height": int(map_data.get("height") or 0),
            "resolution": float(map_data.get("resolution") or 0),
            "x_min": float(map_data.get("x_min") or 0),
            "y_min": float(map_data.get("y_min") or 0),
            "grid": base64.b64encode(zlib.compress(grid)).decode("ascii"),
        }
        # 充电桩位置/朝向 + 禁区多边形: 报告点位图要画充电桩禁区(用户 2026-12-04)
        if map_data.get("charger_pose"):
            obj["charger_pose"] = map_data.get("charger_pose")
        if map_data.get("charger_phi") is not None:
            obj["charger_phi"] = map_data.get("charger_phi")
        if map_data.get("charger_zone"):
            obj["charger_zone"] = map_data.get("charger_zone")
        seg = bytes(map_data.get("segment") or b"")
        seg_meta = map_data.get("segment_meta") or {}
        if seg and seg_meta:
            obj["segment"] = base64.b64encode(
                zlib.compress(seg)).decode("ascii")
            obj["segment_meta"] = {
                k: seg_meta.get(k) for k in
                ("width", "height", "resolution", "x_min", "y_min")}
        # 禁区多边形(报告地图上要画出来, 否则看不出哪些区域不能去)
        areas = map_data.get("areas") or {}
        forbid = (areas.get("forbidAreaValue")
                  if isinstance(areas, dict) else None)
        if forbid:
            obj["forbid_areas"] = forbid
        path = os.path.join(base, "map.json")
        with open(path, "w", encoding="utf-8") as f:
            json.dump(obj, f, ensure_ascii=False)
        return path
    except Exception:
        return ""



def _real_map_change(st, mapid, base_ids):
    """活动地图是否发生了“真实”切换(换图/重建)。

    重定位过程中固件会建**临时地图**(实测 mapID=1), 它不会注册进
    maps_info; 只有 maps_info 里出现新的 mapId, 才算真正换图/重建。
    这样可以避免把定位过程的临时地图误判成定位失败。
    """
    cur = _active_map_id(st)
    if not cur or cur == str(mapid):
        return ""
    try:
        ids = {str(it.get("mapId"))
               for it in (_maps_info(st).get("maps") or [])}
    except Exception:
        return ""
    return cur if (ids - set(base_ids)) else ""


def _record_map_state(st, row, mapid):
    """记录当前活动地图 ID 是否还是原图(定位失败/建图/回充时用)。"""
    cur = _active_map_id(st)
    row["map_after_id"] = cur or None
    row["map_same"] = (str(cur) == str(mapid)) if cur else None
    return cur


def _restore_original_map(st, svc, mapid, bkmap, stopped, log):
    """当前活动地图不是原图(含地图丢失为空)时, 重载原图; 返回是否做了恢复。

    ★ 只在**点位开始前**调用, 不会在导航途中被定位临时地图误触发。
    ★ 活动地图为空(GetMapInfo 读不到)时也恢复; 先做 3 次去抖, 避免
      瞬时读取失败就把正常地图重新加载一遍。
    """
    mapid = str(mapid or "").strip()
    if not mapid:
        return False
    cur = _active_map_id(st)
    if not cur:
        for _ in range(3):
            time.sleep(0.5)
            cur = _active_map_id(st)
            if cur:
                break
    if str(cur) == mapid:
        return False
    if not cur:
        log("[地图] 活动地图丢失(空), 重新加载原图 %s…" % mapid)
    else:
        log("[地图] 当前地图为 %s, 不是原图 %s, 重新加载原图…"
            % (cur, mapid))
    _stop_clean_idle(st, svc, 20.0, stopped)
    _load_map(st, bkmap, mapid, log)
    _wait_idle(st, 10.0, stopped)
    return True



def _save_current_map(st, mcu, mapid, last_ts, log):
    """原生保存当前地图(打包成已注册 bkmap); 返回 (path, last_log_ts)。"""
    st.post_event(SAVE_MAP_EVENT[0], SAVE_MAP_EVENT[1], {})
    ok = False
    end = time.time() + 20
    while time.time() < end:
        time.sleep(0.5)
        if mcu is not None:
            for _t, line in mcu.log_since(last_ts):
                low = line.lower()
                if ("save bkmap ret = 1" in low
                        or "map_manager request save record success" in low):
                    ok = True
        last_ts = time.time()
        if ok:
            break
    path = _maps_info_path(st, mapid)
    if not path:
        path = "/userdata/store/maps/%s/map/%s.bkmap" % (mapid, mapid)
    count = len(_maps_info(st).get("maps") or [])
    invalidate_shared_map()
    log("[保存] 当前地图%s, bkmap=%s, maps_info 共 %d 张"
        % ("已保存" if ok else "保存等待超时", path, count))
    return path, last_ts


#: 复用一个 SSH 会话, 避免每个点位新开连接把机器人 dropbear 连接数占满
_SSH_CACHE = {"ip": "", "client": None}


def _ssh_close():
    c = _SSH_CACHE.get("client")
    _SSH_CACHE["client"] = None
    _SSH_CACHE["ip"] = ""
    if c is not None:
        try:
            c.close()
        except Exception:
            pass


def _ssh_get(ip, timeout=20):
    """取一个可复用的 SSH 连接; 断了才重连(用户 2026-11-30: 连接过多会连不上)。"""
    c = _SSH_CACHE.get("client")
    try:
        if (c is not None and _SSH_CACHE.get("ip") == str(ip)
                and c.get_transport() is not None
                and c.get_transport().is_active()):
            return c
    except Exception:
        pass
    _ssh_close()
    try:
        from core.apos.map_data import _connect
        client, _err = _connect(ip, timeout)
    except Exception:
        return None
    if client is not None:
        _SSH_CACHE["ip"] = str(ip)
        _SSH_CACHE["client"] = client
    return client


def _ssh_run(ip, cmd, timeout=20):
    client = _ssh_get(ip, timeout)
    if client is None:
        return ""
    try:
        _in, out, err = client.exec_command(cmd, timeout=timeout)
        return out.read().decode("utf-8", "replace")
    except Exception:
        _ssh_close()
        return ""


def _sweeper_pid(ip):
    """取 app_sweeper2 进程号 —— move_target 导航事件必须带 process_id。"""
    for cmd in ("pidof app_sweeper2",
                "pgrep -f '[a]pp_sweeper2' | head -n 1"):
        out = (_ssh_run(ip, cmd) or "").strip()
        for tok in out.split():
            if tok.isdigit():
                return int(tok)
    return None


def _read_device_info(st, ip=None):
    """读设备 SN / 固件版本: 优先走 APOS 推流属性(与续航测试一致)。

    属性读不到时回退 SSH 设备文件:
      - SN: /oem/bin/sys_data/custom.sn(客户 SN, 如 LDTest0012), 回退 sn;
      - 固件: /oem/bin/app/firmware_info.json 的 Model + Version。
    读不到不影响测试, 报告里显示「—」。
    """
    sn = ""
    firmware = ""
    try:
        info = st.read(["/System/CustomSN", "/System/FirmwareInfo"],
                       timeout_ms=2000) or {}
        sn = str(info.get("/System/CustomSN") or "").strip()
        fw = info.get("/System/FirmwareInfo")
        if isinstance(fw, str):
            fw = json.loads(fw)
        if isinstance(fw, dict) and fw.get("Model"):
            firmware = "%s %s" % (fw.get("Model", ""),
                                  fw.get("Version", ""))
    except Exception:
        pass
    if ip and (not sn or not firmware):
        # 推流订阅失败/属性取不到时回退设备文件
        try:
            if not sn:
                sn = (_ssh_run(ip, "cat /oem/bin/sys_data/custom.sn "
                                   "2>/dev/null") or "").strip()
                if not sn:
                    sn = (_ssh_run(ip, "cat /oem/bin/sys_data/sn "
                                       "2>/dev/null") or "").strip()
            if not firmware:
                raw = _ssh_run(ip, "cat /oem/bin/app/firmware_info.json "
                                   "2>/dev/null")
                fw = json.loads(raw) if (raw or "").strip() else {}
                if isinstance(fw, dict) and fw.get("Model"):
                    firmware = "%s %s" % (fw.get("Model", ""),
                                          fw.get("Version", ""))
        except Exception:
            pass
    return {"sn": sn, "firmware": firmware.strip()}


def _pack_full_bkmap(ip, path, timeout=20, attempts=3):
    """SSH 把当前 record 里的分割图/旧格式地图补进 bkmap 再打包。

    原生保存出来的 bkmap 是否带 map.segmentmap 取决于运行态 record:
    运行态有就带上, 运行态丢了(之前加载过无分区的图)保存出来也没有。
    这里从 /tmp/run/record/record/ 把分割图等补到根目录再打包, 作为兜底;
    并用 tar 列表校验 segment 确实在包里。

    机器人 SSH(dropbear) 会偶发 `Error reading SSH protocol banner`
    (连接重置); 这里用**单条复用的 SSH 会话**(断了才重连), 避免每个点位
    新开连接把设备 SSH 连接数占满(用户 2026-11-30 提醒)。
    """
    cmd = ("cd /tmp/run/record && "
           # 原生保存写出的 area_info.json 可能是最小版(242B), 不含
           # forbidAreaValue(禁区)/areaValue; 完整版在 record/record/,
           # 用它覆盖后再打包, 否则加载后禁区会消失。
           "if grep -q forbidAreaValue record/area_info.json 2>/dev/null; "
           "then cp -f record/area_info.json area_info.json; fi; "
           "cp -f record/map.segmentmap record/map_record.map "
           "record/map_record.json record/area_user.json . 2>/dev/null; "
           "tar -czf %s.tmp area_info.json charger_pose.json map.carpetmap "
           "map.gridmap navmap_bound.json path_map map.segmentmap "
           "map_record.map map_record.json area_user.json && "
           "mv %s.tmp %s && "
           "tar -tzf %s | grep -q 'map.segmentmap'"
           % (path, path, path, path))
    # SSH 偶发 banner 重置时 paramiko 会往 stderr 打整段 traceback, 刷屏;
    # 这里只保留最终结果, 不让日志被异常栈淹没。
    try:
        import logging as _logging
        _logging.getLogger("paramiko").setLevel(_logging.CRITICAL)
        _logging.getLogger("paramiko.transport").setLevel(_logging.CRITICAL)
    except Exception:
        pass
    for idx in range(max(1, int(attempts))):
        if idx:
            time.sleep(3)
        client = _ssh_get(ip, timeout)
        if client is None:
            continue
        try:
            _in, out, err = client.exec_command(cmd, timeout=timeout)
            out.read()
            err.read()
            if out.channel.recv_exit_status() == 0:
                return True
        except Exception:
            # 连接坏了就关掉, 下一轮 _ssh_get 会重连
            _ssh_close()
    return False


def _delete_current_map(st, log):
    st.post_event("/event/map_manager", "delete_map", {})
    for _ in range(12):
        time.sleep(0.5)
        if not _map_info(st).get("mapID"):
            log("[地图] 已删除当前地图")
            return True
    log("[地图] 删除失败: %s" % _map_info(st))
    return False


#: 测试前原图的独立备份目录(与回充测试共用, store 里的图被删也能恢复)
ORIGINAL_MAP_DIR = "/userdata/autotest/original_map"


def _backup_original_map(ip, mapid, bkmap, log):
    """测试开始前把当前原图备份到独立目录, 返回备份路径(失败返回 "")."""
    mapid = str(mapid or "").strip()
    if not mapid:
        return ""
    dst = "%s/%s.bkmap" % (ORIGINAL_MAP_DIR, mapid)
    srcs = [p for p in (
        bkmap,
        "/userdata/store/maps/%s/map/%s.bkmap" % (mapid, mapid),
        "/userdata/store/maps/%s.bkmap" % mapid,
        "%s/%s.bkmap" % (ORIGINAL_MAP_DIR, mapid),
    ) if p]
    for src in srcs:
        cmd = ("mkdir -p %s && cp -f %s %s.tmp && "
               "tar -tzf %s.tmp 2>/dev/null | grep -q 'map.segmentmap' && "
               "mv %s.tmp %s && echo OK"
               % (ORIGINAL_MAP_DIR, src, dst, dst, dst, dst))
        if "OK" in _ssh_run(ip, cmd):
            log("[准备] 已备份测试前地图: mapID=%s → %s" % (mapid, dst))
            return dst
    log("[准备] 测试前地图备份失败: mapID=%s" % mapid)
    return ""


def _load_map(st, path, mapid, log):
    """加载 bkmap 并校验 mapID; 失败时退回 store/测试前备份再试。"""
    candidates = [
        path,
        "/userdata/store/maps/%s.bkmap" % mapid,
        # 测试前备份: store 里的图被删/损坏时的兜底(用户 2026-12-08)
        "%s/%s.bkmap" % (ORIGINAL_MAP_DIR, mapid),
    ]
    for cand in candidates:
        if not cand:
            continue
        st.post_event("/event/map_manager", "upload_bkmap",
                      {"bkmap_path": cand})
        end = time.time() + 20
        while time.time() < end:
            time.sleep(0.5)
            if str(_map_info(st).get("mapID")) == str(mapid):
                invalidate_shared_map()
                log("[地图] 已加载 %s" % cand)
                return True
        log("[地图] 加载未生效: %s" % cand)
    return False


def run_relocation_test(ip, count=POINT_COUNT, pose_tol=POSE_TOL_M,
                        nav_timeout=NAV_TIMEOUT_S, nav_retries=NAV_RETRIES,
                        out_dir=None, log_fn=None, stop_event=None,
                        on_state=None, stream=None, mcu=None, targets=None):
    """执行重定位测试, 返回 (result, base_dir, report_path)。

    ★ 用户 2026-12-05: 不再修改机器人倾斜阈值。倾斜误报改由人工/IMU
      静态校准(`/ImuImu/SetImuAdjust`)处理, 避免 kill app_sweeper2
      耗尽管理器重启配额。

    on_state 事件:
      {"kind": "map", "map": {...}, "points": [(x_mm,y_mm), ...]}
      {"kind": "point", "index": i, "row": {...}}   # i 从 0 开始
      {"kind": "status", "text": "..."}
    """
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    base = (_abs_out_dir(out_dir) if out_dir else
            unique_path(_abs_out_dir(os.path.join(
                "reports", REPORT_SUBDIRS["reloc"], "reloc_%s" % stamp))))
    os.makedirs(base, exist_ok=True)
    run_log = test_log_path(BASE_DIR, "relocation", os.path.basename(base))

    def _log(msg):
        line = "[%s] %s" % (_now(), msg)
        try:
            with open(run_log, "a", encoding="utf-8") as f:
                f.write(line + "\n")
        except Exception:
            pass
        if log_fn is not None:
            log_fn(msg)

    def _stamp_point(row):
        """给点位补开始/结束时间与总耗时(成功/失败/异常距离都要有)."""
        try:
            now = time.time()
            begin = row.get("_begin_ts")
            if not begin:
                begin = now
                row["_begin_ts"] = begin
            if not row.get("start_time"):
                row["start_time"] = time.strftime(
                    "%H:%M:%S", time.localtime(begin))
            row["end_time"] = time.strftime("%H:%M:%S",
                                            time.localtime(now))
            if row.get("elapsed") is None:
                row["elapsed"] = round(now - begin, 1)
            row["total_elapsed"] = round(now - begin, 1)
        except Exception:
            pass

    def _emit(state):
        if state.get("kind") == "point":
            r = state.get("row")
            if isinstance(r, dict):
                _stamp_point(r)
                # 同步到落盘的那一行(emit 传的是 dict 副本)
                for stored in result.get("points") or []:
                    if stored.get("index") == r.get("index"):
                        for key in ("start_time", "end_time", "elapsed",
                                    "total_elapsed", "_begin_ts"):
                            if key in r:
                                stored[key] = r[key]
                        break
        if on_state is not None:
            try:
                on_state(state)
            except Exception:
                pass
        # 每个点结束就落盘一次, 中途被停/异常也能保住已完成的点位数据
        if state.get("kind") == "point":
            try:
                with open(os.path.join(base, "result.partial.json"),
                          "w", encoding="utf-8") as f:
                    json.dump(result, f, ensure_ascii=False, indent=1)
            except Exception:
                pass

    def _stopped():
        return stop_event is not None and stop_event.is_set()

    result = {"kind": "relocation", "ip": ip, "count": int(count),
              "project": "重定位测试",
              "pose_tol": float(pose_tol), "nav_timeout": float(nav_timeout),
              "nav_retries": int(nav_retries), "points": [],
              "start_time": _now(), "end_time": "", "completed": False,
              "end_reason": ""}

    own_stream = stream is None
    st = stream if stream is not None else UploadStream()
    if own_stream or not getattr(st, "running", False):
        ok = False
        for _ in range(20):
            if st.start(ip, list(_STREAM_PATHS), auto_restart=own_stream):
                ok = True
                break
            time.sleep(1.5)
        if not ok:
            raise RuntimeError("APOS 推送流连接失败: %s" % ip)
    # 复用设备页的 7809 流, 避免 AP 共存时多一条订阅
    own_mcu = mcu is None
    if mcu is None:
        mcu = McuStream()
    try:
        if not getattr(mcu, "running", False):
            mcu.start(ip)
    except Exception:
        if own_mcu:
            mcu = None
    svc = ParamService(None, stream=st, mcu=mcu)

    # 开测前准备: 电量守卫在前, 任务清理在后(顺序不能反)
    _prepare_test_start(st, svc, _log, _stopped)

    # 重定位测试统一用“仅扫模式”启动清扫(用户 2026-12-01)
    set_sweep_only(svc, _log)

    # 设备信息(报告要写 SN/固件版本; 读不到不影响测试)
    try:
        dev = _read_device_info(st, ip)
        result["sn"] = dev.get("sn") or ""
        result["firmware"] = dev.get("firmware") or ""
        if result["sn"] or result["firmware"]:
            _log("[准备] 设备 SN=%s 固件版本=%s"
                 % (result["sn"] or "?", result["firmware"] or "?"))
    except Exception:
        pass

    def _restart_stream():
        """APOS 推送会话失效后(下发全 -1)重建连接。

        自建流和共享流都重建同一个句柄; 共享流由设备页服务在测试结束后
        恢复全量订阅(worker 的 finally 会 resume_param_stream)。
        """
        try:
            st.stop()
        except Exception:
            pass
        time.sleep(1.5)
        for _ in range(10):            # 应用重启后可能要 10~15 秒才恢复
            try:
                if st.start(ip, list(_STREAM_PATHS), auto_restart=True):
                    time.sleep(1.0)
                    return True
            except Exception:
                pass
            time.sleep(1.5)
        return False

    _pose_fail_count = [0]

    # 7809 文本流可能漏掉具体硬件事件; 故障状态下用 SSH 补读 shm 事件名
    remote_fault_seen = set()
    try:
        remote_fault_seen = set(read_remote_fault_events(ip))
    except Exception:
        pass
    remote_fault_ts = [0.0]

    def _check_remote_faults(row, status):
        if status != "work_status_error":
            return
        now = time.time()
        if now - remote_fault_ts[0] < 60:
            return
        remote_fault_ts[0] = now
        try:
            for ev in read_remote_fault_events(ip):
                if ev in _FAULT_EVENTS_IGNORE:
                    continue
                if ev in remote_fault_seen:
                    continue
                remote_fault_seen.add(ev)
                if ev not in row["robot_errors"]:
                    row["robot_errors"].append(ev)
                _log("[故障] 设备事件: %s" % (event_name(ev) or ev))
        except Exception:
            pass

    def _pose_now():
        """读位姿; 连续失败(推送会话死)时重建 APOS 流再读, 避免干等到超时。"""
        p = _pose(st)
        if not p or not p.get("Result"):
            _pose_fail_count[0] += 1
            if _pose_fail_count[0] >= 3 and own_stream:
                _log("[上传流] 位姿连续读取失败, 重连 APOS 流…")
                _restart_stream()
                _pose_fail_count[0] = 0
                p = _pose(st)
        else:
            _pose_fail_count[0] = 0
        return p

    def _pose_valid_for(p, target_mm):
        """有效且不是"原点附近复位值"的位姿."""
        return _pose_usable(p) and not _pose_reset_like(p, target_mm)

    try:
        # 休眠态下发清扫任务会被忽略(实测 start_area_clean 返回 False),
        # 先唤醒再开始。
        if _status(st) == "work_status_dormant":
            st.post_event("/event/task_manager", "exit_dormant_order", {})
            _log("[准备] 机器人处于休眠, 已发送唤醒")
            time.sleep(2)
        _log("[准备] 读取机器人地图…")
        # ★ 用**同一个** APOS 句柄读地图包: 同一进程里再起一个临时 UploadStream
        #   会和长期句柄抢 SDK 全局锁 —— 实测起图后第一次发事件就卡死在 SDK 日志
        #   (2026-11-30)。fetch_map() 会新开句柄，这里不能直接调。
        map_data, mapid, bkmap, can_pack = read_active_map(st, log=_log)
        # 充电桩禁区已由 read_active_map 统一附加(页面/报告共用)
        if map_data.get("charger_zone"):
            _log("[准备] 充电桩禁区: %d 个顶点(配置)"
                 % len(map_data["charger_zone"]))
        orig_fp = _map_fingerprint(map_data)
        #: 开跑时已注册的地图 ID 集合; 之后 maps_info 里出现新 ID = 真正换图/重建
        base_map_ids = {str(it.get("mapId"))
                        for it in (_maps_info(st).get("maps") or [])}
        _log("[准备] 地图 %sx%s, mapID=%s, 保存 bkmap=%s"
             % (map_data.get("width"), map_data.get("height"), mapid, bkmap))
        # ★ 测试前备份原图: store 里的图中途被删/损坏时收尾/每点开始能恢复
        original_bkmap = _backup_original_map(ip, mapid, bkmap, _log)
        if original_bkmap:
            result["original_bkmap"] = original_bkmap
        # 报告要用地图画点位图: 开测时就把地图快照存进报告目录
        if _save_map_snapshot(base, map_data, mapid):
            _log("[准备] 地图快照已保存(报告点位图用)")
        points = ([(int(x), int(y)) for x, y in targets]
                  if targets else plan_points(map_data, count))
        if not points:
            raise RuntimeError("地图里没有可用的房间自由点(请确认已建图/分区)")
        if len(points) < int(count):
            _log("[准备] 只采样到 %d 个点(要求 %d): 地图可用区域不足"
                 % (len(points), int(count)))
        result["points_total"] = len(points)
        result["mapid"] = mapid
        _emit({"kind": "map", "map": map_data, "points": points})

        #: 区域不可达时自动换点: 换过/测过的坐标不再选
        used_xy = {(int(x), int(y)) for x, y in points}
        #: 无法到达的坐标: 之后选点排除其周围 1m 范围
        blocked_xy = []
        #: 同房间连续 3 个点位不可达 -> 排除该房间(用户 2026-12-04)
        room_fail_streak = {}
        excluded_rooms = set()

        def _sample_more():
            """换一个未用过的点位(优先离已有点最远的候选)。"""
            try:
                cand = sample_points(
                    map_data.get("segment"), map_data.get("segment_meta"),
                    max(8, int(count)), grid=map_data.get("grid"),
                    grid_meta=map_data,
                    forbid_areas=_forbid_areas(map_data),
                    forbid_margin_mm=300,
                    charger_pose=map_data.get("charger_pose"),
                    charger_clear_mm=300,
                    exclude=used_xy, blocked=blocked_xy,
                    block_radius_mm=1000,
                    exclude_rooms=excluded_rooms)
            except Exception:
                return None
            cand = [(int(x), int(y)) for x, y in cand
                    if (int(x), int(y)) not in used_xy]
            if not cand:
                return None

            def _spread(p):
                return min((p[0] - ux) ** 2 + (p[1] - uy) ** 2
                           for ux, uy in used_xy)

            return max(cand, key=_spread)

        def _swap_point(idx, row, need_cleanup=False):
            """区域不可达: 该点不记入报告, 自动换新点位按同一序号重测。"""
            if row.get("x") is not None and row.get("y") is not None:
                blocked_xy.append((int(row["x"]), int(row["y"])))
            if need_cleanup:
                _stop_clean_idle(st, svc, 20.0, _stopped)
            if result.get("points") and result["points"][-1] is row:
                result["points"].pop()
            new_pt = _sample_more()
            if new_pt is None:
                _log("[点 %d] 没有可用的替换点位, 跳过该点" % (idx + 1))
                points.pop(idx)
                return False
            points[idx] = new_pt
            used_xy.add(new_pt)
            _log("[点 %d] 已自动换点位: (%d, %d)mm"
                 % (idx + 1, new_pt[0], new_pt[1]))
            # 地图标记同步换到新坐标(用户 2026-12-02)
            _emit({"kind": "point", "index": idx,
                   "row": {"index": idx + 1, "x": new_pt[0],
                           "y": new_pt[1], "result": "", "method": "",
                           "start_time": "", "elapsed": None,
                           "match_pct": None, "deviation": None,
                           "reason": ""}})
            time.sleep(float(GAP_S))
            return True

        def _note_unreachable(tx, ty):
            """同房间连续 3 个点位不可达 -> 排除该房间后续选点."""
            rid = room_id_at(map_data, tx, ty)
            if not rid:
                return
            room_fail_streak[rid] = room_fail_streak.get(rid, 0) + 1
            if room_fail_streak[rid] >= 3 and rid not in excluded_rooms:
                excluded_rooms.add(rid)
                _log("[房间] 房间 %d 连续 3 个点位不可达, 已排除该房间"
                     % rid)

        last_log_ts = time.time()
        idx = 0
        while idx < len(points):
            tx, ty = points[idx]
            if _stopped():
                result["end_reason"] = "用户停止"
                break
            row = {"index": idx + 1, "x": tx, "y": ty, "result": "",
                   "method": "", "match_pct": None, "deviation": None,
                   "deviation_kind": "",
                   "start_time": time.strftime("%H:%M:%S"),
                   "end_time": "", "elapsed": None, "total_elapsed": None,
                   "_begin_ts": time.time(), "reason": "", "attempts": 0,
                   "arrive_dev": None, "pose_after": None,
                   "robot_errors": [], "map_after_id": None, "map_same": None,
                   "resume_path": None, "resume_dev": None}
            result["points"].append(row)
            _emit({"kind": "point", "index": idx, "row": dict(row)})
            _emit({"kind": "status",
                   "text": "第 %d/%d 点: 导航到 (%d, %d)mm"
                           % (idx + 1, len(points), tx, ty)})
            _log("[点 %d/%d] 目标 (%d, %d)mm"
                 % (idx + 1, len(points), tx, ty))
            # 上一点定位失败可能让机器人切到建图临时地图; 开始前确保还是原图
            if _restore_original_map(st, svc, mapid, bkmap, _stopped, _log):
                time.sleep(float(GAP_S))

            # 暂停态下 set_area_info/start_area_clean 会直接返回 False,
            # 机器人原地不动: 每点开始前先确认并结束暂停任务
            try:
                _s_now = nav_read_status(st)
            except Exception:
                _s_now = ""
            if "pause" in _s_now:
                _log("[准备] 检测到暂停态(%s), 先结束当前任务"
                     % (_status_label(_s_now) or _s_now))
                if not _stop_clean_idle(st, svc, 20.0, _stopped):
                    # 长跑后 APOS 会话可能失效: 事件发不到机器人,
                    # 暂停态清不掉(实测 2026-12-04 点 18)
                    if _restart_stream():
                        _log("[准备] 暂停态未清除, 已重连 APOS 流, 重试")
                        _stop_clean_idle(st, svc, 20.0, _stopped)

            # 该房间连续 3 点不可达已被排除: 换到其他房间的点
            _room = room_id_at(map_data, tx, ty)
            if _room and _room in excluded_rooms:
                _log("[点 %d] 房间 %d 已排除(连续不可达), 自动换点"
                     % (idx + 1, _room))
                _swap_point(idx, row, need_cleanup=False)
                continue
            # 已排队点位若距不可达坐标 1m 内, 也提前换掉(用户 2026-12-04)
            if blocked_xy and any(
                    (tx - bx) ** 2 + (ty - by) ** 2 <= 1000 ** 2
                    for bx, by in blocked_xy):
                _log("[点 %d] 距不可达坐标 1m 内, 自动换点" % (idx + 1))
                _swap_point(idx, row, need_cleanup=False)
                continue

            # ── 1) 导航(划区清扫), 连续 nav_retries 次失败 -> 跳过 ──
            arrived = False
            failed_nav = ""
            unreachable = False
            back_charge = False
            back_charge_locfail = False
            map_rebuilt = False
            fatal_fault = ""
            loc_failed = False
            fault_streak = 0
            fault_abort = False
            # 首点与其余点走完全相同的重定位流程(用户 2026-12-02)
            # max(1, ...): nav_retries=0 时循环体不执行, 后面的 `attempt`
            # 会因未赋值而 NameError; 至少跑一次尝试也更符合语义。
            for attempt in range(1, max(1, int(nav_retries)) + 1):
                attempt_faults = []
                fatal_fault = ""
                if _stopped():
                    break
                row["attempts"] = attempt
                back_charge = False
                # 不再单独下发下桩/转空闲: 直接下发划区清扫, 机器人会自动
                # 下桩并导航到目标点(与回充测试一致, 用户 2026-12-04)
                # 导航方式: 划区清扫(小区域 area clean), 不用 move_target
                failed_nav = ""
                loc_fail_event = False
                last_log_ts = time.time()
                # 故障后先发"继续清扫"尝试恢复, 观察一段时间再判失败
                error_first_ts = None
                error_resume_ts = 0.0
                error_resume_sent = False

                def _nav_monitor(status, pose, batch, elapsed):
                    """重定位专有检查: 故障/建图/回充/定位失败/倾斜/不可达."""
                    nonlocal loc_fail_event, failed_nav
                    nonlocal unreachable, map_rebuilt, back_charge
                    nonlocal back_charge_locfail, fatal_fault, loc_failed
                    nonlocal error_first_ts, error_resume_ts
                    nonlocal error_resume_sent
                    _check_remote_faults(row, status)
                    for line in batch:
                        low = line.lower()
                        if ("error_tilt_do_task" in low
                                or "请勿倾斜面上启动事件" in line):
                            if "error_tilt_do_task" not in attempt_faults:
                                attempt_faults.append("error_tilt_do_task")
                        if any(k in low for k in _FAIL_MARKERS):
                            loc_fail_event = True
                        if "clean_cannot_arrive" in low:
                            # 固件已明确报"区域不可达" -> 按固件判定,
                            # 不再用位姿/距离去覆盖(用户 2026-12-04)
                            failed_nav = "区域不可达(clean_cannot_arrive)"
                            unreachable = True
                            return failed_nav
                    for ev in _fault_events_in(batch):
                        if ev in _FAULT_EVENTS_IGNORE:
                            # 测试自身暂停任务产生的状态事件, 不记录也不计数
                            continue
                        if ev not in row["robot_errors"]:
                            row["robot_errors"].append(ev)
                        details = row.setdefault("fault_details", [])
                        if not any(d.get("event") == ev for d in details):
                            details.append({"event": ev,
                                            "name": event_name(ev) or ev})
                            _log("[故障] 记录: %s(%s)"
                                 % (event_name(ev) or ev, ev))
                        if ev not in attempt_faults:
                            attempt_faults.append(ev)
                        if ev in _FATAL_FAULTS:
                            fatal_fault = ev
                        if "location" in ev and ("fail" in ev or "error" in ev):
                            loc_fail_event = True
                    if loc_fail_event:
                        # 已收到定位失败事件: 后续不管进入建图/回充/清扫都判失败
                        loc_failed = True
                        failed_nav = "定位失败(收到定位失败事件)"
                    if status == "work_status_error":
                        # 报错后先发"继续清扫"尝试恢复: 瞬时故障(如滚筒
                        # 堵转保护)可能几秒内自行清除, 不必立刻重下发
                        # (用户 2026-12-04)
                        now = time.time()
                        if error_first_ts is None:
                            error_first_ts = now
                        if now - error_first_ts < 10.0:
                            if (not error_resume_sent
                                    or now - error_resume_ts > 4.0):
                                try:
                                    st.post_event(
                                        "/event/task_manager",
                                        "app_sweeper_resume_clean_task", {})
                                    error_resume_sent = True
                                    error_resume_ts = now
                                    _log("[故障] 已发继续清扫, 尝试恢复")
                                except Exception:
                                    pass
                            # 继续观察, 不结束本次导航
                        else:
                            # 故障持续 10s 未恢复: 带具体事件名结束本次导航,
                            # 并计入"连续3次故障"(用户 2026-12-08: 一直换点没用)
                            specific = [e for e in attempt_faults
                                        if e != "work_status_error"]
                            if not specific:
                                specific = [e for e in row.get("robot_errors")
                                            or [] if e != "work_status_error"]
                            names = []
                            for e in specific:
                                n = event_name(e) or e
                                if e and n not in names:
                                    names.append(n)
                            if names:
                                failed_nav = ("机器人故障(%s)"
                                              % "、".join(names))
                            else:
                                failed_nav = ("机器人故障(状态异常, "
                                              "未解析到具体事件)")
                            # 只有状态没解析到具名事件时也要留故障记录;
                            # attempt_faults 为空时补标记, 保证 3 次故障计数生效
                            if not attempt_faults:
                                attempt_faults.append("work_status_error")
                            if "work_status_error" not in row["robot_errors"]:
                                row["robot_errors"].append("work_status_error")
                                details = row.setdefault("fault_details", [])
                                if not any(d.get("event") == "work_status_error"
                                           for d in details):
                                    details.append({
                                        "event": "work_status_error",
                                        "name": "机器人故障(状态)"})
                                    _log("[故障] 记录: 机器人故障(状态)"
                                         "(work_status_error)")
                            return failed_nav
                    elif status in ("work_status_explore_map",
                                    "work_status_build_map"):
                        # 建图判定条件(用户 2026-11-30): 建图状态 + 地图ID已变
                        cur_map = _real_map_change(st, mapid, base_map_ids)
                        if cur_map and str(cur_map) != str(mapid):
                            map_rebuilt = True
                            failed_nav = ("定位失败(机器人重建地图, "
                                          "地图ID %s→%s)" % (mapid, cur_map))
                    elif elapsed > 20 and status in IDLE_STATUSES:
                        # 导航没真正跑起来(休眠/被忽略), 别干等 5 分钟
                        failed_nav = "导航未启动(%s)" % _status_label(status)
                    elif (elapsed > 20
                          and status in ("work_status_back_charge",
                                         "work_status_back_charge_pause")):
                        # 回充判定(用户 2026-11-30): 地图ID变化 + 回充状态。
                        # 刚下发清扫时机器人可能还在桩上/回充态, 先给 20s
                        # 下桩时间, 不能一看到 back_charge 就判失败
                        cur_map = _real_map_change(st, mapid, base_map_ids)
                        back_charge = True
                        if cur_map and str(cur_map) != str(mapid):
                            back_charge_locfail = True
                            failed_nav = ("定位失败(机器人回充, 地图ID %s→%s)"
                                          % (mapid, cur_map))
                        else:
                            failed_nav = "机器人回充"
                    return failed_nav

                _log("[点 %d] 导航第 %d 次: 划区清扫 → (%d, %d)mm"
                     % (idx + 1, attempt, tx, ty))
                # 公共小区域划区清扫导航: move_area 到达事件 + 位姿精度;
                # 重定位自己处理失败后的停机/回充, 这里不清空区域信息
                nav_res = navigate_area_clean(
                    st, svc, (tx / 1000.0, ty / 1000.0), _log, _stopped,
                    timeout=float(nav_timeout), mcu=mcu,
                    side_mm=NAV_SIDE_MM, step_gap_s=NAV_STEP_GAP_S,
                    start_retries=3, monitor=_nav_monitor,
                    clear_on_arrival=False, cleanup_on_failure=False)
                arrived = bool(nav_res.get("arrived"))
                last_log_ts = time.time()
                if arrived:
                    ndev = nav_res.get("deviation_m")
                    row["arrive_dev"] = (round(ndev, 3)
                                         if ndev is not None else None)
                    npose = nav_res.get("pose")
                    row["arrive_pose"] = (
                        {"Result": True, "X": npose[0], "Y": npose[1]}
                        if npose else dict(_pose_now()))
                elif nav_res.get("reason"):
                    failed_nav = nav_res["reason"]
                if not arrived and not failed_nav:
                    # 已取消导航超时; 无原因返回只可能是被外部中止
                    failed_nav = "导航未完成"
                if not arrived and failed_nav == "划区清扫任务下发失败":
                    # 下发全失败一般是 APOS 会话失效(长跑后偶发),
                    # 重连后重试, 否则后面所有点都会失败
                    if _restart_stream():
                        _log("[点 %d] 清扫命令下发失败, 已重连 APOS 流"
                             % (idx + 1))
                        # 会话失效时暂停态也可能清不掉, 重连后再收一次
                        _stop_clean_idle(st, svc, 15.0, _stopped)
                if attempt_faults:
                    from core.apos import faults as _faults
                    names = "、".join(
                        "机器人故障(状态)" if e == "work_status_error"
                        else "%s(%s)" % (_faults.EVENT_NAMES.get(e, e), e)
                        for e in attempt_faults)
                    fault_streak += 1
                    _log("[故障] 连续第 %d 次触发: %s"
                         % (fault_streak, names))
                    if fault_streak >= 3:
                        row["result"] = "失败"
                        row["reason"] = ("连续3次故障(%s), 需人工检查"
                                         "扫地机状态" % names)
                        _log("[停止] %s" % row["reason"])
                        _emit({"kind": "point", "index": idx,
                               "row": dict(row)})
                        result["end_reason"] = row["reason"]
                        fault_abort = True
                        break
                    # 未满 3 次: 停掉当前任务后重试同一点
                    try:
                        svc.stop_clean()
                    except Exception:
                        pass
                    _wait_idle(st, 15.0, _stopped)
                    continue
                fault_streak = 0
                # 导航结束先停掉 move_target 节点, 再决定是否重试。
                try:
                    st.post_event("/event/move_manager", "navigator_stop",
                                  {"node_name": "move_target"})
                except Exception:
                    pass
                if arrived:
                    # 导航本身就是划区清扫, 到点后清扫已在进行, 直接进入
                    # “等 zigzag → 清扫 10 秒 → 保存/重载地图”的后续流程
                    break
                if _status(st) not in ("work_status_back_charge",
                                       "work_status_back_charge_pause"):
                    # 已经在低电回充时不要停它, 否则会把回充流程打断
                    _stop_clean_idle(st, svc, 15.0, _stopped)
                _log("[点 %d] 导航第 %d 次失败%s"
                     % (idx + 1, attempt,
                        ("：" + failed_nav) if failed_nav else ""))
                if unreachable:
                    # 区域不可达: 不重试同一点, 换其他点位继续, 报告记该点
                    break
                if map_rebuilt:
                    # 地图已经被切到建图临时图, 本点无效, 恢复原图后换点
                    break
                if loc_failed:
                    break
            if fault_abort:
                # 连续 3 次故障已写报告并结束整轮测试
                break
            if fatal_fault:
                from core.apos import faults as _faults
                row["result"] = "失败"
                row["reason"] = ("故障报错(%s), 需人工处理"
                                 % _faults.EVENT_NAMES.get(fatal_fault,
                                                           fatal_fault))
                _log("[停止] %s" % row["reason"])
                _emit({"kind": "point", "index": idx, "row": dict(row)})
                result["end_reason"] = row["reason"]
                break
            if loc_failed or map_rebuilt:
                row["result"] = "失败"
                row["reason"] = failed_nav or "定位失败"
                if row.get("robot_errors"):
                    from core.apos import faults
                    row["reason"] += "；机器人报错: " + "、".join(
                        faults.EVENT_NAMES.get(e, e) for e in row["robot_errors"])
                cur_map = _record_map_state(st, row, mapid)
                _log("[地图] 失败时活动地图=%s (原图 %s)%s"
                     % (cur_map or "?", mapid,
                        ", 已切换, 恢复原图" if cur_map
                        and str(cur_map) != str(mapid) else ""))
                _log("[点 %d] %s" % (idx + 1, row["reason"]))
                _emit({"kind": "point", "index": idx, "row": dict(row)})
                _stop_clean_idle(st, svc, 20.0, _stopped)
                _load_map(st, bkmap, mapid, _log)
                _wait_idle(st, 10.0, _stopped)
                time.sleep(float(GAP_S))
                idx += 1
                continue
            if unreachable:
                # 区域不可达: 自动换一个未用过的点位重测, 地图标记同步更新
                _note_unreachable(tx, ty)
                _log("[点 %d] 设备报区域不可达，自动换点位" % (idx + 1))
                _swap_point(idx, row, need_cleanup=True)
                continue
            if not arrived:
                if back_charge:
                    pct = _battery_pct(st)
                    low = (pct is not None and pct <= 20.0)
                    if low and not back_charge_locfail:
                        # 设备自动低电回充打断本点(用户 2026-12-04):
                        # 等充到 50% 后**重测当前点**, 不消耗点位配额。
                        _log("[电量] %.0f%% 低电回充, 等待充到 50%% 后重测本点"
                             % pct)
                        _emit({"kind": "status",
                               "text": "第 %d 点低电回充, 等充电后重测"
                                       % (idx + 1)})
                        _wait_charge(st, svc, 50.0, log=_log,
                                     stopped=_stopped, logged_pct=pct)
                        # 本行是"中断"不是结果, 从结果里移除, 同一序号重跑
                        if (result.get("points")
                                and result["points"][-1] is row):
                            result["points"].pop()
                        if _stopped():
                            result["end_reason"] = "用户停止"
                            break
                        time.sleep(float(GAP_S))
                        continue
                    # 三条件满足 -> 判定位失败; 否则只记录机器人回充并跳过该点
                    row["result"] = "失败" if back_charge_locfail else "跳过"
                    row["reason"] = failed_nav or "机器人回充"
                    if row.get("robot_errors"):
                        from core.apos import faults
                        row["reason"] += "；机器人报错: " + "、".join(
                            faults.EVENT_NAMES.get(e, e)
                            for e in row["robot_errors"])
                    _log("[点 %d] %s" % (idx + 1, row["reason"]))
                    _emit({"kind": "point", "index": idx, "row": dict(row)})
                    # 不是低电回充: 取消回充, 恢复原图后继续
                    _stop_clean_idle(st, svc, 20.0, _stopped)
                    _load_map(st, bkmap, mapid, _log)
                    _wait_idle(st, 10.0, _stopped)
                    time.sleep(float(GAP_S))
                    idx += 1
                    continue
                # 连续 nav_retries 次到点失败 = 区域不可达, 自动换点重测;
                # 房间不可达计数只算"区域不可达"和"机器人报错", 导航超时
                # 是我方等待上限, 不代表区域真不可达(用户 2026-12-04)
                if ("区域不可达" in failed_nav
                        or "机器人报错" in failed_nav):
                    _note_unreachable(tx, ty)
                _log("[点 %d] 导航失败 %d 次, 自动换点位重测(%s)"
                     % (idx + 1, row["attempts"],
                        failed_nav or "导航超时"))
                _swap_point(idx, row, need_cleanup=True)
                continue
            _log("[点 %d] 已到达(偏差 %.2fm)"
                 % (idx + 1, row.get("arrive_dev") or 0.0))
            # 该房间可达: 清零"连续不可达"计数
            _room_ok = room_id_at(map_data, tx, ty)
            if _room_ok:
                room_fail_streak.pop(_room_ok, None)

            # 到点判定已包含"进入清扫路径"兜底, 不再单独等清扫/清扫10秒;
            # 到点后直接暂停, 避免机器人在等待期间走远(用户 2026-12-04)
            _log("[点 %d] 已到达, 直接暂停并保存地图" % (idx + 1))
            if fatal_fault:
                from core.apos import faults as _faults
                row["result"] = "失败"
                row["reason"] = ("故障报错(%s), 需人工处理"
                                 % _faults.EVENT_NAMES.get(fatal_fault,
                                                           fatal_fault))
                _log("[停止] %s" % row["reason"])
                _emit({"kind": "point", "index": idx, "row": dict(row)})
                result["end_reason"] = row["reason"]
                try:
                    svc.stop_clean()
                except Exception:
                    pass
                break
            ref_pose = _pose_now()
            ref_ok = _pose_usable(ref_pose)
            # 暂停时的位姿可能是复位值(带微小噪声)或已经跑偏:
            # 与到点位姿差异超过 1.5m 就不可信, 退回用到点位姿作基准。
            if ref_ok:
                try:
                    if (abs(float(ref_pose.get("X") or 0)) < 0.05
                            and abs(float(ref_pose.get("Y") or 0)) < 0.05):
                        ref_ok = False
                except (TypeError, ValueError):
                    ref_ok = False
            arrive = row.get("arrive_pose") or {}
            if ref_ok and arrive:
                d = pose_distance_m(ref_pose, arrive)
                if d is None or d > 1.5:
                    ref_ok = False
            if not ref_ok:
                ref_pose = dict(arrive)
            row["ref_pose"] = dict(ref_pose)
            st.post_event("/event/task_manager", "pause_clean_task", {})
            time.sleep(2)
            stopped_ok = _stop_clean_idle(st, svc, 36.0, _stopped)
            if not stopped_ok:
                # 停机事件无效常见于 APOS 推送会话已失效(下发全 -1);
                # 重连一次再试, 仍不行才跳过保存。
                _log("[点 %d] 停机失败, 重连 APOS 流后重试…" % (idx + 1))
                if _restart_stream():
                    stopped_ok = _stop_clean_idle(st, svc, 30.0, _stopped)
            if not stopped_ok:
                # 用户实测: 切换/加载地图会让机器人自动变空闲。停机超时
                # 就不再死等, 跳过本次保存, 直接用已注册的 bkmap 加载复位。
                _log("[点 %d] 停止清扫超时, 跳过保存, 直接加载已有地图复位"
                     % (idx + 1))
            time.sleep(float(GAP_S))      # 地图操作间隔, 太快会出时序问题

            # ── 3) 原生保存当前地图 -> 重新加载刚保存的 bkmap ──
            if _stopped():
                break
            if stopped_ok:
                save_path, last_log_ts = _save_current_map(
                    st, mcu, mapid, last_log_ts, _log)
                if can_pack:
                    # 原生保存不含分区图; 补上 map.segmentmap 等再打包
                    if not _pack_full_bkmap(ip, save_path):
                        _log("[保存] 补充分区图失败, 加载后可能没有分区")
                else:
                    _log("[保存] record 包与当前地图不一致, 跳过 SSH 补充"
                         "(原生保存的包已带分区)")
            else:
                save_path = (_maps_info_path(st, mapid)
                             or "/userdata/store/maps/%s/map/%s.bkmap"
                             % (mapid, mapid))
            time.sleep(float(GAP_S))      # 保存 -> 加载间隔
            # ★ 不再 delete_map: 实测 delete 会在 maps_info 里新建一张空图
            #   (mapId=0), 占用地图名额(设备只允许 3~5 张); 而 upload_bkmap
            #   已保存地图本身就会 need_relocation=1 并触发重定位
            #   (2026-11-30 15:10:48 实测 relocation success)。
            if _status(st) == "work_status_back_charge":
                _stop_clean_idle(st, svc, 15.0, _stopped)
            if not _load_map(st, save_path, mapid, _log):
                _log("[地图] 加载未生效, 重连 APOS 流后重试…")
                _restart_stream()
                if not _load_map(st, save_path, mapid, _log):
                    row["result"] = "失败"
                    row["reason"] = "地图加载失败"
                    _log("[点 %d] %s" % (idx + 1, row["reason"]))
                    _emit({"kind": "point", "index": idx, "row": dict(row)})
                    idx += 1
                    continue
            # 切换地图后机器人应自动空闲; 等不到也继续(后面会重新下发清扫)
            _wait_idle(st, 15.0, _stopped)
            time.sleep(float(GAP_S))      # 加载 -> 重新清扫间隔

            # ── 4) 重新开始清扫, 机器人先重定位再清扫 ──
            t_start = time.time()
            last_log_ts = time.time()      # 只看重新清扫之后的日志
            task_ok = False
            for _try in range(3):
                _area_ok = svc.set_area_info([point_area_entry(
                    (tx, ty), side=RESUME_SIDE_MM, count=1)])
                time.sleep(0.8)
                _start_ok = svc.start_area_clean([9001])
                task_ok = bool(_area_ok and _start_ok)
                if task_ok:
                    break
                _log("[点 %d] 重定位任务下发失败(区域 %s/启动 %s), 重试 %d/3"
                     % (idx + 1, _area_ok, _start_ok, _try + 1))
                time.sleep(2)
            if not task_ok and _restart_stream():
                _log("[点 %d] 重定位任务下发失败, 已重连 APOS 流, 重试"
                     % (idx + 1))
                for _try in range(3):
                    _area_ok = svc.set_area_info([point_area_entry(
                        (tx, ty), side=RESUME_SIDE_MM, count=1)])
                    time.sleep(0.8)
                    _start_ok = svc.start_area_clean([9001])
                    task_ok = bool(_area_ok and _start_ok)
                    if task_ok:
                        break
                    time.sleep(2)
            if not task_ok:
                row["result"] = "跳过"
                row["reason"] = "重定位任务下发失败"
                _log("[点 %d] 跳过：%s" % (idx + 1, row["reason"]))
                _emit({"kind": "point", "index": idx, "row": dict(row)})
                idx += 1
                continue
            _log("[点 %d] 已重新开始清扫，等待重定位结果…" % (idx + 1))
            parsed = {"started": False, "method": "", "success": False,
                      "finished": False, "failed": False, "match_pct": None,
                      "reason": "", "evidence": []}
            pose_after = {}
            pose_at_reloc = {}
            return_pose = {}
            resume_pose = {}
            reloc_ts = None
            first_success_ts = None
            match_ts = None          # 匹配成功的时刻(截断定位移动距离)
            resume_start_ts = None
            started = False
            clean_path_seen = False
            area_node_done = False     # 重定位后 move_area 导航到点完成
            area_node_logged = False
            arrive_event_seen = False  # 重定位后收到"到达目标区域"事件
            arrive_event_logged = False
            clean_finish_seen = False  # 重定位后清扫完成事件(小区域可能很快)
            last_node_name = ""
            pending_node_done = False
            pending_node_ts = 0.0
            temp_map_logged = False
            temp_unreach_logged = False
            unreachable = False
            max_move = 0.0
            moved_samples = 0
            loc_fail_event = False
            fatal_fault = ""
            last_diag_ts = 0.0
            diag_abnormal = ""     # 上一次诊断是否异常(只在状态变化时打印)
            orig_back_logged = False
            while not _stopped():
                time.sleep(0.8)
                lines = []
                if mcu is not None:
                    lines = [ln for _ts, ln in mcu.log_since(last_log_ts)]
                last_log_ts = time.time()
                try:
                    cur_map = str(_active_map_id(st) or "")
                except Exception:
                    cur_map = ""
                on_orig = (not mapid) or (cur_map == str(mapid))
                if not on_orig and not temp_map_logged:
                    temp_map_logged = True
                    _log("[点 %d] 重定位中切到临时地图 %s, 等回到原图 %s 再判定"
                         % (idx + 1, cur_map or "?", mapid))
                # 诊断: 位姿/地图是否同步(排查"位姿跳到别的房间")
                if on_orig and temp_map_logged and not orig_back_logged:
                    orig_back_logged = True
                    _dp = _pose_now()
                    _dd = (pose_deviation_m(_dp, (tx, ty))
                           if _pose_valid_for(_dp, (tx, ty)) else None)
                    _log("[点 %d] 重定位诊断: 已回原图 %s, 当前位姿=%s, "
                         "偏差=%s" % (
                             idx + 1, cur_map or "?",
                             ("(%.2f, %.2f)" % (_dp["X"], _dp["Y"]))
                             if _dd is not None else "?",
                             ("%.2fm" % _dd) if _dd is not None else "?"))
                _diag_now = time.time()
                # 诊断只在位姿异常(读不到/复位/原图下跑偏)或状态变化时打印,
                # 不做固定周期刷屏(用户 2026-12-04); 每 5 秒检查一次即可。
                if _diag_now - last_diag_ts >= 5.0:
                    last_diag_ts = _diag_now
                    _dp = _pose_now()
                    _pose_ok = _pose_valid_for(_dp, (tx, ty))
                    _dd = (pose_deviation_m(_dp, (tx, ty))
                           if _pose_ok else None)
                    if on_orig:
                        _abn = ""
                        if not _pose_ok:
                            _abn = "位姿不可用/跳到原点"
                        elif _dd is not None and _dd > 3.0:
                            _abn = "原图位姿偏离目标 %.1fm" % _dd
                        if _abn != diag_abnormal:
                            _pos = (("(%.2f, %.2f)" % (_dp["X"], _dp["Y"]))
                                    if _pose_ok else "?")
                            _dev = (("%.2fm" % _dd) if _dd is not None
                                    else "?")
                            if _abn:
                                _log("[点 %d] 重定位异常: %s, 地图=%s(原图) "
                                     "位姿=%s 偏差=%s 匹配=%s task_done=%s "
                                     "清扫路径=%s"
                                     % (idx + 1, _abn, cur_map or "?", _pos,
                                        _dev, parsed.get("match_pct"),
                                        bool(parsed.get("task_done")),
                                        clean_path_seen))
                            else:
                                _log("[点 %d] 重定位诊断: 位姿恢复正常, "
                                     "地图=%s(原图) 位姿=%s 偏差=%s"
                                     % (idx + 1, cur_map or "?", _pos, _dev))
                            diag_abnormal = _abn
                    else:
                        # 临时图坐标系不同, 不判定位姿; 静默复位异常标记
                        diag_abnormal = ""
                if lines:
                    parse_relocation_logs(lines, parsed)
                    for ln in lines:
                        low = ln.lower()
                        if match_ts is None and any(
                                k in low for k in _MATCH_MARKERS):
                            match_ts = time.time()
                        if any(k in low for k in _FAIL_MARKERS):
                            loc_fail_event = True
                        if ("enter zigzag path type" in low
                                or "motion_path_follow_zigzag" in low):
                            clean_path_seen = True
                        if any(k in low for k in (
                                "clean_finish", "point_clean_finish",
                                "cur_point_clean_finish",
                                "area_clean_finish")):
                            clean_finish_seen = True
                        # 与导航到点阶段一致: navigator_arrive_target_area
                        # 是"回到目标区域"的主事件(2026-12-04)
                        if "navigator_arrive_target_area" in low and on_orig:
                            arrive_event_seen = True
                            if not arrive_event_logged:
                                arrive_event_logged = True
                                _log("[点 %d] 收到到达目标区域事件"
                                     "(重定位后回位)" % (idx + 1))
                        # navigator_node_done 本身不代表已回目标点: 重定位
                        # 节点(move_location)完成时机器可能还没回去清扫。
                        # 只有 move_area 导航到点完成才算"回目标点"。
                        m_node = re.search(
                            r'"node_name"\s*:\s*"([^"]+)"', ln)
                        if m_node:
                            last_node_name = m_node.group(1)
                            if pending_node_done:
                                if last_node_name == "move_area":
                                    area_node_done = True
                                pending_node_done = False
                        if "navigator_node_done" in low:
                            pending_node_done = True
                            pending_node_ts = time.time()
                            if "move_area" in low:
                                area_node_done = True
                                pending_node_done = False
                        if area_node_done and not area_node_logged:
                            area_node_logged = True
                            _log("[点 %d] 已回到目标划区清扫区域(move_area 完成)"
                                 % (idx + 1))
                        if "clean_cannot_arrive" in low:
                            # 临时地图阶段的不可达不采纳(它是在临时图里
                            # 规划原图坐标点); 回到原图后固件报不可达,
                            # 就按固件判定, 不再用位姿/距离覆盖.
                            if on_orig:
                                unreachable = True
                                parsed["reason"] = (
                                    "区域不可达(clean_cannot_arrive)")
                            elif not temp_unreach_logged:
                                temp_unreach_logged = True
                                _log("[点 %d] 临时地图阶段报区域不可达, "
                                     "忽略, 继续等回原图" % (idx + 1))
                    if (pending_node_done
                            and time.time() - pending_node_ts > 2.0):
                        pending_node_done = False
                    for ev in _fault_events_in(lines):
                        if ev in _FAULT_EVENTS_IGNORE:
                            continue
                        if ev not in row["robot_errors"]:
                            row["robot_errors"].append(ev)
                        if ev in _FATAL_FAULTS:
                            fatal_fault = ev
                        if "location" in ev and ("fail" in ev or "error" in ev):
                            loc_fail_event = True
                    if parsed.get("started"):
                        started = True
                if loc_fail_event:
                    # 已收到定位失败事件: 后续状态(建图/回充/清扫)都不影响判定
                    parsed["failed"] = True
                    parsed["reason"] = "定位失败(收到定位失败事件)"
                    break
                if started and _status(st) == "work_status_error":
                    _check_remote_faults(row, _status(st))
                    parsed["failed"] = True
                    parsed["reason"] = ("机器人报错(%s)"
                                        % _status_label(_status(st)))
                if _status(st) in ("work_status_explore_map",
                                   "work_status_build_map"):
                    # 建图判定条件(用户 2026-11-30): 建图状态 + 地图ID已变
                    cur_map = _real_map_change(st, mapid, base_map_ids)
                    if cur_map and str(cur_map) != str(mapid):
                        parsed["failed"] = True
                        parsed["reason"] = ("定位失败(机器人重建地图, "
                                            "地图ID %s→%s)"
                                            % (mapid, cur_map))
                if (started and not (parsed.get("success")
                                     or parsed.get("finished"))
                        and _status(st) in ("work_status_back_charge",
                                            "work_status_back_charge_pause")):
                    # 回充判定: 地图ID变化 + 回充状态
                    cur_map = _real_map_change(st, mapid, base_map_ids)
                    parsed["failed"] = True
                    if cur_map and str(cur_map) != str(mapid):
                        parsed["reason"] = ("定位失败(机器人回充, 地图ID %s→%s)"
                                            % (mapid, cur_map))
                    else:
                        parsed["reason"] = "机器人回充"
                if unreachable:
                    break
                if parsed.get("failed"):
                    break
                if ((parsed.get("success") or parsed.get("finished"))
                        and first_success_ts is None):
                    first_success_ts = time.time()
                if ((parsed.get("success") or parsed.get("finished"))
                        and reloc_ts is None and on_orig):
                    reloc_ts = time.time()
                    _sp = _pose_now()
                    _sd = (pose_deviation_m(_sp, (tx, ty))
                           if _pose_valid_for(_sp, (tx, ty)) else None)
                    _log("[点 %d] 重定位成功标记: 地图=%s 位姿=%s 偏差=%s"
                         % (idx + 1, cur_map or "?",
                            ("(%.2f, %.2f)" % (_sp["X"], _sp["Y"]))
                            if _sd is not None else "?",
                            ("%.2fm" % _sd) if _sd is not None else "?"))
                    pp = parsed.get("pose")
                    if not _pose_valid_for(pp, (tx, ty)):
                        pp = _pose_now()
                    # 重定位成功瞬间位姿可能还在跳变/复位, 连续两次有效
                    # 读数差 <5cm 才采纳(最多等 5s), 避免拿瞬时位姿判精度
                    last = pp if _pose_valid_for(pp, (tx, ty)) else None
                    stable = 0
                    end = time.time() + 5.0
                    while last is not None and time.time() < end \
                            and not _stopped():
                        p2 = _pose_now()
                        if _pose_valid_for(p2, (tx, ty)):
                            d = pose_distance_m(p2, last)
                            if d is not None and d < 0.05:
                                stable += 1
                                last = p2
                                if stable >= 1:
                                    break
                            else:
                                stable = 0
                                last = p2
                        time.sleep(0.5)
                    if last is not None and _pose_valid_for(last, (tx, ty)):
                        pose_after = dict(last)
                        pose_at_reloc = dict(last)
                    else:
                        # 没有有效位姿时保留到点/参考位姿, 避免按 (0,0) 误判
                        pose_at_reloc = dict(pose_after or {})
                    # 注意: SVM 匹配成功不等于重定位任务结束, 继续等
                    # task_done/恢复清扫, 避免机器还在重定位就被变空闲

                # 重定位成功后必须看到机器人真正回到目标区域( move_area
                # 导航到点完成 / 进入 zigzag 清扫 / 清扫完成 ), 并且位姿
                # 回到目标附近; navigator_node_done 里的重定位节点完成
                # 不算(那只是定位结束, 机器还没回目标点清扫)。
                # 临时地图的定位结果同样不参与判定(用户 2026-12-04)
                if reloc_ts is not None and on_orig and (
                        arrive_event_seen or area_node_done
                        or clean_path_seen or clean_finish_seen):
                    _pp = _pose_now()
                    _d = pose_deviation_m(_pp, (tx, ty)) \
                        if _pose_valid_for(_pp, (tx, ty)) else None
                    if _d is not None and _d <= 0.6:
                        # 最终位姿应取"回到目标区域之后"的实时位姿, 不能
                        # 用重定位成功那一刻的日志位姿(那还没走回目标点)
                        return_pose = dict(_pp)
                        _sig = ("move_area完成" if area_node_done else
                                "进入清扫路径" if clean_path_seen else
                                "清扫完成")
                        _log("[点 %d] 已回目标区域(%s), 实时位姿偏差 %.2fm"
                             % (idx + 1, _sig, _d))
                        break
                if RESUME_TIMEOUT_S > 0 and reloc_ts is not None \
                        and time.time() - reloc_ts > RESUME_TIMEOUT_S:
                    break
                if RESUME_TIMEOUT_S > 0 and first_success_ts is not None \
                        and time.time() - first_success_ts > RESUME_TIMEOUT_S:
                    break
                p = _pose_now()
                if on_orig and _pose_valid_for(p, (tx, ty)):
                    pose_after = p
                    # 只统计重定位阶段的位移; 匹配成功后的回位/去目标点转场
                    # 以及之后 10 秒清扫的 zigzag 移动都不能算进来。
                    if match_ts is None and reloc_ts is None:
                        moved_samples += 1
                        d = pose_distance_m(p, ref_pose)
                        if d is not None and d > max_move:
                            max_move = d
                # 日志流偶发丢行时: 已进入正常清扫路径(zigzag)且位姿有效,
                # 说明已经重定位完成、开始清扫 —— 用位姿判定成功。
                if clean_path_seen and not (parsed.get("success")
                                            or parsed.get("finished")):
                    # 清扫判定(用户 2026-11-30): 地图ID变化 + 清扫状态
                    cur_map = _real_map_change(st, mapid, base_map_ids)
                    if cur_map and str(cur_map) != str(mapid):
                        row["map_after_id"] = cur_map
                        row["map_same"] = False
                        parsed["failed"] = True
                        parsed["reason"] = ("定位失败(失败后仍开始清扫, "
                                            "地图ID %s→%s)" % (mapid, cur_map))
                        break
                    d = pose_distance_m(pose_after, ref_pose)
                    if _pose_usable(pose_after) and d is not None:
                        parsed["success"] = True
                        parsed["finished"] = True
                        parsed["reason"] = ""
                        parsed.setdefault("evidence", []).append(
                            "路径判定: 已进入 zigzag 清扫路径")
                        parsed["pose"] = dict(pose_after)
                        reloc_ts = reloc_ts or time.time()
                        pose_at_reloc = pose_at_reloc or dict(pose_after)
                        if resume_start_ts is None:
                            resume_start_ts = time.time()
                            resume_pose = dict(pose_after)
                if not started and time.time() - t_start > 30:
                    if _status(st) in IDLE_STATUSES:
                        parsed["reason"] = "重定位未启动"
                        break
            # 重定位任务结束后选位姿:
            # - 已等到机器回目标区域(return_pose): 用回来后的实时位姿,
            #   这才是"重定位后回到目标点清扫"的真实位置;
            # - 未回位: 原地定位用日志 global_pose, 探索定位用成功瞬间
            #   位姿(探索过程会主动走远)。
            cur = _pose_now()
            log_pose = parsed.get("pose")
            arrive = row.get("arrive_pose") or ref_pose

            def _near_arrive(p):
                if not _pose_valid_for(p, (tx, ty)) or not arrive:
                    return False
                d = pose_distance_m(p, arrive)
                return d is not None and d <= 2.0

            if _pose_valid_for(return_pose, (tx, ty)):
                # 已经等到机器回到目标区域: 用回来后的实时位姿判精度。
                # 重定位成功瞬间的 global_pose 是"回目标点之前"的位姿,
                # 会多算上回位距离(实测多 0.2m, 2026-12-04)。
                pose_after = dict(return_pose)
            elif parsed.get("method") == "探索定位" \
                    and _pose_valid_for(pose_at_reloc, (tx, ty)):
                pose_after = dict(pose_at_reloc)
            elif _near_arrive(log_pose):
                pose_after = dict(log_pose)
            elif _near_arrive(cur):
                pose_after = cur
            elif _near_arrive(pose_at_reloc):
                pose_after = dict(pose_at_reloc)
            else:
                log_pose2 = parsed.get("pose")
                if _pose_valid_for(log_pose2, (tx, ty)):
                    pose_after = dict(log_pose2)
                elif _pose_valid_for(cur, (tx, ty)):
                    pose_after = cur
                else:
                    if not _stopped():
                        time.sleep(1.5)
                    current = _pose_now()
                    if _pose_valid_for(current, (tx, ty)):
                        pose_after = current
            if not _pose_valid_for(pose_after, (tx, ty)):
                # 全程只读到复位位姿时, 用到点/参考位姿兜底, 避免 (0,0)
                # 被算成 10m+ 偏差误判
                pose_after = dict(ref_pose or row.get("arrive_pose") or {})
                pose_after.setdefault("Result", True)
            # 重新进入清扫路径时的位姿: 校验是否回到目标区域清扫
            if clean_path_seen and not _stopped():
                _rp = _pose_now()
                resume_pose = (_rp if _pose_valid_for(_rp, (tx, ty))
                               else pose_after)
            resume_dev = (pose_deviation_m(resume_pose, (tx, ty))
                          if resume_pose else None)
            row["resume_path"] = bool(clean_path_seen)
            row["resume_dev"] = (round(resume_dev, 3)
                                 if resume_dev is not None else None)
            row["elapsed"] = (round(reloc_ts - t_start, 1)
                              if reloc_ts else round(time.time() - t_start, 1))
            if fatal_fault:
                from core.apos import faults as _faults
                row["result"] = "失败"
                row["reason"] = ("故障报错(%s), 需人工处理"
                                 % _faults.EVENT_NAMES.get(fatal_fault,
                                                           fatal_fault))
                _log("[停止] %s" % row["reason"])
                _emit({"kind": "point", "index": idx, "row": dict(row)})
                result["end_reason"] = row["reason"]
                try:
                    svc.stop_clean()
                except Exception:
                    pass
                break
            if unreachable:
                # 区域不可达: 自动换点位重测(停任务后重新走一遍)
                _log("[点 %d] 设备报区域不可达，自动换点位" % (idx + 1))
                _swap_point(idx, row, need_cleanup=True)
                continue
            row["move_m"] = round(max_move, 2) if moved_samples else None
            row["method"] = relocation_method(
                parsed.get("method"),
                max_move if moved_samples else None)
            row["match_pct"] = parsed.get("match_pct")
            row["pose_after"] = pose_after or None
            # 重定位后校验地图是否还是原图: 有的机器人定位失败会重建地图再清扫
            try:
                cur_id = _active_map_id(st)
                row["map_after_id"] = cur_id or None
                row["map_same"] = ((str(cur_id) == str(mapid))
                                   if cur_id else None)
                if row["map_same"] and can_pack:
                    # record 包与当前地图一致时才用指纹进一步校验
                    raw_after = st.read_file_bytes(MAP_TAR_PATH,
                                                   timeout_ms=8000)
                    md_after = parse_map_tar(raw_after or b"")
                    if str(_get_map_id(st, md_after)) == str(mapid):
                        row["map_same"] = (_map_fingerprint(md_after)
                                           == orig_fp)
            except Exception:
                row["map_same"] = None
            # 诊断: 把参与判定的各方位姿打出来, 便于区分"复位值/错误房间/
            # 单位换算"导致的偏差
            try:
                _log("[重定位] 位姿明细: parsed=%s at_reloc=%s final=(%.2f, %.2f) "
                     "target=(%.2f, %.2f) arrive=%s"
                     % (parsed.get("pose"), pose_at_reloc,
                        float(pose_after.get("X") or 0),
                        float(pose_after.get("Y") or 0),
                        tx / 1000.0, ty / 1000.0,
                        row.get("arrive_pose")))
            except Exception:
                pass
            # 最终判定: 回到清扫区域后的位姿 vs 重定位前暂停点位姿的距离
            # ≤0.3m(用户 2026-12-04)。暂停点才是机器人真实到达的位置,
            # 这样衡量的是重定位本身的准确度, 不掺杂导航到点误差。
            # 暂停点位姿读不到时, 退回目标点距离判定。
            pause_pose = row.get("arrive_pose")
            if _pose_usable(pause_pose):
                judge_ref = {"Result": True,
                             "X": float(pause_pose["X"]),
                             "Y": float(pause_pose["Y"])}
                judge_basis = "暂停点"
            else:
                judge_ref = (tx, ty)
                judge_basis = "目标点"
                _log("[点 %d] 暂停点位姿缺失, 判定基准退回目标点"
                     % (idx + 1))
            verdict = judge_relocation(
                parsed, pose_after, judge_ref, 0.3, explored_m=None)
            # 重定位成功即通过; 不再要求机器人续扫/进入 zigzag
            # (用户在成功后会立即结束当前清扫任务再走下一点)
            if verdict["success"] and row.get("map_same") is False:
                verdict["success"] = False
                verdict["reason"] = (
                    "重定位后地图与原地图不一致(可能已重建: %s→%s)"
                    % (mapid, row.get("map_after_id")))
            explored = bool(verdict.get("explored"))
            row["deviation_kind"] = "探索位移" if explored else "位姿偏差"
            row["result"] = "成功" if verdict["success"] else "失败"
            if explored and verdict["deviation"] is not None:
                # 终点净位移留档追溯; 表格里显示的是定位期间移动距离
                row["endpoint_dev"] = round(verdict["deviation"], 3)
            row["deviation"] = reported_deviation(
                explored, verdict["deviation"], max_move,
                moved=bool(moved_samples))
            row["reason"] = verdict["reason"]
            if row.get("robot_errors") and not verdict["success"]:
                from core.apos import faults
                row["reason"] = (row["reason"] or "定位失败") + \
                    "；机器人报错: " + "、".join(
                        faults.EVENT_NAMES.get(e, e) for e in row["robot_errors"])
            _log("[点 %d] %s：方式=%s 基准=%s 匹配率=%s 偏差=%s "
                 "定位用时=%s %s"
                 % (idx + 1, row["result"], row["method"], judge_basis,
                    row["match_pct"], row["deviation"],
                    ("%.1fs" % row["elapsed"])
                    if row.get("elapsed") is not None else "—",
                    row["reason"]))
            _emit({"kind": "point", "index": idx, "row": dict(row)})

            if verdict["success"]:
                # 立即结束当前清扫任务, 防止它清扫完自动回充。
                # 不能 pause 后立刻 svc.stop_clean: 推送状态可能还没更新成
                # pause, 会发成运行态事件(app_sweeper_stop_clean), 任务
                # 停在暂停态停不掉(2026-12-04 点 17→18 实测)。
                _log("[点 %d] 重定位成功, 结束当前清扫任务"
                     % (idx + 1))
                if not _stop_clean_idle(st, svc, 20.0, _stopped):
                    _log("[点 %d] 清扫任务未停下, 重连 APOS 后重试"
                         % (idx + 1))
                    if _restart_stream():
                        _stop_clean_idle(st, svc, 20.0, _stopped)

            # 定位失败也要立即停止当前清扫任务, 不能让它继续清扫后回充
            if not verdict["success"]:
                _log("[恢复] 本点定位失败, 停任务并重新加载旧地图…")
                if not _stop_clean_idle(st, svc, 20.0, _stopped):
                    _log("[点 %d] 清扫任务未停下, 重连 APOS 后重试"
                         % (idx + 1))
                    if _restart_stream():
                        _stop_clean_idle(st, svc, 20.0, _stopped)
                pct = _battery_pct(st)
                if pct is not None and pct <= 20.0:
                    _log("[电量] %.0f%% 低电, 等待充到 50%% 再继续" % pct)
                    _wait_charge(st, svc, 50.0, log=_log, stopped=_stopped,
                                 logged_pct=pct)
                if _stop_clean_idle(st, svc, 20.0, _stopped):
                    _load_map(st, save_path, mapid, _log)

            # 停掉导航节点(重定位任务), 再走下一点
            st.post_event("/event/move_manager", "navigator_stop",
                          {"node_name": "move_location"})
            _stop_clean_idle(st, svc, 20.0, _stopped)
            time.sleep(float(GAP_S))      # 点与点之间的间隔
            if stop_event is not None and stop_event.is_set():
                result["end_reason"] = "用户停止"
                break
            idx += 1

        if _stopped() and not result.get("end_reason"):
            result["end_reason"] = "用户停止"
        # ★ 只有跑完所有点位才算完成: 用户停止 / 致命故障 / 倾斜报错等提前
        #   退出时 completed 必须为 False, 否则会被当成"完成"上报(报告 PASS)。
        result["completed"] = not result.get("end_reason")
    finally:
        try:
            st.post_event("/event/move_manager", "navigator_stop",
                          {"node_name": "move_location"})
        except Exception:
            pass
        try:
            svc.stop_clean()
        except Exception:
            pass
        try:
            # 清掉导航用的临时定点区域
            svc.clear_area_info()
        except Exception:
            pass
        try:
            # 测试结束(完成/停止/异常)都让机器人回充, 不要停在原地空闲
            if svc.start_find_charger():
                _log("[收尾] 测试结束, 已发起回充")
        except Exception:
            pass
        try:
            if result.get("points"):
                pts = result["points"]
                result["passed"] = sum(1 for p in pts if p["result"] == "成功")
                result["failed"] = sum(1 for p in pts if p["result"] == "失败")
                result["skipped"] = sum(1 for p in pts if p["result"] == "跳过")
                # 区域不可达的点会被自动换点, 不留在结果里; 测试点数按实际记录
                result["unreachable"] = 0
                result["points_total"] = len(pts)
                done = result["passed"] + result["failed"]
                result["pass_rate"] = (result["passed"] / done) if done else 0.0
        except Exception:
            pass
        result["end_time"] = _now()
        result.setdefault("passed", 0)
        result.setdefault("failed", 0)
        result.setdefault("skipped", 0)
        result.setdefault("unreachable", 0)
        result.setdefault("pass_rate", 0.0)
        try:
            import json
            with open(os.path.join(base, "result.json"), "w",
                      encoding="utf-8") as f:
                json.dump(result, f, ensure_ascii=False, indent=1)
        except Exception:
            pass
        try:
            with open(os.path.join(base, "report.md"), "w",
                      encoding="utf-8") as f:
                f.write(render_report(result))
        except Exception:
            pass
        report_path = None
        try:
            from tools.relocation_report import build_report
            report_path = os.path.join(base, "重定位测试报告.xlsx")
            report_path = build_report(result, report_path)
        except Exception as e:
            _log("[报告] 生成异常: %s" % e)
        result["report_path"] = report_path or ""
        if result.get("completed"):
            _log("[完成] 通过 %d / 失败 %d / 跳过 %d，报告: %s"
                 % (result.get("passed", 0), result.get("failed", 0),
                    result.get("skipped", 0), report_path or "未生成"))
        if own_mcu and mcu is not None:
            try:
                mcu.stop()
            except Exception:
                pass
        if own_stream:
            try:
                st.stop()
            except Exception:
                pass
        _ssh_close()
    return result, base, result.get("report_path") or ""


def _cleanup_running_tasks(st, svc, log, stopped):
    """开测前清理残留任务: 清扫中先结束清扫, 回充中/对桩中先结束回充.

    充电/充满/烘干/集尘/洗拖布视为已上桩完成, 不动(用户 2026-12-04)。
    """
    try:
        s0 = nav_read_status(st)
    except Exception:
        s0 = ""
    if s0 in CLEAN_STATUSES:
        log("[准备] 检测到清扫任务(%s), 先结束清扫"
            % (_status_label(s0) or s0))
        _stop_clean_idle(st, svc, 20.0, stopped)
    elif s0 in ("work_status_back_charge",
                "work_status_back_charge_pause",
                "work_status_go_charge",
                "work_status_base_station"):
        log("[准备] 检测到回充进行中(%s), 先结束回充"
            % (_status_label(s0) or s0))
        try:
            st.post_event("/event/task_manager", "stop_find_charger", {})
        except Exception:
            pass
        try:
            svc.stop_clean()
        except Exception:
            pass
        _wait_idle(st, 20.0, stopped)


def _prepare_test_start(st, svc, log, stopped):
    """开测前准备: 先做电量守卫, 再清理残留任务.

    ★ 顺序不能反(2026-12-04 审查): 低电正在回充时若先 stop_find_charger,
      状态会变 idle, 守卫会按“不在充电/烘干就不看电量”直接放行, 机器人
      会带着低电量开测。
    """
    wait_ready_before_test(st, svc=svc, min_pct=50.0, log=log,
                           stopped=stopped)
    _cleanup_running_tasks(st, svc, log, stopped)


def _wait_idle(st, timeout, stopped=None, interval=1.0):
    end = time.time() + max(0.0, float(timeout))
    while time.time() < end:
        if stopped is not None and stopped():
            return False
        if _status(st) in IDLE_STATUSES:
            return True
        time.sleep(interval)
    return False


def _battery_pct(st):
    """电量百分比; 读不到返回 None(公共实现见 core.charge_guard)."""
    return _guard_battery_pct(st)


def _wait_charge(st, svc, min_pct=50.0, timeout=4 * 3600,
                 log=None, stopped=None, logged_pct=None):
    """设备自动低电回充时等电量到 min_pct(公共实现见 core.charge_guard)."""
    return wait_charge_to(st, svc=svc, min_pct=min_pct, timeout_s=timeout,
                          log=log, stopped=stopped, logged_pct=logged_pct)




def _stop_clean_idle(st, svc, timeout=30.0, stopped=None):
    """停止清扫/终止回充并等空闲。

    真机 2026-11-30 实测:
      - 暂停态(work_status_pause)/运行态认的事件不同, 紧挨着发会互相吞掉;
      - 正在回充(work_status_back_charge*)时必须先 `stop_find_charger`
        终止回充节点, 否则后续地图加载不生效(点 5 实测)。
    这里先按状态选事件, 等不到空闲再逐个换。
    """
    status = ""
    try:
        status = _status(st)
    except Exception:
        pass
    if "pause" in status and "back_charge" not in status:
        # 实测: pause_clean_task 后直接 stop_clean 不会退出暂停态,
        # 必须先恢复清扫任务再发停止事件(用户 2026-12-04)
        try:
            st.post_event("/event/task_manager",
                          "app_sweeper_resume_clean_task", {})
        except Exception:
            pass
        time.sleep(2)
        try:
            status = _status(st)
        except Exception:
            pass
    if "error" in status:
        # 故障态先发"继续清扫"尝试恢复, 再谈停止(用户 2026-12-04)
        try:
            st.post_event("/event/task_manager",
                          "app_sweeper_resume_clean_task", {})
        except Exception:
            pass
        time.sleep(2)
        try:
            status = _status(st)
        except Exception:
            pass
    if "back_charge" in status:
        # 先终止回充流程, 再谈清任务
        events = ("stop_find_charger", "stop_all_nodes", "stop_clean",
                  "app_sweeper_stop_clean", None)
    else:
        events = (None, "app_sweeper_stop_clean", "stop_clean",
                  "stop_find_charger", "stop_all_nodes")
    per = max(3.0, float(timeout) / len(events))
    for ev in events:
        if stopped is not None and stopped():
            return False
        try:
            if ev is None:
                svc.stop_clean()
            else:
                st.post_event("/event/task_manager", ev, {})
        except Exception:
            pass
        if _wait_idle(st, per, stopped):
            return True
        time.sleep(1.0)
    return False


# ── Markdown 报告(与工具现有报告版式一致) ────────────────────────

def reloc_stats(result):
    """报告用的定位统计: 成功率 / 最长 / 最短 / 平均定位用时。

    只统计成功的点位(失败点通常没有定位用时); 成功率 = 成功 /
    (成功 + 失败), 跳过/自动换掉的点不算。
    """
    pts = result.get("points") or []
    ok = sum(1 for p in pts if p.get("result") == "成功")
    done = sum(1 for p in pts if p.get("result") in ("成功", "失败"))
    times = [float(p["elapsed"]) for p in pts
             if p.get("result") == "成功" and p.get("elapsed") is not None]
    return {
        "success_rate": (ok / done) if done else 0.0,
        "max_s": max(times) if times else None,
        "min_s": min(times) if times else None,
        "avg_s": (sum(times) / len(times)) if times else None,
        "count": len(times),
    }


def render_report(result):
    lines = []
    lines.append("# 重定位测试报告")
    lines.append("")
    lines.append("## 测试条件")
    lines.append("")
    lines.append("| 项目 | 内容 |")
    lines.append("| --- | --- |")
    lines.append("| 测试项目 | %s |"
                 % (result.get("project") or "重定位测试"))
    lines.append("| 设备 SN | %s |" % (result.get("sn") or "—"))
    lines.append("| 固件版本 | %s |" % (result.get("firmware") or "—"))
    lines.append("| 测试点数 | %s |" % result.get("points_total", ""))
    _nt = result.get("nav_timeout")
    lines.append("| 导航超时 | %s |"
                 % ("不限(仅设备报不可达中止)" if not _nt
                    else "%s 秒" % _nt))
    lines.append("| 导航重试 | %s 次 |" % result.get("nav_retries", ""))
    lines.append("| 开始时间 | %s |" % result.get("start_time", ""))
    lines.append("| 结束时间 | %s |" % result.get("end_time", ""))
    lines.append("")
    lines.append("## 测试结果")
    lines.append("")
    lines.append("| 项目 | 数量 |")
    lines.append("| --- | --- |")
    lines.append("| 通过 | %s |" % result.get("passed", 0))
    lines.append("| 失败 | %s |" % result.get("failed", 0))
    lines.append("| 跳过 | %s |" % result.get("skipped", 0))
    lines.append("| 通过率 | %.1f%% |" % (float(result.get("pass_rate") or 0) * 100))
    st = reloc_stats(result)

    def _dur(v):
        return _fmt_duration(v) if v is not None else "—"

    lines.append("| 定位成功率 | %.1f%% |" % (st["success_rate"] * 100))
    lines.append("| 最长定位用时 | %s |" % _dur(st["max_s"]))
    lines.append("| 最短定位用时 | %s |" % _dur(st["min_s"]))
    lines.append("| 平均定位用时 | %s |" % _dur(st["avg_s"]))
    lines.append("")
    pts = result.get("points") or []
    if pts:
        lines.append("## 点位明细")
        lines.append("")
        lines.append("| 序号 | 目标坐标(mm) | 开始时间 | 结束时间 | "
                     "定位耗时 | 定位方式 | 定位结果 | 匹配率 | "
                     "目标点偏移量 | 失败原因 |")
        lines.append("| --- | --- | --- | --- | --- | --- | --- | --- | "
                     "--- | --- |")
        for p in pts:
            dev = ("%.2f m" % p["deviation"]
                   if p.get("deviation") is not None else "—")
            lines.append("| %s | (%s, %s) | %s | %s | %s | %s | %s | %s | "
                         "%s | %s |"
                         % (p.get("index"), p.get("x"), p.get("y"),
                            p.get("start_time", ""),
                            p.get("end_time", ""),
                            (_fmt_duration(p.get("elapsed"))
                             if p.get("elapsed") is not None else "—"),
                            p.get("method", ""), p.get("result", ""),
                            ("%.1f%%" % (p["match_pct"] * 100))
                            if p.get("match_pct") is not None else "—",
                            dev,
                            str(p.get("reason", "")).replace("|", "\\|")))
        lines.append("")
    return "\n".join(lines) + "\n"
