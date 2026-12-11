# -*- coding: utf-8 -*-
"""重定位测试纯函数/报告/页面装配（不连真机）。"""
import json

import pytest

from core.relocation import (judge_cleaning_resume,
                             judge_relocation, parse_relocation_logs,
                             relocation_method, render_report, room_id_at,
                             sample_points)
from core.apos.map_data import parse_map_files

META = {"width": 4, "height": 3, "resolution": 0.05,
        "x_min": 0.0, "y_min": 0.0}


@pytest.fixture(scope="module")
def qapp():
    from PySide6.QtWidgets import QApplication
    app = QApplication.instance() or QApplication([])
    yield app


def _segment_grid():
    """40x30: 中间一个大房间(id=3), 其余未分割。"""
    w, h = 40, 30
    seg = bytearray([255] * (w * h))
    for y in range(6, 24):
        for x in range(6, 34):
            seg[y * w + x] = 3
    return bytes(seg), {"width": w, "height": h, "resolution": 0.05,
                        "x_min": -1.0, "y_min": -0.5}


def test_sample_points_inside_room_and_spread():
    seg, meta = _segment_grid()
    pts = sample_points(seg, meta, count=5, min_dist_m=0.25)
    assert len(pts) == 5
    # 全部落在房间内(世界坐标: x -1.0..0.7, y -0.5..0.4)
    for x, y in pts:
        assert -1000 <= x <= 700
        assert -500 <= y <= 400
    # 任意两点间距不小于缩小后的下限(0.25m 以内不重复)
    for i in range(len(pts)):
        for j in range(i + 1, len(pts)):
            dx = pts[i][0] - pts[j][0]
            dy = pts[i][1] - pts[j][1]
            assert (dx * dx + dy * dy) ** 0.5 >= 200


def test_parse_relocation_logs_explore_success():
    lines = [
        "Recv event_id clean_relocation",
        "move_location_new.cpp:261 Start explore relocation",
        "relocation match percentage: 0.987500",
        "slam_location.cpp:1740 SLAM SVM MATCH SUCCESS",
        "move_location_new.cpp:126 slam_match_success_ = LIDAR_MATCH_RESULT_SUCCESS",
    ]
    info = parse_relocation_logs(lines)
    assert info["started"] is True
    assert info["method"] == "探索定位"
    assert info["success"] is True and info["failed"] is False
    assert abs(info["match_pct"] - 0.9875) < 1e-6


def test_parse_relocation_logs_failure():
    info = parse_relocation_logs(["Relocation time out ---------------!!!!"])
    assert info["failed"] is True and info["success"] is False
    assert "time out" in info["reason"]
    info = parse_relocation_logs([
        "OnRelocaWaitLocaRet --- Relocation Unsucess ---------------!!!!",
        "node OnNewEventHandler ... id:location_failed",
    ])
    assert info["failed"] is True and "Unsucess" in info["reason"]


def test_parse_move_location_explore_done():
    """真实日志: move_location 先 CHECK_MOVE, 定不上转探索, MLS_DONE 结束。"""
    info = parse_relocation_logs([
        "EventNavigatorStartNode - node_name:move_location",
        "move_location_new.cpp:70 init param start_type[0], is_car_move_[0],"
        " is_clean_resume[0]",
        "[MLS_INIT-> MLS_CHECK_MOVE], last[MLS_ME], line[176]",
        "move_location_new.cpp:261 Start explore relocation",
        "[MLS_EXPLORE_LOCATION_WAIT-> MLS_EXPLORE_GO_BACK2_START]",
        "[MLS_EXPLORE_GO_BACK2_START-> MLS_DONE], last[MLS_EXPLORE_LOCATION_WAIT]",
        "move_location_new.cpp:194 Done! location_type_[1],"
        " init_param_.start_type[0]",
    ])
    assert info["started"] is True
    assert info["method"] == "探索定位"
    assert info["success"] is True and info["finished"] is True


def test_parse_move_location_inplace_done():
    info = parse_relocation_logs([
        "EventNavigatorStartNode - node_name:move_location",
        "move_location_new.cpp:194 Done! location_type_[0],"
        " init_param_.start_type[0]",
    ])
    assert info["started"] is True
    assert info["method"] == "原地定位"
    assert info["success"] is True


def test_parse_navigator_node_done_is_finish():
    info = parse_relocation_logs([
        "id:navigator_node_done",
        '"node_name" : "move_location"',
    ])
    assert info["finished"] is True and not info["failed"]
    assert info["method"] == "原地定位"


def test_parse_relocation_pose_from_log():
    """重定位成功日志里的 global_pose 就是定位结果, 直接用来判准确度。"""
    info = parse_relocation_logs([
        "slam_location.cpp:359 global_pose:(-0.194302, -2.106231, 13.955470 )",
        "clean_node.cpp:719 relocation success",
    ])
    assert info["success"] is True
    assert info["pose"]["Result"] is True
    assert abs(info["pose"]["X"] + 0.194302) < 1e-6
    assert abs(info["pose"]["Y"] + 2.106231) < 1e-6


def test_relocation_method_by_physical_movement():
    # 固件对两种方式都会打 "Start explore relocation", 所以按实际位移判断
    assert relocation_method("探索定位", 0.05) == "原地定位"
    assert relocation_method("原地定位", 1.2) == "探索定位"
    assert relocation_method("探索定位", None) == "探索定位"
    assert relocation_method("", None) == "未知"


def test_sample_points_covers_every_room_and_skips_forbid():
    """按实际房间分区分配: 每个房间至少 1 点, 并排除禁区。"""
    w, h = 60, 40
    seg = bytearray([255] * (w * h))
    grid = bytearray([127] * (w * h))
    for y in range(5, 35):
        for x in range(5, 25):
            seg[y * w + x] = 1
            grid[y * w + x] = 1
        for x in range(30, 55):
            seg[y * w + x] = 2
            grid[y * w + x] = 2
    meta = {"width": w, "height": h, "resolution": 0.05,
            "x_min": 0.0, "y_min": 0.0}
    # 禁区缩小一些, 给房间1留出距边界 >30cm 的候选(新余量规则)
    forbid = [{"active": "forbid",
               "vertexs": [[500, 500], [700, 500],
                           [700, 900], [500, 900]]}]
    pts = sample_points(bytes(seg), meta, count=10, grid=bytes(grid),
                        grid_meta=meta, forbid_areas=forbid)
    assert len(pts) == 10

    def gval(x, y):
        return grid[int(y / 1000.0 / 0.05) * w + int(x / 1000.0 / 0.05)]

    vals = [gval(x, y) for x, y in pts]
    assert set(vals) == {1, 2}, vals  # 两个房间都覆盖到
    for x, y in pts:
        assert not (500 <= x <= 700 and 500 <= y <= 900), (x, y)


def test_forbid_margin_and_charger_clearance():
    """点位要离禁区边界、充电桩至少 30cm."""
    from core.relocation import _charger_mm, _near_forbid
    forbid = [{"active": "forbid",
               "vertexs": [[0, 0], [1000, 0], [1000, 1000], [0, 1000]]}]
    assert _near_forbid(500, 500, forbid, 300) is True     # 禁区内
    assert _near_forbid(1200, 500, forbid, 300) is True    # 距边 200mm
    assert _near_forbid(1400, 500, forbid, 300) is False   # 距边 400mm
    x, y = _charger_mm([-0.75, -0.06])
    assert abs(x + 750.0) < 1e-6 and abs(y + 60.0) < 1e-6


def test_sample_points_excludes_room_and_room_id_at():
    """同房间连续不可达被排除后, 选点不再落进该房间."""
    w, h = 60, 40
    seg = bytearray([255] * (w * h))
    grid = bytearray([127] * (w * h))
    for y in range(5, 35):
        for x in range(5, 25):
            seg[y * w + x] = 1
            grid[y * w + x] = 1
        for x in range(30, 55):
            seg[y * w + x] = 2
            grid[y * w + x] = 2
    meta = {"width": w, "height": h, "resolution": 0.05,
            "x_min": 0.0, "y_min": 0.0}
    map_data = dict(meta, grid=bytes(grid), segment=bytes(seg),
                    segment_meta=dict(meta))
    pts = sample_points(bytes(seg), meta, count=10, grid=bytes(grid),
                        grid_meta=meta, exclude_rooms={2})
    assert pts
    assert {room_id_at(map_data, x, y) for x, y in pts} == {1}
    assert room_id_at(map_data, 600, 1000) == 1
    assert room_id_at(map_data, 1700, 1000) == 2
    assert room_id_at(map_data, 0, 0) == 0


def test_allocate_rooms_min_one_each():
    from core.relocation import _allocate_rooms
    rooms = {1: [(0, 0)] * 100, 2: [(0, 0)] * 10}
    alloc = _allocate_rooms(rooms, 10)
    assert sum(alloc.values()) == 10
    assert alloc[1] >= alloc[2] >= 1


def test_attempt_failure_is_not_terminal():
    """单次 LIDAR 匹配失败不是最终失败: 固件会重试, 后面成功仍算成功。"""
    info = parse_relocation_logs([
        "slam_match_success_ = LIDAR_MATCH_RESULT_FAILED",
        "slam_location.cpp:1740 SLAM SVM MATCH SUCCESS",
        "clean_node.cpp:719 relocation success",
    ])
    assert info["success"] is True and info["failed"] is False
    assert info["attempt_failures"]
    # 只有单次失败、没有最终失败/成功 -> 既不算失败也要继续等
    info = parse_relocation_logs([
        "slam_match_success_ = LIDAR_MATCH_RESULT_FAILED",
    ])
    assert info["failed"] is False and info["success"] is False


def test_parse_mls_fail_marker():
    info = parse_relocation_logs([
        "[MLS_EXPLORE_GO_BACK2_START-> MLS_FAIL], "
        "last[MLS_EXPLORE_GO_BACK2_START]",
    ])
    assert info["failed"] is True and info["success"] is False
    assert "MLS_FAIL" in info["reason"]


def test_point_in_forbid_polygon():
    from core.relocation import _in_forbid
    forbid = [{"active": "forbid",
               "vertexs": [[0, 0], [1000, 0], [1000, 1000], [0, 1000]]}]
    assert _in_forbid(500, 500, forbid) is True
    assert _in_forbid(1500, 500, forbid) is False
    # active 不是 forbid 的忽略
    assert _in_forbid(500, 500, [{"active": "normal",
                                  "vertexs": forbid[0]["vertexs"]}]) is False


def test_relocation_event_uses_robot_keys():
    from core.relocation import RELOCATION_EVENT
    assert RELOCATION_EVENT["node_name"] == "move_location"
    assert RELOCATION_EVENT["need_explore"] is True
    assert RELOCATION_EVENT["cleanresume"] is False
    assert "start_type" not in RELOCATION_EVENT  # 是内部变量名, 不是 JSON 键


def test_parse_relocation_logs_ns_location_finish_counts_as_done():
    """原地/简单定位不一定会打 SVM 日志，定位阶段正常结束也算完成。"""
    info = parse_relocation_logs(
        ["COMP_CONTRL - CleanStateHandler - NS_LOCATION finish and not in rug"])
    assert info["finished"] is True and not info["failed"]
    assert info["method"] == "原地定位"
    v = judge_relocation(info, {"Result": True, "X": 0.05, "Y": 0.0},
                         (0, 0), 0.2)
    assert v["success"] is True


def test_judge_relocation_needs_both_criteria():
    ok = parse_relocation_logs(["SLAM SVM MATCH SUCCESS",
                                "relocation match percentage: 0.98"])
    target = (0, 0)
    # 日志成功 + 位姿偏差 0.1m -> 通过
    v = judge_relocation(ok, {"Result": True, "X": 0.1, "Y": 0.0}, target, 0.2)
    assert v["success"] is True and abs(v["deviation"] - 0.1) < 1e-6
    # 位姿偏差 0.5m -> 失败
    v = judge_relocation(ok, {"Result": True, "X": 0.5, "Y": 0.0}, target, 0.2)
    assert v["success"] is False and "偏差" in v["reason"]
    # 没有成功日志 -> 失败
    v = judge_relocation({}, {"Result": True, "X": 0.0, "Y": 0.0}, target, 0.2)
    assert v["success"] is False and "未捕获" in v["reason"]
    # 传参考位姿(到点时的位姿): 偏差衡量重定位本身的准确度
    ref = {"Result": True, "X": 1.0, "Y": 2.0}
    v = judge_relocation(ok, {"Result": True, "X": 1.05, "Y": 2.0}, ref, 0.2)
    assert v["success"] is True and abs(v["deviation"] - 0.05) < 1e-6


def test_judge_relocation_explored_movement_not_accuracy_failure():
    """探索定位会移动数米, 终点位姿与暂停点不同, 不能按偏差判失败。"""
    ok = parse_relocation_logs(["relocation success"])
    ref = {"Result": True, "X": -5.0, "Y": -4.0}
    after = {"Result": True, "X": 3.0, "Y": 0.7}
    # 原地定位: 5.6m 偏差 -> 失败
    v = judge_relocation(ok, after, ref, 0.2, explored_m=0.1)
    assert v["success"] is False and v["explored"] is False
    # 探索定位: 期间移动了 5m -> 成功, 偏差标记为探索位移
    v = judge_relocation(ok, after, ref, 0.2, explored_m=5.0)
    assert v["success"] is True and v["explored"] is True
    # 固件报失败时, 即使探索过也要失败
    bad = parse_relocation_logs(["Relocation Unsucess"])
    assert bad["failed"] is True
    v = judge_relocation(bad, after, ref, 0.2, explored_m=5.0)
    assert v["success"] is False


def test_judge_relocation_inplace_uses_target_area():
    """原地定位看是否落在目标 1.5×1.5m 区域内, 而不是离中心多远。"""
    from core.relocation import judge_relocation
    ok = parse_relocation_logs(["relocation success"])
    ref = {"Result": True, "X": 0.0, "Y": 0.0}
    # 距中心 0.5m, 仍在 1.5m 区域内 -> 通过(即使 0.2m 阈值)
    v = judge_relocation(ok, {"Result": True, "X": 0.5, "Y": 0.0}, ref, 0.2,
                         area_center=(0, 0), area_side_mm=1500)
    assert v["success"] is True
    # 距中心 1.0m, 超出 ±0.75m -> 失败
    v = judge_relocation(ok, {"Result": True, "X": 1.0, "Y": 0.0}, ref, 0.2,
                         area_center=(0, 0), area_side_mm=1500)
    assert v["success"] is False and "清扫区域" in v["reason"]
    # 探索定位仍不受区域限制
    v = judge_relocation(ok, {"Result": True, "X": 5.0, "Y": 0.0}, ref, 0.2,
                         explored_m=5.0, area_center=(0, 0),
                         area_side_mm=1500)
    assert v["success"] is True


def test_judge_relocation_uses_pause_pose_distance():
    """通过判据: 回位后位姿与暂停点位姿距离 <= 0.3m."""
    from core.relocation import judge_relocation
    ok = parse_relocation_logs(["relocation success"])
    pause = {"Result": True, "X": 1.0, "Y": 2.0}
    v = judge_relocation(ok, {"Result": True, "X": 1.2, "Y": 2.1},
                         pause, 0.3)
    assert v["success"] is True and abs(v["deviation"] - 0.2236) < 1e-3
    v = judge_relocation(ok, {"Result": True, "X": 1.4, "Y": 2.0},
                         pause, 0.3)
    assert v["success"] is False and "偏差" in v["reason"]


def test_judge_relocation_uses_300mm_square_area():
    """最终判定用目标点 300mm×300mm 方形范围, 不是 0.3m 半径。"""
    from core.relocation import judge_relocation
    ok = parse_relocation_logs(["relocation success"])
    ref = {"Result": True, "X": 0.0, "Y": 0.0}
    # 方形边界内(±0.15m) -> 通过
    v = judge_relocation(ok, {"Result": True, "X": 0.15, "Y": 0.15}, ref, 0.3,
                         area_center=(0, 0), area_side_mm=300)
    assert v["success"] is True
    # 距中心 0.2m(<0.3m), 但超出 ±0.15m -> 失败
    v = judge_relocation(ok, {"Result": True, "X": 0.2, "Y": 0.0}, ref, 0.3,
                         area_center=(0, 0), area_side_mm=300)
    assert v["success"] is False and "清扫区域" in v["reason"]


def test_judge_cleaning_resume_requires_zigzag_and_target_area():
    """重定位成功后必须重新进入清扫路径, 且在目标区域清扫。"""
    assert judge_cleaning_resume(False, None)[0] is False
    ok, reason = judge_cleaning_resume(False, None)
    assert "清扫路径" in reason
    ok, reason = judge_cleaning_resume(True, 5.2)
    assert ok is False and "偏离目标" in reason
    assert judge_cleaning_resume(True, 0.8)[0] is True
    assert judge_cleaning_resume(True, None)[0] is True


def test_get_map_id_retries_until_answered():
    from core.relocation import _get_map_id

    class St:
        def __init__(self):
            self.n = 0

        def call_service(self, *_a, **_k):
            self.n += 1
            if self.n == 1:
                return {"data": {}}
            return {"data": {"Mapinfo": {"mapID": 123}}}

    assert _get_map_id(St(), retries=2) == "123"
    # 地图包里已经有 mapId 时不再依赖服务
    assert _get_map_id(None, {"areas": {"mapId": 456}}) == "456"
    assert _get_map_id(None, {"meta": {"map_id": 789}}) == "789"


def test_render_report_has_detail_table():
    result = {
        "ip": "192.168.10.21", "points_total": 2, "pose_tol": 0.2,
        "nav_timeout": 180, "nav_retries": 3,
        "start_time": "2026-11-30 10:00:00", "end_time": "2026-11-30 10:30:00",
        "passed": 1, "failed": 1, "skipped": 0, "pass_rate": 0.5,
        "points": [
            {"index": 1, "x": 100, "y": 200, "start_time": "10:01:00",
             "elapsed": 12.0, "method": "探索定位", "result": "成功",
             "match_pct": 0.987, "deviation": 0.12, "reason": ""},
            {"index": 2, "x": 300, "y": 400, "start_time": "10:05:00",
             "elapsed": 30.0, "method": "探索定位", "result": "失败",
             "match_pct": None, "deviation": None,
             "reason": "机器人报告重定位失败"},
        ],
    }
    text = render_report(result)
    assert "# 重定位测试报告" in text
    assert "导航超时" in text
    assert "设备 IP" not in text            # 报告不写 IP(用户 2026-12-01)
    assert "固件版本" in text
    assert "| 通过 | 1 |" in text
    assert "点位明细" in text
    assert "探索定位" in text and "机器人报告重定位失败" in text


def test_excel_report_writes_detail(tmp_path):
    from tools.relocation_report import build_report
    result = {
        "ip": "1.2.3.4", "points_total": 1, "pose_tol": 0.2,
        "nav_timeout": 180, "nav_retries": 3,
        "start_time": "a", "end_time": "b", "passed": 1, "failed": 0,
        "skipped": 0, "pass_rate": 1.0,
        "points": [{"index": 1, "x": 0, "y": 0, "start_time": "10:00:00",
                    "elapsed": 5.0, "method": "原地定位", "result": "成功",
                    "match_pct": 0.99, "deviation": 0.05, "reason": ""}],
    }
    out = build_report(result, str(tmp_path / "r.xlsx"))
    from openpyxl import load_workbook
    wb = load_workbook(out)
    # 与自动化/续航报告一致: 汇总 + 点位明细 两页
    assert wb.sheetnames == ["汇总", "点位明细"]
    values = [c.value for row in wb["汇总"].iter_rows() for c in row
              if c.value]
    assert "重定位测试报告" in values
    detail = [c.value for row in wb["点位明细"].iter_rows() for c in row
              if c.value]
    assert "定位耗时" in detail and "目标坐标(mm)" in detail


def test_relocation_page_shows_map_and_markers(qapp):
    """页面只显示地图: 点位序号标记 + 结果用颜色表示(不再有明细表)。"""
    from gui.relocation_page import RelocationPage
    page = RelocationPage(device=None)
    assert page.count_spin.value() == 30          # 点位数可编辑, 默认 30
    assert page.count_spin.suffix() == ""         # 单位不再塞进输入框
    assert page.start_btn.text() == "开始测试"
    assert page.report_btn.text() == "打开测试报告目录"
    assert page._report_dir().endswith("重定位测试报告")
    data = parse_map_files(
        bytes([127] * 12), json.dumps(META).encode(), b"")
    page._on_state({"kind": "map", "map": data,
                    "points": [(100, 100), (200, 150)]})
    assert len(page.map_view._markers) == 2
    assert not hasattr(page, "table")             # 不再有点位明细表
    page._on_state({"kind": "point", "index": 0,
                    "row": {"result": "成功"}})
    marker = page.map_view._markers[0][0]
    assert marker.brush().color().name() == "#16a34a"


def test_relocation_page_refreshes_when_robot_map_changes(qapp):
    """机器人地图变化(mapID 变) -> 旧点位清空; 地图没变则保留拖动后的点位."""
    from gui.relocation_page import RelocationPage
    page = RelocationPage(device=None)
    data = parse_map_files(
        bytes([127] * 12), json.dumps(META).encode(), b"")
    page._loading_ip = "1.2.3.4"
    page._on_map_loaded({"map": data, "mapid": "1"})
    page._points = [(100, 100)]
    page._pending_points = False
    page._on_map_loaded({"map": data, "mapid": "2"})
    assert page._points == []          # 换图后旧点位作废
    page._points = [(100, 100)]
    page._on_map_loaded({"map": data, "mapid": "2"})
    assert page._points == [(100, 100)]   # 同一张图刷新时保留点位


def test_relocation_long_error_does_not_widen_page(qapp):
    """读图失败的长错误只换行, 不能把页面/窗口撑出屏幕(用户 2026-12-08)."""
    from PySide6.QtWidgets import QSizePolicy
    from gui.relocation_page import RelocationPage
    page = RelocationPage(device=None)
    assert page.status.sizePolicy().horizontalPolicy() == QSizePolicy.Ignored
    page.status.setText("读取地图失败：" + "很长的错误信息 " * 40)
    assert page.status.minimumSizeHint().width() < 100
    assert page.minimumSizeHint().width() < 900


def test_relocation_map_view_size_not_driven_by_scene(qapp):
    """读图失败清空场景后, 地图控件不能把页面撑大(用户 2026-12-08)."""
    from PySide6.QtWidgets import QSizePolicy
    from gui.relocation_page import RelocationPage
    page = RelocationPage(device=None)
    assert page.map_view.view.sizePolicy().horizontalPolicy() == \
        QSizePolicy.Ignored
    data = parse_map_files(
        bytes([127] * 12), json.dumps(META).encode(), b"")
    page.map_view.set_map(data, [(100, 100)])
    page.map_view.set_map(None, [])
    assert page.map_view.scene.sceneRect().isEmpty()
    assert page.map_view.view.sizeHint().width() < 100


def test_relocation_page_skips_reload_when_map_token_unchanged(
        qapp, monkeypatch):
    """地没变就不要反复下载整包地图, 直接用现有地图(用户 2026-12-08)."""
    import gui.relocation_page as rp
    from gui.relocation_page import RelocationPage

    class Dev:
        connected_ip = "1.2.3.4"

        def shared_stream(self):
            return object()

    page = RelocationPage(device=Dev())
    page._map_data = {"width": 1, "height": 1}
    page._map_token = ("same",)
    monkeypatch.setattr(rp, "map_token", lambda _st: ("same",))
    generated = []
    monkeypatch.setattr(page, "_generate_points",
                        lambda: generated.append(1))

    page.load_map(with_points=True)

    # token 比对移到工作线程后, 等它跑完再验结果
    if page.plan_worker is not None:
        page.plan_worker.wait(3000)
    qapp.processEvents()
    assert generated == [1]          # 复用现有地图重新生成点位(不再下载整包)


def test_relocation_page_skips_map_refresh_while_running(qapp, monkeypatch):
    """执行重定位测试期间不读图/不检测地图更新."""
    from PySide6.QtGui import QShowEvent
    from PySide6.QtTest import QTest

    from gui.relocation_page import RelocationPage
    page = RelocationPage(device=None)

    class Dev:
        connected_ip = "1.2.3.4"

    page.device = Dev()
    calls = []
    monkeypatch.setattr(page, "load_map", lambda *a, **k: calls.append(1))
    monkeypatch.setattr(page, "is_running", lambda: True)
    page.showEvent(QShowEvent())
    QTest.qWait(300)          # 等 singleShot(150ms) 触发窗口
    assert calls == []


def test_render_map_png_marks_points(tmp_path):
    from tools.relocation_report import render_map_png
    grid = bytes([127] * 20 + [255] * 20)      # 10x4: 上半未知/下半可走
    map_obj = {"width": 10, "height": 4, "resolution": 0.05,
               "x_min": 0.0, "y_min": 0.0, "grid_bytes": grid,
               "map_id": "1"}
    pts = [{"index": 1, "x": 0, "y": 0, "result": "成功"},
           {"index": 2, "x": 400, "y": 100, "result": "失败"}]
    out = tmp_path / "map.png"
    assert render_map_png(map_obj, pts, str(out)) == str(out)
    from PIL import Image
    img = Image.open(str(out))
    assert img.width == 10 * 8                 # 小图也按 8 倍高分辨率渲染
    assert img.height > 4 * 8                  # 额外留了标题/图例


def test_sample_points_exclude_skips_used():
    """自动换点: exclude 里的点位不应再被采样到。"""
    from core.relocation import sample_points as sp
    seg, meta = _segment_grid()
    first = sp(seg, meta, count=3, min_dist_m=0.25)
    more = sp(seg, meta, count=3, min_dist_m=0.25, exclude=first)
    assert len(first) == 3 and len(more) == 3
    assert not (set(first) & set(more))


def test_reloc_stats_max_min_avg_and_rate():
    from core.relocation import reloc_stats
    result = {"points": [
        {"result": "成功", "elapsed": 10.0},
        {"result": "成功", "elapsed": 20.0},
        {"result": "失败", "elapsed": None},
        {"result": "跳过", "elapsed": None},
    ]}
    st = reloc_stats(result)
    assert abs(st["success_rate"] - 2 / 3) < 1e-9
    assert st["max_s"] == 20.0 and st["min_s"] == 10.0
    assert st["avg_s"] == 15.0


def test_reported_deviation_explored_uses_move_distance():
    """探索定位在报告里显示定位期间实际移动距离, 不是终点净位移。"""
    from core.relocation import reported_deviation
    assert reported_deviation(True, 0.05, 10.8, moved=True) == 10.8
    assert reported_deviation(True, None, 10.8, moved=True) == 10.8
    assert reported_deviation(True, 0.05, None, moved=False) is None
    assert reported_deviation(False, 0.05, 10.8, moved=True) == 0.05


def test_plan_points_uses_map_data():
    from core.relocation import plan_points
    seg, meta = _segment_grid()
    pts = plan_points({"segment": seg, "segment_meta": meta}, 3)
    assert len(pts) == 3


def test_relocation_page_points_draggable_and_start_uses_them(qapp):
    """拖动点位后更新最终点位; 开始测试按最终点位执行(不重新采样)。"""
    from PySide6.QtCore import QPointF
    from gui.relocation_page import RelocationPage
    page = RelocationPage(device=None)
    data = parse_map_files(
        bytes([127] * 12), json.dumps(META).encode(), b"")
    page._on_state({"kind": "map", "map": data,
                    "points": [(100, 100), (200, 150)]})
    view = page.map_view
    scene_pt = view._mm_to_scene(300, 220)
    assert view._scene_to_mm(QPointF(scene_pt.x(), scene_pt.y())) == (300, 220)
    view._markers[0][0].setPos(scene_pt)        # 模拟拖动
    assert page._points[0] == (300, 220)
    assert not hasattr(page, "tilt_spin"), "倾斜阈值控件已移除"


def test_relocation_page_swap_moves_marker(qapp):
    """测试中换点(区域不可达/跳过): 地图标记同步移到新的可达点位。"""
    from gui.relocation_page import RelocationPage
    page = RelocationPage(device=None)
    data = parse_map_files(
        bytes([127] * 12), json.dumps(META).encode(), b"")
    page._on_state({"kind": "map", "map": data,
                    "points": [(100, 100), (200, 150)]})
    page._on_state({"kind": "point", "index": 0,
                    "row": {"x": 300, "y": 220, "result": ""}})
    assert page._points[0] == (300, 220)
    pos = page.map_view._markers[0][0].pos()
    exp = page.map_view._mm_to_scene(300, 220)
    assert abs(pos.x() - exp.x()) < 1e-6
    assert abs(pos.y() - exp.y()) < 1e-6


def test_sweeper_pid_prefers_pidof(monkeypatch):
    from core import relocation as reloc
    calls = []

    def fake_ssh(ip, cmd, timeout=20):
        calls.append(cmd)
        return "1314\n" if cmd == "pidof app_sweeper2" else ""

    monkeypatch.setattr(reloc, "_ssh_run", fake_ssh)
    assert reloc._sweeper_pid("1.2.3.4") == 1314
    assert calls == ["pidof app_sweeper2"]


def test_sweeper_pid_falls_back_to_pgrep(monkeypatch):
    from core import relocation as reloc

    def fake_ssh(ip, cmd, timeout=20):
        return "2048\n" if cmd.startswith("pgrep") else ""

    monkeypatch.setattr(reloc, "_ssh_run", fake_ssh)
    assert reloc._sweeper_pid("1.2.3.4") == 2048


def test_sweeper_pid_returns_none_when_missing(monkeypatch):
    from core import relocation as reloc
    monkeypatch.setattr(reloc, "_ssh_run", lambda *a, **k: "")
    assert reloc._sweeper_pid("1.2.3.4") is None


def test_backup_original_map_uses_independent_dir(monkeypatch):
    """测试前把原图备份到 /userdata/autotest/original_map(store 被删也能恢复)."""
    from core import relocation as reloc
    calls = []

    def fake_ssh(ip, cmd, timeout=20):
        calls.append(cmd)
        return ("OK" if ("/userdata/store/maps/5.bkmap" in cmd
                         and "echo OK" in cmd) else "")

    monkeypatch.setattr(reloc, "_ssh_run", fake_ssh)
    logs = []
    dst = reloc._backup_original_map("1.2.3.4", "5",
                                     "/missing/5.bkmap", logs.append)
    assert dst == "/userdata/autotest/original_map/5.bkmap"
    assert any("已备份测试前地图" in line for line in logs)
    assert calls


def test_restore_original_map_when_map_lost(monkeypatch):
    """活动地图为空(丢失)时也要重新加载原图, 而不是直接跳过."""
    from core import relocation as reloc
    logs = []
    loaded = []
    monkeypatch.setattr(reloc, "_active_map_id", lambda st: "")
    monkeypatch.setattr(reloc.time, "sleep", lambda *_: None)
    monkeypatch.setattr(reloc, "_stop_clean_idle", lambda *a, **k: None)
    monkeypatch.setattr(reloc, "_wait_idle", lambda *a, **k: None)
    monkeypatch.setattr(
        reloc, "_load_map",
        lambda st, path, mid, log: loaded.append((path, mid)) or True)
    assert reloc._restore_original_map(
        object(), object(), "5", "/bk/5.bkmap", None, logs.append)
    assert loaded == [("/bk/5.bkmap", "5")]
    assert any("丢失" in line for line in logs)


def test_restore_original_map_skips_same_map(monkeypatch):
    """活动地图就是原图时不做恢复(临时地图/正常状态不误触发)."""
    from core import relocation as reloc
    called = []
    monkeypatch.setattr(reloc, "_active_map_id", lambda st: "5")
    monkeypatch.setattr(reloc, "_load_map",
                        lambda *a, **k: called.append(1) or True)
    assert reloc._restore_original_map(
        object(), object(), "5", "/bk/5.bkmap", None, lambda _m: None) is False
    assert called == []


def test_prepare_waits_for_charge_before_stopping_back_charge(monkeypatch):
    """电量守卫必须先于“结束回充”清理。

    先停回充会把状态变成 idle, 守卫按“非充电不看电量”直接放行,
    低电机器人就会带着 15% 开测(2026-12-04 审查发现)。
    """
    import core.relocation as reloc
    calls = []
    monkeypatch.setattr(reloc, "wait_ready_before_test",
                        lambda *a, **k: calls.append("guard"))
    monkeypatch.setattr(reloc, "_cleanup_running_tasks",
                        lambda *a, **k: calls.append("cleanup"))
    reloc._prepare_test_start(object(), object(), lambda _m: None,
                              lambda: False)
    assert calls == ["guard", "cleanup"]


def test_relocation_page_shows_no_map_status(qapp):
    from gui.relocation_page import RelocationPage
    page = RelocationPage(device=None)
    page._plan_user = False
    page._on_plan_failed("当前设备无地图")
    assert page.status.text() == "当前设备无地图"
