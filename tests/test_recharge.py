# -*- coding: utf-8 -*-
"""回充测试地图生命周期(不连真机)。

用户 2026-12-01:
  · 建图完成后检查地图是否保存, 未保存则手动保存;
  · 回充成功后把活动地图恢复成测试开始时那张图。
"""
import json
import math

import core.recharge as recharge


class FakeStream:
    def __init__(self, mapid="100", saved=None):
        self.current = str(mapid)
        self.maps = list(saved or [])     # [{"mapId": ..., "bkmapPath": ...}]
        self.events = []
        self.status = "work_status_charging"

    def values(self):
        return {"/CleanTask/CleanAppStatus":
                {"CleanAppStatus": self.status}}

    def read_file_bytes(self, path, timeout_ms=5000, max_bytes=262144):
        return json.dumps({"maps": self.maps}).encode("utf-8")

    def call_service(self, path, payload=None, timeout_ms=8000):
        if path == "/MapData/GetMapInfo":
            return {"data": {"Mapinfo": {"mapID": self.current}}}
        return {}

    def send_binpack_event(self, event_id, params=None):
        self.events.append(("binpack", event_id, params or {}))
        if event_id == "/MapData/DeleteMap":
            self.current = ""
        return 0

    def post_event(self, topic, event, payload=None):
        self.events.append((topic, event, payload or {}))
        if event == "app_sweeper_multi_map_save_map":
            self.maps.append({
                "mapId": self.current,
                "bkmapPath": ("/userdata/store/maps/%s/map/%s.bkmap"
                              % (self.current, self.current)),
            })
        elif event == "delete_map":
            self.current = ""
        elif event == "upload_bkmap":
            self.current = "200"
        return 0


def test_saved_map_path_finds_registered_map():
    st = FakeStream(saved=[{"mapId": "7", "bkmapPath": "/m/7.bkmap"}])
    assert recharge.saved_map_path(st, "7") == "/m/7.bkmap"
    assert recharge.saved_map_path(st, "8") == ""


def test_ensure_map_saved_skips_save_when_already_registered():
    st = FakeStream(mapid="7",
                    saved=[{"mapId": "7", "bkmapPath": "/m/7.bkmap"}])
    logs = []
    assert recharge.ensure_map_saved(st, None, "7", logs.append) \
        == "/m/7.bkmap"
    assert st.events == []
    assert any("已保存" in line for line in logs)


def test_ensure_map_saved_manually_saves_unsaved_map(monkeypatch):
    st = FakeStream(mapid="9")
    calls = []

    def fake_save(st_, mcu, mapid, last_ts, log):
        calls.append(mapid)
        st_.post_event("/event/task_manager",
                       "app_sweeper_multi_map_save_map", {})
        return "/userdata/store/maps/9/map/9.bkmap", last_ts

    monkeypatch.setattr(recharge, "_save_current_map", fake_save)
    logs = []
    path = recharge.ensure_map_saved(st, None, "9", logs.append)
    assert calls == ["9"]
    assert path == "/userdata/store/maps/9/map/9.bkmap"
    assert any("手动保存" in line for line in logs)


def test_ensure_map_saved_reports_failure_when_still_missing(monkeypatch):
    st = FakeStream(mapid="9")

    def fake_save(st_, mcu, mapid, last_ts, log):
        return "/userdata/store/maps/9/map/9.bkmap", last_ts

    monkeypatch.setattr(recharge, "_save_current_map", fake_save)
    logs = []
    assert recharge.ensure_map_saved(st, None, "9", logs.append) == ""
    assert any("仍没有地图" in line for line in logs)


def test_restore_test_map_noop_when_same_map(monkeypatch):
    st = FakeStream(mapid="5",
                    saved=[{"mapId": "5", "bkmapPath": "/m/5.bkmap"}])

    def boom(*a, **k):
        raise AssertionError("同图时不应停止任务/加载地图")

    monkeypatch.setattr(recharge, "_stop_clean_idle", boom)
    monkeypatch.setattr(recharge, "_load_map", boom)
    assert recharge.restore_test_map(st, None, "5", "/m/5.bkmap",
                                     lambda _m: None)


def test_restore_test_map_reloads_after_map_switched(monkeypatch):
    st = FakeStream(mapid="1",
                    saved=[{"mapId": "5", "bkmapPath": "/m/5.bkmap"}])
    calls = {}

    def fake_stop(st_, svc, timeout=20.0, stopped=None):
        calls["stopped"] = True

    def fake_load(st_, path, mapid, log):
        calls["load"] = (path, mapid)
        st_.current = str(mapid)
        return True

    monkeypatch.setattr(recharge, "_stop_clean_idle", fake_stop)
    monkeypatch.setattr(recharge, "_load_map", fake_load)
    monkeypatch.setattr(recharge, "_wait_idle", lambda *a, **k: True)
    logs = []
    assert recharge.restore_test_map(st, object(), "5", "/m/5.bkmap",
                                     logs.append)
    assert calls["stopped"] is True
    assert calls["load"] == ("/m/5.bkmap", "5")
    assert any("重新加载测试图" in line for line in logs)


def test_prepare_navigation_restores_map_before_nav(monkeypatch):
    """回充失败后下一轮导航前同样先恢复测试图(用户 2026-12-01)。"""
    seen = {}

    def fake_restore(st_, svc, mapid, bkmap, log, stopped=None):
        seen["args"] = (mapid, bkmap, stopped)
        return True

    monkeypatch.setattr(recharge, "restore_test_map", fake_restore)
    stop = lambda: False
    assert recharge.prepare_navigation(object(), object(), "5",
                                       "/m/5.bkmap", lambda _m: None, stop)
    assert seen["args"] == ("5", "/m/5.bkmap", stop)


def test_restore_test_map_fails_without_bkmap():
    st = FakeStream(mapid="1")
    logs = []
    assert not recharge.restore_test_map(st, None, "5", "", logs.append)
    assert any("找不到测试图" in line for line in logs)


def test_read_base_pose_prefers_charger_center(monkeypatch):
    import math

    class S:
        def values(self):
            return {"/Charger/ChargerInfo": {
                "PoseX": -767, "PoseY": 410, "PosePhi": -11}}

    monkeypatch.setattr(recharge, "_read_pose",
                        lambda _st: {"Result": True, "X": 0, "Y": 0,
                                     "Phi": 0})
    pose = recharge._read_base_pose(S())
    assert abs(pose["X"] + 0.767) < 1e-9
    assert abs(pose["Y"] - 0.410) < 1e-9
    assert abs(pose["Phi"] - math.radians(-11)) < 1e-9


def test_nearest_free_point_keeps_inside_and_snaps_outside():
    md = {"width": 20, "height": 20, "resolution": 0.1,
          "x_min": 0.0, "y_min": 0.0, "grid": bytes([1]) * 400,
          "areas": {}}
    assert recharge.nearest_free_point(md, (1.0, 1.0)) == (1.0, 1.0)
    snapped = recharge.nearest_free_point(md, (2.5, 1.0))
    assert snapped is not None
    assert 1.7 <= snapped[0] <= 1.95
    assert recharge.nearest_free_point(
        {"width": 20, "height": 20, "resolution": 0.1, "x_min": 0.0,
         "y_min": 0.0, "grid": bytes([0]) * 400, "areas": {}},
        (1.0, 1.0)) is None


def test_pull_back_to_free_keeps_angle_and_backs_off_wall():
    grid = bytearray([1]) * (50 * 50)
    for row in range(50):
        for col in range(30, 50):
            grid[row * 50 + col] = 0
    md = {"width": 50, "height": 50, "resolution": 0.1,
          "x_min": 0.0, "y_min": 0.0, "grid": bytes(grid),
          "areas": {}}
    assert recharge.pull_back_to_free(md, (1.0, 1.0), (2.0, 1.0)) == \
        ((2.0, 1.0), 0.0)
    xy, back = recharge.pull_back_to_free(md, (1.0, 1.0), (3.2, 1.0))
    assert back > 0 and xy is not None
    assert 2.7 <= xy[0] <= 2.95 and abs(xy[1] - 1.0) < 1e-9
    blocked = {"width": 50, "height": 50, "resolution": 0.1,
               "x_min": 0.0, "y_min": 0.0,
               "grid": bytes([0]) * (50 * 50), "areas": {}}
    assert recharge.pull_back_to_free(
        blocked, (1.0, 1.0), (2.0, 1.0))[0] is None
    assert recharge.pull_back_to_free(
        None, (1.0, 1.0), (2.0, 1.0)) == ((2.0, 1.0), 0.0)


def test_recharge_fail_event_detection():
    assert recharge._recharge_fail_event(
        "recv id:back_charger_fail from:400") == "back_charger_fail"
    assert recharge._recharge_fail_event(
        "EVENT infrared_guidance_back_charger_fail") == \
        "infrared_guidance_back_charger_fail"
    assert recharge._recharge_fail_event("normal path follow") == ""


def test_parse_nav_pose_supports_both_log_formats():
    assert recharge._parse_nav_pose(
        "12-3 8:4:9.102/NA D/target_navigator.cpp:472 "
        "cur_pose_ = (0.40, 0.39, -2.18) OpenPathByCircle") == (0.40, 0.39)
    assert recharge._parse_nav_pose(
        "CLEAN 11-30 7:24:52.887/NA D/motion_path_follow_zigzag.cpp:2336 "
        "current_path_index_:1 cur_pose_(0.278372,-2.230347)"
    ) == (0.278372, -2.230347)
    assert recharge._parse_nav_pose("no pose here") is None


def test_target_xy_applies_offset_inward_and_pullback():
    grid = bytearray([1]) * (50 * 50)
    md = {"width": 50, "height": 50, "resolution": 0.1,
          "x_min": 0.0, "y_min": 0.0, "grid": bytes(grid), "areas": {}}
    base = {"X": 1.0, "Y": 2.0, "Phi": 0.0}
    xy, back, raw = recharge.target_xy(md, base, 90, 1.0)
    assert xy == (2.10, 2.0) and back == 0.0 and raw == (2.10, 2.0)
    xy, back, raw = recharge.target_xy(md, base, 180, 1.0)
    assert abs(xy[0] - 1.0) < 1e-9 and abs(xy[1] - 0.90) < 1e-9
    assert back == 0.0
    for row in range(50):
        for col in range(30, 50):
            grid[row * 50 + col] = 0
    md["grid"] = bytes(grid)
    xy, back, raw = recharge.target_xy(md, base, 90, 2.0)
    assert back > 0 and xy is not None and 2.7 <= xy[0] <= 2.95


def test_point_geometry_uses_90_as_front():
    base = {"X": 1.0, "Y": 2.0, "Phi": 0.0}
    x, y = recharge.point_xy(base, 90, 1.0)
    assert abs(x - 2.0) < 1e-9 and abs(y - 2.0) < 1e-9
    x, y = recharge.point_xy(base, 180, 1.0)
    assert abs(x - 1.0) < 1e-9 and abs(y - 1.0) < 1e-9
    x, y = recharge.point_xy(base, 0, 1.0)
    assert abs(x - 1.0) < 1e-9 and abs(y - 3.0) < 1e-9


def test_send_find_charger_retries_until_stream_ready():
    class Svc:
        def __init__(self):
            self.calls = 0

        def start_find_charger(self):
            self.calls += 1
            return self.calls >= 3

    svc = Svc()
    logs = []
    sent, stopped = recharge.send_find_charger_with_retry(
        svc, logs.append, retries=3, gap_s=0)
    assert sent and not stopped and svc.calls == 3
    assert any("第 2/3 次" in line for line in logs)
    assert any("等待上传流恢复" in line for line in logs)


def test_send_find_charger_reports_failure_after_retries():
    class Svc:
        def start_find_charger(self):
            return False

    sent, stopped = recharge.send_find_charger_with_retry(
        Svc(), lambda _m: None, retries=2, gap_s=0)
    assert not sent and not stopped


def test_send_find_charger_stops_on_user_stop():
    import threading
    ev = threading.Event()
    ev.set()

    class Svc:
        def start_find_charger(self):
            raise AssertionError("用户已停止, 不应再下发")

    sent, stopped = recharge.send_find_charger_with_retry(
        Svc(), lambda _m: None, stopped=ev, retries=3, gap_s=0)
    assert not sent and stopped


def test_orientation_phi_front_left_right():
    base = {"X": 0.0, "Y": 0.0}
    target = (1.0, 0.0)          # 基站位于目标点正西 -> 车头朝东(0°)
    assert abs(recharge.orientation_phi(base, target, 0.0)) < 1e-9
    assert abs(recharge.orientation_phi(base, target, 90.0)
               - math.pi / 2) < 1e-9
    assert abs(recharge.orientation_phi(base, target, -90.0)
               + math.pi / 2) < 1e-9
    # 基站位于目标点正东 -> 车头朝西(pi), 左转回到 -pi/2
    base2 = {"X": 1.0, "Y": 0.0}
    assert abs(abs(recharge.orientation_phi(base2, (0.0, 0.0), 0.0))
               - math.pi) < 1e-9
    assert abs(recharge.orientation_phi(base2, (0.0, 0.0), 90.0)
               + math.pi / 2) < 1e-9


def test_remote_ctrl_speed_payload():
    class St:
        def __init__(self):
            self.calls = []

        def carrier_speed(self, line_speed, angular_speed, duration_ms):
            self.calls.append((line_speed, angular_speed, duration_ms))
            return 0

    st = St()
    assert recharge.remote_ctrl_speed(st, 0, 1500, 150)
    assert st.calls == [(0, 1500, 150)]


def test_turn_to_heading_change_speed_and_stop(monkeypatch):
    """转向走 task_manager change_speed, 按整段 duration 旋转."""
    monkeypatch.setattr(recharge, "_sleep", lambda s, stopped: True)

    rate_scale = (recharge.REMOTE_TURN_RATE_RAD_S
                  / (recharge.REMOTE_TURN_W_MRAD_S / 1000.0))

    class St:
        def __init__(self):
            self.phi = 0.0
            self.events = []

        def call_service(self, path, params=None, timeout_ms=0):
            if path == "/MapData/GetSlamPose":
                return {"rc": 0, "data": {"Result": True, "X": 0.0,
                                          "Y": 0.0, "Phi": self.phi}}
            return {"rc": 0, "data": {}}

        def post_event(self, topic, event, payload=None):
            p = dict(payload or {})
            self.events.append((topic, event, p))
            self.phi += (float(p.get("speed_w", 0)) / 1000.0
                         * float(p.get("duration", 0)) / 1000.0
                         * rate_scale)
            return 0

    st = St()
    target = math.pi / 2
    assert recharge.turn_to_heading(st, target, None, None)
    assert abs(st.phi - target) <= recharge.REMOTE_TURN_TOL_RAD * 2
    assert st.events and all(e[1] == "change_speed" for e in st.events)
    assert st.events[-1][2]["speed_w"] == 0
    assert st.events[-1][2]["duration"] <= 1


def test_turn_to_heading_stale_pose_one_chunk(monkeypatch):
    """位姿不刷新时不重复下发同一段旋转(避免原地多转一圈)."""
    monkeypatch.setattr(recharge, "_sleep", lambda s, stopped: True)

    class St:
        def __init__(self):
            self.events = []

        def call_service(self, path, params=None, timeout_ms=0):
            return {"rc": 0, "data": {"Result": True, "X": 0.0,
                                      "Y": 0.0, "Phi": 0.0}}

        def post_event(self, topic, event, payload=None):
            self.events.append((topic, event, dict(payload or {})))
            return 0

    st = St()
    assert recharge.turn_to_heading(st, 1.0, None, None)
    rotating = [e for e in st.events if e[2].get("speed_w")]
    assert len(rotating) == 1

    # 小角度同样不能把旧位姿当“已刷新”而重复下发
    st2 = St()
    assert recharge.turn_to_heading(st2, math.radians(10.0), None, None)
    rotating2 = [e for e in st2.events if e[2].get("speed_w")]
    assert len(rotating2) == 1


def test_write_recharge_report(tmp_path):
    result = {"ip": "1.2.3.4", "start_time": "2026-12-02 10:00:00",
              "cases": [{"index": 1, "angle": 90, "dist": 1.0,
                         "orient": "前", "nav": "通过", "result": "通过",
                         "seconds": 12.3, "arrive_dist": 2.16, "colli_dir": "", "colli_cnt": 0,
                         "reason": ""}]}
    path = recharge._write_recharge_report(result, str(tmp_path),
                                          lambda _m: None)
    assert path and path.endswith(".xlsx")
    from openpyxl import load_workbook
    wb = load_workbook(path)
    assert wb.sheetnames == ["汇总", "点位明细"]
    ws = wb["点位明细"]
    headers = [c.value for c in ws[1]]
    idx = headers.index("距基站(m)") + 1
    assert ws.cell(2, idx).value == 2.16
    # 距基站固定 2 位小数显示(1.00 不显示成 1)
    assert ws.cell(2, idx).number_format == "0.00"
    # 表头/明细全部居中(用户 2026-12-09), 长文本换行, 并冻结表头
    for c in ws[1]:
        assert c.alignment.horizontal == "center"
    for row in ws.iter_rows(min_row=2):
        for c in row:
            assert c.alignment.horizontal == "center"
            assert c.alignment.vertical == "center"
            assert c.alignment.wrap_text is True
    assert ws.freeze_panes is None      # 不冻结表头(用户 2026-12-09)
    assert (tmp_path / "result.json").is_file()


def test_ceil_2_carry_no_rounding():
    """到点距离保留 2 位, 进一法: 有尾数就进位, 不是四舍五入."""
    assert recharge.ceil_2(0.994) == 1.0
    assert recharge.ceil_2(0.989) == 0.99
    assert recharge.ceil_2(0.985) == 0.99
    assert recharge.ceil_2(1.982) == 1.99
    assert recharge.ceil_2(2.16) == 2.16
    assert recharge.ceil_2(2.0) == 2.0
    assert recharge.ceil_2(None) is None


def test_wait_explore_map_waits_for_build_then_return(monkeypatch):
    seq = iter(["work_status_charging", "work_status_explore_map",
                "work_status_explore_map", "work_status_charging"])
    monkeypatch.setattr(recharge, "_status_text",
                        lambda _st: next(seq, "work_status_charging"))
    monkeypatch.setattr(recharge, "_sleep", lambda *a, **k: True)
    logs = []
    assert recharge.wait_explore_map_done(
        object(), timeout=30, log=logs.append)
    assert any("进入建图状态" in line for line in logs)
    assert any("已回到基站" in line for line in logs)


def test_ensure_dedicated_map_reuses_existing(monkeypatch):
    monkeypatch.setattr(recharge, "ensure_base_for_build",
                        lambda *a, **k: True)
    monkeypatch.setattr(recharge, "_asset_sha256", lambda: "same")
    monkeypatch.setattr(recharge, "dedicated_map_status",
                        lambda ip: {"exists": True, "valid": True,
                                    "sha": "same", "size": 10})
    monkeypatch.setattr(recharge, "build_dedicated_map",
                        lambda *a, **k: (_ for _ in ()).throw(
                            AssertionError("已有专用图不应再建图")))
    monkeypatch.setattr(recharge, "upload_dedicated_asset",
                        lambda *a, **k: (_ for _ in ()).throw(
                            AssertionError("同 SHA 不应上传")))
    logs = []
    assert recharge.ensure_dedicated_map(
        FakeStream(), object(), "1.2.3.4", logs.append) \
        == recharge.DEDICATED_BKMP
    assert any("使用已有回充专用图" in line for line in logs)


def test_ensure_dedicated_map_exports_current_map(monkeypatch):
    st = FakeStream(mapid="7",
                    saved=[{"mapId": "7",
                            "bkmapPath": "/userdata/store/maps/7/map/7.bkmap"}])
    monkeypatch.setattr(recharge, "ensure_base_for_build",
                        lambda *a, **k: True)
    monkeypatch.setattr(recharge, "_asset_sha256", lambda: "x")
    monkeypatch.setattr(recharge, "dedicated_map_status",
                        lambda ip: {"exists": False, "valid": False,
                                    "sha": "", "size": 0})
    monkeypatch.setattr(recharge, "upload_dedicated_asset",
                        lambda ip, log: False)
    seen = {}

    def fake_pack(ip, log, st=None, mapid=None):
        seen["mapid"] = mapid
        return recharge.DEDICATED_BKMP

    monkeypatch.setattr(recharge, "pack_dedicated_backup", fake_pack)
    monkeypatch.setattr(recharge, "build_dedicated_map",
                        lambda *a, **k: (_ for _ in ()).throw(
                            AssertionError("导出成功不应再建图")))
    logs = []
    assert recharge.ensure_dedicated_map(
        st, object(), "1.2.3.4", logs.append) == recharge.DEDICATED_BKMP
    assert seen["mapid"] == "7"
    assert any("导出为回充专用图" in line for line in logs)


def test_startup_failure_does_not_write_report(monkeypatch, tmp_path):
    st = FakeStream(mapid="5")
    monkeypatch.setattr(
        recharge, "open_test_io",
        lambda *a, **k: (st, None, False, False))
    monkeypatch.setattr(recharge, "close_test_io", lambda *a, **k: None)
    # 假 IP 不要真去 SSH 备份/恢复地图
    monkeypatch.setattr(recharge, "_ssh_ok", lambda *a, **k: False)
    monkeypatch.setattr(recharge, "_read_pose", lambda _st: {})
    monkeypatch.setattr(recharge, "wait_base_pose", lambda *a, **k: {})
    out = tmp_path / "out"
    result, base, report = recharge.run_recharge_test(
        "1.2.3.4", out_dir=str(out), build_map=False)
    assert "读不到可靠的基站位姿" in (result.get("end_reason") or "")
    assert report == "" and base == ""
    assert not out.exists()


def test_build_ready_excludes_base_station_and_base_tasks():
    assert "work_status_base_station" not in recharge.BASE_STATUSES
    assert "work_status_collect_dust" not in recharge.BASE_STATUSES
    assert "work_status_wash_mop" not in recharge.BASE_STATUSES
    assert "work_status_charging" in recharge.BASE_STATUSES
    assert "work_status_full_charging" in recharge.BASE_STATUSES
    assert "work_status_dry_mop" in recharge.BASE_STATUSES


def test_stop_flag_accepts_threading_event():
    import threading
    ev = threading.Event()
    flag = recharge._stop_flag(ev)
    assert callable(flag) and flag() is False
    ev.set()
    assert flag() is True
    assert recharge._stop_flag(None) is None


def test_ensure_base_starts_find_charger_when_away(monkeypatch):
    st = FakeStream()
    st.status = "work_status_idle"
    calls = {"find": 0, "stop": 0}

    class Svc:
        def start_find_charger(self):
            calls["find"] += 1
            return True

    waits = iter([False, True])
    monkeypatch.setattr(
        recharge, "wait_base_status",
        lambda *a, **k: next(waits, True))
    monkeypatch.setattr(
        recharge, "_stop_clean_idle",
        lambda *a, **k: calls.__setitem__("stop", calls["stop"] + 1) or True)
    logs = []
    assert recharge.ensure_base_for_build(st, Svc(), logs.append)
    assert calls["find"] == 1
    assert any("下发回充" in line for line in logs)


def test_pack_dedicated_backup_uses_full_bkmap(monkeypatch):
    calls = {}
    monkeypatch.setattr(recharge, "_ssh_ok", lambda ip, cmd, timeout=20: True)
    monkeypatch.setattr(
        recharge, "_pack_full_bkmap",
        lambda ip, path, *a, **k: calls.setdefault("path", path) or True)
    logs = []
    assert recharge.pack_dedicated_backup("1.2.3.4", logs.append) \
        == recharge.DEDICATED_BKMP
    assert calls["path"] == recharge.DEDICATED_BKMP
    assert any("已备份" in line for line in logs)


def test_evict_oldest_map_skips_protected_and_uses_created_time(monkeypatch):
    maps = [
        {"mapId": "1", "bkmapPath": "/m/1.bkmap",
         "createdTime": "2020-01-01T00:00:00Z"},
        {"mapId": "2", "bkmapPath": "/m/2.bkmap",
         "createdTime": "2021-01-01T00:00:00Z"},
        {"mapId": "3", "bkmapPath": "/m/3.bkmap",
         "createdTime": "2022-01-01T00:00:00Z"},
    ]
    st = FakeStream(mapid="3", saved=maps)
    seen = {}
    monkeypatch.setattr(recharge, "_stop_clean_idle", lambda *a, **k: True)
    monkeypatch.setattr(recharge, "_wait_idle", lambda *a, **k: True)
    def fake_load(st_, path, mid, log):
        seen["load"] = (path, mid)
        st_.current = mid
        return True

    def fake_delete(st_, log):
        seen["deleted"] = st_.current
        st_.current = ""
        return True

    monkeypatch.setattr(recharge, "_load_map", fake_load)
    monkeypatch.setattr(recharge, "_delete_current_map", fake_delete)
    logs = []
    assert recharge.evict_oldest_map(st, logs.append, protect={"1"})
    assert seen["load"] == ("/m/2.bkmap", "2")
    assert seen["deleted"] == "2"


def test_upload_dedicated_map_deletes_current_first(monkeypatch):
    st = FakeStream(mapid="old")
    monkeypatch.setattr(recharge, "_stop_clean_idle", lambda *a, **k: True)
    monkeypatch.setattr(recharge, "_wait_idle", lambda *a, **k: True)
    logs = []
    mid = recharge.upload_dedicated_map(st, object(), logs.append)
    assert mid == "200"
    kinds = [ev[1] for ev in st.events]
    assert kinds.index("/MapData/DeleteMap") < kinds.index("upload_bkmap")
    assert any("已从备份恢复专用图" in line for line in logs)


def test_recharge_worker_runs_and_reports(monkeypatch):
    """Worker 把执行器结果/状态转成 Qt 信号(不连真机)。"""
    import gui.recharge_page as rp
    seen = {}

    def fake_run(ip, **kwargs):
        seen["ip"] = ip
        kwargs["on_state"]({"kind": "point", "phase": "done", "index": 0,
                            "row": {"result": "通过"}})
        return ({"completed": True,
                 "cases": [{"result": "通过"}]}, "/tmp/base", "/tmp/r.xlsx")

    monkeypatch.setattr(rp, "run_recharge_test", fake_run)
    result = {}
    worker = rp.RechargeWorker("1.2.3.4")
    worker.state.connect(lambda s: result.setdefault("state", s))
    worker.finished_run.connect(
        lambda ok, msg, base: result.update(ok=ok, msg=msg, base=base))
    worker.run()
    assert seen["ip"] == "1.2.3.4"
    assert result["state"]["kind"] == "point"
    assert result["ok"] is True and result["base"] == "/tmp/base"


def test_recharge_page_updates_row_on_worker_state():
    from PySide6.QtWidgets import QApplication
    app = QApplication.instance() or QApplication([])
    assert app is not None
    from gui.recharge_page import RechargePage
    page = RechargePage(device=None)
    from PySide6.QtWidgets import QHeaderView
    hdr = page.table.horizontalHeader()
    assert hdr.sectionResizeMode(8) == QHeaderView.Stretch
    assert hdr.sectionResizeMode(7) == QHeaderView.ResizeToContents
    assert page.table.columnWidth(3) == 64
    assert page.table.columnWidth(4) == 88
    assert not hasattr(page, "build_map_chk"), "测试前建图改为默认, 不再有勾选框"
    page._append("测试日志")
    import re
    assert re.search(r"^\[\d\d:\d\d:\d\d\] 测试日志$",
                     page.log.toPlainText().splitlines()[-1])
    page._on_state({"kind": "point", "phase": "run", "index": 0,
                    "row": {"angle": 90, "dist": 1.0, "orient": "前"}})
    assert page.table.item(0, 3).text() == "进行中"
    assert page.map_view._current is not None
    page._on_state({"kind": "point", "phase": "done", "index": 0,
                    "row": {"angle": 90, "dist": 1.0, "orient": "前",
                            "result": "通过", "nav": "通过",
                            "seconds": 12.3, "colli_dir": "左×1",
                            "colli_cnt": 1, "reason": ""}})
    assert page.table.item(0, 3).text() == "通过"
    assert page.table.item(0, 4).text() == "通过"
    assert page.map_view._current is None
    page.deleteLater()


def _upload_env(monkeypatch, ids, evict=False):
    monkeypatch.setattr(recharge, "_stop_clean_idle", lambda *a, **k: True)
    monkeypatch.setattr(recharge, "_wait_idle", lambda *a, **k: True)
    monkeypatch.setattr(recharge, "invalidate_shared_map", lambda: None)
    monkeypatch.setattr(recharge.time, "sleep", lambda *_: None)
    monkeypatch.setattr(recharge, "_delete_current_map",
                        lambda *a, **k: True)
    seq = iter(ids)
    monkeypatch.setattr(recharge, "active_map_id_raw",
                        lambda st: next(seq, "0"))
    seen = {"evict": 0}

    def fake_evict(*a, **k):
        seen["evict"] += 1
        return evict

    monkeypatch.setattr(recharge, "evict_oldest_map", fake_evict)
    return seen


class _EventSt:
    def __init__(self):
        self.events = []

    def post_event(self, topic, event, payload=None):
        self.events.append((topic, event, payload or {}))
        return 0


def test_upload_dedicated_map_ignores_zero_map_id(monkeypatch):
    """删除后固件把 mapID 置成 "0" 不能当成上传成功(2026-12-04 审查)."""
    _upload_env(monkeypatch, ["old", "0", "0", "123"])
    mid = recharge.upload_dedicated_map(_EventSt(), object(), lambda _m: None)
    assert mid == "123"


def test_upload_dedicated_map_fails_when_map_stays_zero(monkeypatch):
    seen = _upload_env(monkeypatch, ["old"] + ["0"] * 50, evict=False)
    logs = []
    mid = recharge.upload_dedicated_map(_EventSt(), object(), logs.append)
    assert mid == ""
    # 3 轮重建上传流重试, 每轮都会尝试腾一次槽位
    assert seen["evict"] == 3
    assert any("失败" in line for line in logs)


def test_backup_original_map_copies_to_original_dir(monkeypatch):
    """测试前把活动地图备份到独立目录(收尾恢复用)."""
    cmds = []

    def fake_ssh(ip, cmd, *a, **k):
        cmds.append(cmd)
        # 第二个候选 /userdata/store/maps/5.bkmap 可用
        return "/userdata/store/maps/5.bkmap" in cmd

    monkeypatch.setattr(recharge, "_ssh_ok", fake_ssh)
    logs = []
    path = recharge.backup_original_map("1.2.3.4", "5", logs.append)
    assert path == "/userdata/autotest/original_map/5.bkmap"
    assert any("已备份测试前地图" in line for line in logs)
    assert cmds


def test_restore_original_map_uploads_backup(monkeypatch):
    """收尾 upload_bkmap 加载回测试前地图."""
    state = {"cur": "7"}

    class St:
        def __init__(self):
            self.events = []

        def post_event(self, topic, event, payload=None):
            self.events.append((topic, event, payload or {}))
            state["cur"] = "5"      # 上传后活动图变回原图
            return 0

    monkeypatch.setattr(recharge, "_ssh_ok", lambda *a, **k: True)
    monkeypatch.setattr(recharge, "active_map_id_raw", lambda st: state["cur"])
    monkeypatch.setattr(recharge, "_sleep", lambda *a, **k: True)
    monkeypatch.setattr(recharge, "_wait_idle", lambda *a, **k: True)
    monkeypatch.setattr(recharge, "invalidate_shared_map", lambda: None)
    st = St()
    logs = []
    assert recharge.restore_original_map(
        st, "1.2.3.4", "5",
        "/userdata/autotest/original_map/5.bkmap", logs.append)
    assert st.events[0][1] == "upload_bkmap"
    assert st.events[0][2]["bkmap_path"].endswith("5.bkmap")
    assert any("已加载回测试前地图" in line for line in logs)


def test_recharge_worker_marks_user_stopped(monkeypatch):
    """开测前等充电时用户点停止 → 不是启动失败, 要标记出来."""
    import gui.recharge_page as rp

    def fake_run(ip, **kwargs):
        return ({"completed": False, "end_reason": "用户停止",
                 "cases": []}, "", "")

    monkeypatch.setattr(rp, "run_recharge_test", fake_run)
    worker = rp.RechargeWorker("1.2.3.4")
    got = {}
    worker.finished_run.connect(
        lambda ok, msg, base: got.update(ok=ok, msg=msg, base=base))
    worker.run()
    assert worker.stopped_by_user is True
    assert got["ok"] is False and got["base"] == ""


def test_recharge_page_no_critical_on_user_stop(monkeypatch):
    from PySide6.QtWidgets import QApplication
    app = QApplication.instance() or QApplication([])
    assert app is not None
    import gui.recharge_page as rp
    page = rp.RechargePage(device=None)
    calls = []
    monkeypatch.setattr(rp.QMessageBox, "critical",
                        staticmethod(lambda *a, **k: calls.append(a)))
    worker = rp.RechargeWorker("1.2.3.4")
    worker.stopped_by_user = True
    page.worker = worker
    page._last_run_ok = False
    page._last_run_base = ""
    page._last_run_message = "完成 0 个点位，通过 0；未完成: 用户停止"
    page._on_worker_thread_finished()
    assert calls == [], "用户停止不应弹“回充测试启动失败”"


def test_dedicated_asset_is_valid_bkmap():
    """随工具携带的回充专用图必须是完整可解的 bkmap."""
    import io
    import tarfile
    with open(recharge.DEDICATED_ASSET, "rb") as f:
        data = f.read()
    tf = tarfile.open(fileobj=io.BytesIO(data), mode="r:gz")
    names = tf.getnames()
    root = [n for n in names if n.endswith("map_record.json")][0].rsplit("/", 1)[0]
    meta = json.loads(tf.extractfile(root + "/map_record.json").read())
    assert meta["map_id"] == 1796614215
    assert meta["width"] == 75 and meta["height"] == 112
    assert tf.extractfile(root + "/map_record.map").read()


def _map_status(exists=True, valid=True, sha="", size=1):
    return {"exists": exists, "valid": valid, "sha": sha, "size": size}


def test_dedicated_map_status_parses_ssh_result(monkeypatch):
    monkeypatch.setattr(
        recharge, "_ssh_output",
        lambda ip, cmd, timeout=20: "SIZE=11560\nSHA=%s\nMAGIC=1f8b\n" % ("a" * 64))
    s = recharge.dedicated_map_status("1.2.3.4")
    assert s["exists"] and s["valid"] and s["size"] == 11560
    assert s["sha"] == "a" * 64
    monkeypatch.setattr(recharge, "_ssh_output", lambda *a, **k: "NO\n")
    assert not recharge.dedicated_map_status("1.2.3.4")["exists"]
    monkeypatch.setattr(recharge, "_ssh_output", lambda *a, **k: None)
    assert not recharge.dedicated_map_status("1.2.3.4")["exists"]


def test_ensure_dedicated_map_uploads_bundled_asset(monkeypatch):
    """机器人没有专用图时, 优先上传随工具携带的那张."""
    calls = []
    monkeypatch.setattr(recharge, "_asset_sha256", lambda: "new")
    monkeypatch.setattr(recharge, "dedicated_map_status",
                        lambda ip: _map_status(False, False))
    monkeypatch.setattr(recharge, "ensure_base_for_build",
                        lambda *a, **k: True)
    monkeypatch.setattr(recharge, "upload_dedicated_asset",
                        lambda ip, log: (calls.append("upload"), True)[1])
    monkeypatch.setattr(recharge, "pack_dedicated_backup",
                        lambda *a, **k: calls.append("export") or "x")
    monkeypatch.setattr(recharge, "build_dedicated_map",
                        lambda *a, **k: calls.append("build") or "x")
    logs = []
    got = recharge.ensure_dedicated_map(object(), object(), "1.2.3.4",
                                        logs.append)
    assert got == recharge.DEDICATED_BKMP
    assert calls == ["upload"]
    assert any("随工具" in line for line in logs)


def test_ensure_dedicated_map_replaces_different_map_after_backup(monkeypatch):
    calls = []
    monkeypatch.setattr(recharge, "_asset_sha256", lambda: "new")
    monkeypatch.setattr(recharge, "dedicated_map_status",
                        lambda ip: _map_status(True, True, "old", 10))
    monkeypatch.setattr(recharge, "ensure_base_for_build",
                        lambda *a, **k: True)
    monkeypatch.setattr(recharge, "backup_dedicated_map",
                        lambda ip, log: (calls.append("backup"), True)[1])
    monkeypatch.setattr(recharge, "upload_dedicated_asset",
                        lambda ip, log: (calls.append("upload"), True)[1])
    logs = []
    got = recharge.ensure_dedicated_map(object(), object(), "1.2.3.4",
                                        logs.append)
    assert got == recharge.DEDICATED_BKMP
    assert calls == ["backup", "upload"]


def test_ensure_dedicated_map_keeps_existing_when_same_sha(monkeypatch):
    monkeypatch.setattr(recharge, "_asset_sha256", lambda: "same")
    monkeypatch.setattr(recharge, "dedicated_map_status",
                        lambda ip: _map_status(True, True, "same", 10))

    def boom(*a, **k):
        raise AssertionError("同 SHA 不应备份/上传")

    monkeypatch.setattr(recharge, "backup_dedicated_map", boom)
    monkeypatch.setattr(recharge, "upload_dedicated_asset", boom)
    monkeypatch.setattr(recharge, "ensure_base_for_build",
                        lambda *a, **k: True)
    got = recharge.ensure_dedicated_map(object(), object(), "1.2.3.4",
                                        lambda _m: None)
    assert got == recharge.DEDICATED_BKMP


def test_ensure_dedicated_map_keeps_existing_when_backup_fails(monkeypatch):
    monkeypatch.setattr(recharge, "_asset_sha256", lambda: "new")
    monkeypatch.setattr(recharge, "dedicated_map_status",
                        lambda ip: _map_status(True, True, "old", 10))
    monkeypatch.setattr(recharge, "ensure_base_for_build",
                        lambda *a, **k: True)
    monkeypatch.setattr(recharge, "backup_dedicated_map",
                        lambda ip, log: False)

    def boom(*a, **k):
        raise AssertionError("备份失败时不能覆盖")

    monkeypatch.setattr(recharge, "upload_dedicated_asset", boom)
    got = recharge.ensure_dedicated_map(object(), object(), "1.2.3.4",
                                        lambda _m: None)
    assert got == recharge.DEDICATED_BKMP


def test_ensure_dedicated_map_falls_back_when_asset_upload_fails(monkeypatch):
    monkeypatch.setattr(recharge, "_asset_sha256", lambda: "new")
    monkeypatch.setattr(recharge, "dedicated_map_status",
                        lambda ip: _map_status(False, False))
    monkeypatch.setattr(recharge, "ensure_base_for_build",
                        lambda *a, **k: True)
    monkeypatch.setattr(recharge, "upload_dedicated_asset",
                        lambda ip, log: False)
    monkeypatch.setattr(recharge, "active_map_id_raw", lambda st: "7")
    monkeypatch.setattr(recharge, "ensure_map_saved", lambda *a, **k: "")
    monkeypatch.setattr(recharge, "pack_dedicated_backup",
                        lambda *a, **k: "/data/dedicated.bkmap")
    logs = []
    got = recharge.ensure_dedicated_map(object(), object(), "1.2.3.4",
                                        logs.append)
    assert got == "/data/dedicated.bkmap"
    assert any("从当前设备地图导出" in line for line in logs)


def test_set_sweep_only_switches_before_test():
    from core.apos.test_runtime import set_sweep_only

    class Svc:
        def __init__(self):
            self.mode = None

        def set_clean_mode(self, mode):
            self.mode = mode
            return True

    svc = Svc()
    logs = []
    assert set_sweep_only(svc, logs.append) is True
    assert svc.mode == "sweepOnly"
    assert any("仅扫" in line for line in logs)


def test_set_sweep_only_failure_does_not_raise():
    from core.apos.test_runtime import set_sweep_only

    class Svc:
        def set_clean_mode(self, mode):
            raise RuntimeError("boom")

    logs = []
    assert set_sweep_only(Svc(), logs.append) is False
    assert any("异常" in line for line in logs)


def test_dist_to_base_supports_tuple_and_dict():
    base = {"X": 0.0, "Y": 0.0}
    assert abs(recharge.dist_to_base((3.0, 4.0), base) - 5.0) < 1e-9
    assert abs(recharge.dist_to_base({"X": 3.0, "Y": -4.0}, base) - 5.0) < 1e-9
    assert recharge.dist_to_base(None, base) is None


def test_upload_dedicated_map_accepts_same_id_after_delete(monkeypatch):
    """专用图与当前图同 ID: 删图确认后重载同一 ID 是有效的."""
    _upload_env(monkeypatch, ["1796614215", "0", "1796614215"])
    mid = recharge.upload_dedicated_map(_EventSt(), object(), lambda _m: None)
    assert mid == "1796614215"


def test_delete_current_map_uses_mapdata_event():
    """删图走 AP 同款 /MapData/DeleteMap."""
    st = FakeStream(mapid="5")
    logs = []
    assert recharge._delete_current_map(st, logs.append)
    assert ("binpack", "/MapData/DeleteMap",
            {"JsonParam": "{}"}) in st.events
    assert st.current == ""


def test_delete_current_map_deletes_store_when_ip_given(monkeypatch):
    st = FakeStream(mapid="5")
    seen = {}
    monkeypatch.setattr(
        recharge, "delete_stored_map",
        lambda ip, mid, log: seen.update(ip=ip, mid=mid) or True)
    assert recharge._delete_current_map(st, lambda _m: None, ip="1.2.3.4")
    assert seen == {"ip": "1.2.3.4", "mid": "5"}


def test_delete_stored_map_backs_up_and_removes(monkeypatch):
    cmds = []

    class O:
        def read(self):
            return b"DELETED\n"

    class C:
        def exec_command(self, cmd, timeout=20):
            cmds.append(cmd)
            return None, O(), None

    monkeypatch.setattr(recharge, "_ssh_get", lambda ip: C())
    logs = []
    assert recharge.delete_stored_map("1.2.3.4", "123", logs.append)
    assert "rm -rf /userdata/store/maps/123" in cmds[0]
    assert "cp -f /userdata/store/maps/123.bkmap" in cmds[0]
