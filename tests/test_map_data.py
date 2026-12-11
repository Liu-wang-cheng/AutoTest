# -*- coding: utf-8 -*-
"""机器人地图解析(纯函数, 不连设备)。"""
import io
import json
import struct
import tarfile

import lz4.block
import pytest

from core.apos.map_data import parse_map_files, parse_map_tar
from gui.map_picker import room_at

META = {"width": 4, "height": 3, "resolution": 0.05,
        "x_min": 0.0, "y_min": 0.0}


@pytest.fixture(scope="module")
def qapp():
    from PySide6.QtWidgets import QApplication
    app = QApplication.instance() or QApplication([])
    yield app


def _segment(data, w=4, h=3, res=0.05, x_min=0.0, y_min=0.0):
    """按真机格式拼 segmentmap: 36 字节头 + lz4 压缩的 width*height 字节。"""
    head = struct.pack("<III", 1, w, h) + struct.pack("<fff", res,
                                                      x_min, y_min)
    head += b"\x00" * 12          # 实测数据从 36 字节开始, 其余头部保留
    return head + lz4.block.compress(bytes(data), store_size=False)


def _map_tar_bytes():
    seg = [1, 1, 0, 255, 1, 1, 0, 255, 2, 2, 0, 255]
    files = {
        "map_record.map": bytes([127] * 12),
        "map_record.json": json.dumps(META).encode(),
        "map.segmentmap": _segment(seg),
        "area_info.json": json.dumps({"areaValue": []}).encode(),
        "charger_pose.json": json.dumps(
            {"charger_pose": [-0.75, -0.06]}).encode(),
    }
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tf:
        for name, data in files.items():
            info = tarfile.TarInfo("./" + name)
            info.size = len(data)
            tf.addfile(info, io.BytesIO(data))
    return buf.getvalue(), seg


def test_parse_map_tar_reads_record_bundle():
    """APOS 读回的 record.tar.gz 字节可以直接解析(与 SSH 同一套文件)。"""
    raw, seg = _map_tar_bytes()
    data = parse_map_tar(raw)
    assert (data["width"], data["height"]) == (4, 3)
    assert data["segment"] == bytes(seg)
    assert data["areas"] == {"areaValue": []}
    assert data["charger_pose"] == [-0.75, -0.06]


def test_active_map_id_falls_back_to_maps_info():
    """GetMapInfo 偶发为空时, 不能直接判“设备无地图”(用户 2026-12-08)."""
    from core.apos import map_data

    class St:
        def call_service(self, *_a, **_k):
            return {}

        def read_file_bytes(self, path, timeout_ms=0):
            if path.endswith("maps_info.json"):
                return json.dumps({"maps": [
                    {"mapId": 111, "tag": 1},
                    {"mapId": 222, "tag": 9},
                ]}).encode()
            raise OSError(path)

    assert map_data.active_map_id(St()) == "222"


def test_active_map_without_bkmap_falls_back_to_saved_map():
    """活动图是建图临时图(没有 bkmap)时, 用清单里最近保存的地图(10.123 实测)."""
    from core.apos import map_data
    raw, _seg = _map_tar_bytes()

    class St:
        def call_service(self, *_a, **_k):
            return {"data": {"Mapinfo": {"mapID": 999, "width": 400,
                                        "height": 400,
                                        "xmin": -10.0, "ymin": -10.0}}}

        def read_file_bytes(self, path, timeout_ms=0, max_bytes=None):
            if path.endswith("multi_map_info.json"):
                return json.dumps({"111": {
                    "mapId": 111, "updateTime": 5,
                    "bkmapPath": "/userdata/store/maps/111.bkmap"}}).encode()
            if path.endswith("maps_info.json"):
                return b""
            if "999" in path:
                return b""                 # 活动临时图没有 bkmap
            if path.endswith("111.bkmap"):
                return raw
            return b""

        def file_size(self, *_a, **_k):
            return -1

    data, mapid, bkmap, _can = map_data.read_active_map(
        St(), need_pack_info=False)
    assert mapid == "111"
    assert (data["width"], data["height"]) == (4, 3)
    assert bkmap.endswith("111.bkmap")


def test_fetch_map_reuses_shared_stream(monkeypatch):
    """有共享推送流时直接用同一句柄读地图，不再新开 libapos 会话。"""
    import core.apos.map_data as md
    raw, _seg = _map_tar_bytes()
    used = []

    class St:
        running = True

        def read_file_bytes(self, path, timeout_ms=0):
            used.append(path)
            return raw

    def boom(*_a, **_k):
        raise AssertionError("不应新开 UploadStream")

    monkeypatch.setattr("core.apos.stream.UploadStream", boom)
    data = md.fetch_map("1.2.3.4", stream=St())
    assert (data["width"], data["height"]) == (4, 3)
    # GetMapInfo 为空时会先探测地图清单文件, 但整包只读一次 record
    assert used[-1] == md.MAP_TAR_PATH
    assert used.count(md.MAP_TAR_PATH) == 1


def test_fetch_map_prefers_apos_and_falls_back_to_ssh(monkeypatch):
    """地图优先走 APOS 分块读; APOS 不可用才回退 SSH(用户 2026-11-29)。"""
    import core.apos.map_data as md

    calls = []

    def apos(ip, timeout, stream=None):
        calls.append("apos")
        return {"via": "apos"}

    def ssh(ip, timeout, attempts):
        calls.append("ssh")
        return {"via": "ssh"}

    monkeypatch.setattr(md, "_fetch_map_apos", apos)
    monkeypatch.setattr(md, "_fetch_map_ssh", ssh)
    assert md.fetch_map("1.2.3.4") == {"via": "apos"}
    assert calls == ["apos"]

    def apos_fail(ip, timeout, stream=None):
        raise RuntimeError("no apos")

    monkeypatch.setattr(md, "_fetch_map_apos", apos_fail)
    calls.clear()
    assert md.fetch_map("1.2.3.4") == {"via": "ssh"}
    assert calls == ["ssh"]


def test_parse_map_files_reads_grid_rooms_and_areas():
    seg = [1, 1, 0, 255, 1, 1, 0, 255, 2, 2, 0, 255]
    data = parse_map_files(
        bytes([127] * 12), json.dumps(META).encode(), b"",
        _segment(seg))
    assert (data["width"], data["height"]) == (4, 3)
    assert len(data["grid"]) == 12
    assert data["segment"] == bytes(seg)
    sm = data["segment_meta"]
    assert (sm["width"], sm["height"]) == (4, 3)
    assert abs(sm["resolution"] - 0.05) < 1e-6   # 头部是 float32
    assert (sm["x_min"], sm["y_min"]) == (0.0, 0.0)
    # 房间分割图: 像素中心落在哪一格就返回哪个房间号
    assert room_at(data, 50, 50) == 1          # 第 1 行第 1 列
    assert room_at(data, 50, 150) == 2         # 第 3 行第 1 列
    assert room_at(data, 150, 50) == 0         # 第 1 行第 3 列是 0(空)
    assert room_at(data, 250, 50) == 0         # 255(未分割) 也算没有房间
    assert room_at(data, 9000, 9000) == 0      # 地图外


def test_parse_map_files_keeps_areas_and_charger():
    area = {"areaValue": [{"id": 100, "cleanCount": 1,
                           "vertexs": [[0, 0], [1000, 0], [1000, 1000],
                                       [0, 1000]]}]}
    charger = {"charger_pose": [-0.75, -0.06]}
    data = parse_map_files(
        bytes([0] * 12), json.dumps(META).encode(),
        json.dumps(area).encode(), b"", json.dumps(charger).encode())
    assert data["areas"]["areaValue"][0]["id"] == 100
    assert data["charger_pose"] == [-0.75, -0.06]
    assert data["segment"] == b""


def test_parse_map_files_survives_bad_segment_map():
    """分割图损坏不能让整张地图打不开(房间只是没有而已)。"""
    data = parse_map_files(bytes([127] * 12), json.dumps(META).encode(),
                           b"", b"garbage" * 10)
    assert data["segment"] == b"" and data["segment_meta"] == {}
    assert len(data["grid"]) == 12


def test_room_centers_for_id_labels():
    """房间 ID 标注位置 = 该房间像素中心(用户 2026-11-28)。"""
    from gui.map_picker import room_centers

    seg = [1, 1, 0, 255, 1, 1, 0, 255, 2, 2, 0, 255]
    data = parse_map_files(bytes([127] * 12), json.dumps(META).encode(),
                           b"", _segment(seg))
    centers = room_centers(data)
    assert set(centers) == {1, 2}
    assert centers[1] == (0.5, 0.5)
    assert centers[2] == (0.5, 2.0)


def test_zone_rects_can_be_moved_on_map(qapp):
    """已画的划区矩形可以拖动位置, 松开后毫米坐标跟着更新(用户 2026-11-28)。"""
    from gui.map_picker import MapSelectorDialog

    data = parse_map_files(bytes([127] * 12), json.dumps(META).encode(), b"")
    dlg = MapSelectorDialog(data, mode="zones")
    dlg.zones = [[0, 0, 1000, 100]]
    dlg._render()
    item = dlg._zone_items[0]
    center = item.mapRectToScene(item.rect()).center()
    assert dlg._zone_item_at(center) is item
    item.setPos(10, 4)          # 10 格=500mm, 4 格=200mm(5cm/格)
    dlg._commit_zone(item)
    # y 轴上下翻转: 世界 y 向上, 移动后 100..0mm 变成 -100..-200mm
    assert dlg.zones == [[500, -200, 1500, -100]]


def test_loop_page_prefetches_map_after_connect(qapp, monkeypatch):
    """连接扫地机后就在后台读地图, 点“选择清扫区域”直接命中缓存(用户 2026-11-28)。"""
    import time
    from PySide6.QtCore import QObject, Signal
    import gui.area_cell as area_cell
    import gui.loop_clean_page as L

    monkeypatch.delenv("PYTEST_CURRENT_TEST", raising=False)

    class Dev(QObject):
        connect_finished = Signal(bool, str, str)

    monkeypatch.setattr(area_cell, "fetch_map_isolated",
                        lambda ip, **kw: {"ip": ip, "loaded": True})
    dev = Dev()
    p = L.LoopCleanPage(device=dev)
    dev.connect_finished.emit(True, "192.168.10.9", "")
    assert p._map_thread is not None
    end = time.time() + 5
    while time.time() < end:
        qapp.processEvents()
        if "192.168.10.9" in p._map_cache:
            break
        time.sleep(0.02)
    assert p._map_cache["192.168.10.9"][1]["loaded"] is True
    # 已有缓存时不会重复起线程
    p._prefetch_map("192.168.10.9")
    assert "192.168.10.9" in p._map_cache


def test_selector_dialog_preloads_existing_selection(qapp):
    """重新打开地图时带回这一行已选的房间/区域, 不用重选(用户 2026-11-28)。"""
    from gui.map_picker import MapSelectorDialog

    data = parse_map_files(bytes([127] * 12), json.dumps(META).encode(), b"")
    rooms = MapSelectorDialog(data, mode="rooms", rooms=[2, 3])
    assert rooms.rooms == [2, 3]
    assert "房间2" in rooms.info.text() and "房间3" in rooms.info.text()
    zones = MapSelectorDialog(data, mode="zones",
                              zones=[[0, 0, 1500, 1500]])
    assert zones.zones == [[0, 0, 1500, 1500]]
    assert "区域1" in zones.info.text()


def test_selector_dialog_point_mode(qapp):
    """定点模式: 只点选一个位置, 可带回上次的定点(用户 2026-11-28)。"""
    from gui.map_picker import MapSelectorDialog

    data = parse_map_files(bytes([127] * 12), json.dumps(META).encode(), b"")
    dlg = MapSelectorDialog(data, mode="point", point=[500, -200])
    assert dlg.mode == "point" and not dlg.mode_combo.isEnabled()
    assert dlg.point == [500, -200]
    assert "定点" in dlg.info.text()
    dlg._accept()                  # 已有定点 → 直接可确定
    assert dlg.result() == 1
    empty = MapSelectorDialog(data, mode="point")
    empty._accept()                # 没选点 → 不关闭
    assert empty.result() == 0


def test_selector_dialog_locks_mode_by_clean_type(qapp):
    """组合表选了选区/划区后, 地图弹窗只能做对应的操作(用户 2026-11-28)。"""
    from gui.map_picker import MapSelectorDialog

    data = parse_map_files(bytes([127] * 12), json.dumps(META).encode(), b"")
    rooms = MapSelectorDialog(data, mode="rooms")
    assert rooms.mode == "rooms" and not rooms.mode_combo.isEnabled()
    zones = MapSelectorDialog(data, mode="zones")
    assert zones.mode == "zones" and not zones.mode_combo.isEnabled()
    # 不指定时保持原来的可切换行为
    free = MapSelectorDialog(data)
    assert free.mode_combo.isEnabled()
    free.mode_combo.setCurrentIndex(free.mode_combo.findData("zones"))
    assert free.mode == "zones"


def test_zone_limit_is_ten_with_hint(qapp):
    """划区最多 10 个, 超出第 11 个只提示不添加(用户 2026-12-01)。"""
    from gui.map_picker import MapSelectorDialog

    data = parse_map_files(bytes([127] * 12), json.dumps(META).encode(), b"")
    dlg = MapSelectorDialog(data, mode="zones")
    for _ in range(10):
        assert dlg._add_zone([0, 0, 1000, 1000])
    assert len(dlg.zones) == 10
    assert dlg._add_zone([0, 0, 1000, 1000]) is False
    assert len(dlg.zones) == 10
    assert "最多" in dlg.info.text()


def test_zone_right_click_deletes_zone(qapp):
    """右键删除对应划区, 剩余区域重新编号(用户 2026-12-01)。"""
    from gui.map_picker import MapSelectorDialog

    data = parse_map_files(bytes([127] * 12), json.dumps(META).encode(), b"")
    dlg = MapSelectorDialog(data, mode="zones",
                            zones=[[0, 0, 500, 500], [1000, 0, 1500, 500]])
    dlg._render()
    assert len(dlg.zones) == 2 and len(dlg._zone_items) == 2
    dlg._delete_zone(dlg._zone_items[0])
    assert dlg.zones == [[1000, 0, 1500, 500]]
    assert len(dlg._zone_items) == 1


def test_render_resets_drag_state(qapp):
    """整张重画后交互状态必须清空: 拖拽/临时矩形引用的图元已被场景删除,
    不重置会 use-after-free(用户 2026-12-01 测划区上限/右键删除时闪退)。"""
    from PySide6.QtCore import QPointF
    from gui.map_picker import MapSelectorDialog

    data = parse_map_files(bytes([127] * 12), json.dumps(META).encode(), b"")
    dlg = MapSelectorDialog(data, mode="zones")
    dlg._origin = QPointF(1, 1)
    dlg._temp = dlg.scene.addRect(0, 0, 5, 5)
    dlg._drag = {"item": dlg._temp, "start": QPointF(0, 0), "pos": QPointF()}
    dlg._render()
    assert dlg._origin is None and dlg._temp is None and dlg._drag is None


def test_clear_then_confirm_accepts_empty(qapp, monkeypatch):
    """点「清空选择」后再按确定 = 接受空选择(用于把组合行的选区清掉)。"""
    from PySide6.QtWidgets import QDialog, QMessageBox
    from gui.map_picker import MapSelectorDialog

    data = parse_map_files(bytes([127] * 12), json.dumps(META).encode(), b"")
    dlg = MapSelectorDialog(data, mode="rooms", rooms=[2, 3])
    asked = []
    monkeypatch.setattr(
        QMessageBox, "question",
        staticmethod(lambda *a, **k: asked.append(1) or QMessageBox.No))
    dlg._clear()
    dlg._accept()
    assert asked == [], "用户明确清空过, 不应再问'要不要退出'"
    assert dlg.result() == QDialog.Accepted
    assert dlg.rooms == [] and dlg.zones == [] and dlg.point is None


def test_empty_confirm_without_change_asks_exit(qapp, monkeypatch):
    """没做任何修改就点确定: 先问要不要退出, 选否保持在弹窗里。"""
    from PySide6.QtWidgets import QDialog, QMessageBox
    from gui.map_picker import MapSelectorDialog

    data = parse_map_files(bytes([127] * 12), json.dumps(META).encode(), b"")
    dlg = MapSelectorDialog(data, mode="zones")
    monkeypatch.setattr(
        QMessageBox, "question", staticmethod(lambda *a, **k: QMessageBox.No))
    dlg._accept()
    assert dlg.result() != QDialog.Accepted


def test_zone_min_size_is_one_meter(qapp):
    """单个划区不能小于 1×1 m, 太小只提示不添加(用户 2026-12-01)。"""
    from gui.map_picker import MapSelectorDialog

    data = parse_map_files(bytes([127] * 12), json.dumps(META).encode(), b"")
    dlg = MapSelectorDialog(data, mode="zones")
    assert dlg._add_zone([0, 0, 999, 1000]) is False
    assert dlg.zones == []
    assert "不能小于" in dlg.info.text()
    assert dlg._add_zone([0, 0, 1000, 1000]) is True


def test_rooms_display_sorted_by_id(qapp):
    """组合里的房间名按 ID 升序显示, 与点选顺序无关(用户 2026-12-01)。"""
    from gui.area_cell import rooms_text

    assert rooms_text([3, 1, 2]) == "房间1 房间2 房间3"
    assert rooms_text("房间5 房间2") == "房间2 房间5"


def test_fetch_map_isolated_reuses_until_token_changes(monkeypatch):
    """地图 token 不变就复用缓存; token 变了才重新下载整包地图."""
    import core.apos.map_data as md

    md.invalidate_shared_map()
    calls = []
    monkeypatch.setattr(
        md, "fetch_map",
        lambda ip, stream=None: calls.append(1) or {"v": len(calls)})
    token = ["m1"]
    monkeypatch.setattr(md, "_map_token", lambda st: tuple(token))

    class St:
        running = True

    try:
        a = md.fetch_map_isolated("1.2.3.4", stream=St(), ttl=0)
        b = md.fetch_map_isolated("1.2.3.4", stream=St(), ttl=0)
        assert a is b
        assert len(calls) == 1          # ttl 已过期但 token 没变, 不重读
        token[0] = "m2"
        c = md.fetch_map_isolated("1.2.3.4", stream=St(), ttl=0)
        assert c != a
        assert len(calls) == 2          # token 变化才重读
    finally:
        md.invalidate_shared_map()


def test_invalidate_shared_map_does_not_block_when_fetch_holds_lock():
    """★ 切 IP 时地图读取可能正持锁(SSH 可卡几十秒); 失效必须非阻塞,
    否则 UI 线程卡死 —— 用户 2026-12-11 反馈的快速切 IP 无响应。"""
    import threading
    import time
    import core.apos.map_data as md

    held = threading.Event()
    release = threading.Event()

    def holder():
        with md._MAP_IO_LOCK:      # 模拟正在读地图
            held.set()
            release.wait(3)

    t = threading.Thread(target=holder)
    t.start()
    try:
        assert held.wait(1)
        t0 = time.time()
        md.invalidate_shared_map("1.2.3.4")
        assert time.time() - t0 < 0.1, "invalidate 不能在 UI 线程等锁"
        assert "1.2.3.4" in md._PENDING_INVALIDATE
    finally:
        release.set()
        t.join(2)
        md._PENDING_INVALIDATE.clear()


def test_read_active_map_without_map_raises_no_map():
    """设备没有地图是正常状态, 不能当成读取失败(用户 2026-12-07)."""
    import core.apos.map_data as md

    class St:
        def call_service(self, path, payload=None, timeout_ms=8000):
            return {"data": {"Mapinfo": {}}}

        def read_file_bytes(self, path, timeout_ms=0):
            return b""

    with pytest.raises(md.NoMapError) as ei:
        md.read_active_map(St())
    assert str(ei.value) == md.NO_MAP_MESSAGE


def test_fetch_map_does_not_fallback_to_ssh_when_no_map(monkeypatch):
    """无地图时不要回退 SSH/反复报读取失败."""
    import core.apos.map_data as md
    calls = []

    def apos(*_a, **_k):
        raise md.NoMapError()

    def ssh(*_a, **_k):
        calls.append("ssh")
        return {"via": "ssh"}

    monkeypatch.setattr(md, "_fetch_map_apos", apos)
    monkeypatch.setattr(md, "_fetch_map_ssh", ssh)
    with pytest.raises(md.NoMapError):
        md.fetch_map("1.2.3.4")
    assert calls == []


def test_map_error_text_distinguishes_no_map():
    from gui.area_cell import map_error_text
    title, text = map_error_text("当前设备无地图")
    assert title == "当前设备无地图"
    assert "没有可用地图" in text
    title2, _ = map_error_text("SSH 连接失败")
    assert title2 == "读取地图失败"


def test_map_cache_reports_no_map_to_waiter():
    import gui.area_cell as ac

    class P(ac.MapCacheMixin):
        def __init__(self):
            self._init_map_cache()

        def _ip(self):
            return "1.2.3.4"

    p = P()
    got = []
    p._map_waiters["1.2.3.4"] = [(lambda _d: None, got.append)]
    p._on_map_fetched("1.2.3.4", None, "no_map")
    assert got == ["当前设备无地图"]


def test_connect_tries_all_three_ssh_passwords(monkeypatch):
    """三种 root 密码依次尝试, 全失败才算连接不上(用户 2026-12-07)."""
    import paramiko
    import core.apos.map_data as md
    tried = []

    class FakeClient:
        def set_missing_host_key_policy(self, *_a):
            pass

        def connect(self, ip, username=None, password=None, **_k):
            tried.append(password)
            if password != "":
                raise RuntimeError("auth failed")

        def get_transport(self):
            return self

        def set_keepalive(self, *_a):
            pass

    monkeypatch.setattr(paramiko, "SSHClient", FakeClient)
    c, err = md._connect("1.2.3.4", 1)
    assert c is not None and err is None
    assert tried == ["inmotion123", "autopack1688", ""]


def test_connect_reports_failure_only_after_all_passwords(monkeypatch):
    import paramiko
    import core.apos.map_data as md
    tried = []

    class FakeClient:
        def set_missing_host_key_policy(self, *_a):
            pass

        def connect(self, ip, username=None, password=None, **_k):
            tried.append(password)
            raise RuntimeError("auth failed")

    monkeypatch.setattr(paramiko, "SSHClient", FakeClient)
    c, err = md._connect("1.2.3.4", 1)
    assert c is None and isinstance(err, RuntimeError)
    assert tried == ["inmotion123", "autopack1688", ""]


def test_connect_retries_banner_error_once(monkeypatch):
    """dropbear banner 被 reset 时, 不要换密码狂试, 退避后整体重试一次."""
    import paramiko
    from core.apos import map_data
    calls = []

    class FakeClient:
        def __init__(self):
            calls.append(1)

        def set_missing_host_key_policy(self, *_a, **_k):
            pass

        def connect(self, *_a, **_k):
            if len(calls) == 1:
                raise paramiko.ssh_exception.SSHException(
                    "Error reading SSH protocol banner")

        def get_transport(self):
            return None

        def close(self):
            pass

    monkeypatch.setattr(paramiko, "SSHClient", FakeClient)
    client, err = map_data._connect("1.2.3.4", 1)
    assert client is not None and err is None
    assert len(calls) == 2
