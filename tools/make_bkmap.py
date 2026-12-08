# -*- coding: utf-8 -*-
"""生成平直矩形房间的扫地机 .bkmap 合成地图。

格式来自 2026-12-07 逆向:
  · .bkmap = gzip tar
  · map_record.map = 原始栅格; map_record.json = 元数据
  · segment/path/carpet = MapData LZ4 层
  · gridmap = GridMap2D v3: 41 字节头 + 5 个 LZ4 block
    (ReadGirdMap 跳过第 1 块, 定位实际用后 4 块, 所以五层都要有墙)

用法:
  python tools/make_bkmap.py
  python tools/make_bkmap.py --out mymap.bkmap --width 3 --height 5
  python tools/make_bkmap.py --width 4 --height 6 --wall 0.25 \
      --base-x 0.2 --base-y 2.8 --map-id 1796615001
"""
import argparse
import io
import json
import pathlib
import struct
import tarfile
import time

import lz4.block

RES = 0.05
GRID_W = GRID_H = 400
GRID_X0 = GRID_Y0 = -10.0
PATH_W, PATH_H, PATH_X0, PATH_Y0 = 127, 159, -3.2, -3.1
CARPET_W = CARPET_H = 90
CARPET_X0 = CARPET_Y0 = -2.0


def _map_param(w, h, res, x0, y0, map_id):
    # MapData::Serialize: width,height,res,x_min,y_min,map_id,reserved
    return struct.pack("<IIfffII", w, h, res, x0, y0, map_id, 0)


def _lz4_layer(w, h, res, x0, y0, map_id, data):
    comp = lz4.block.compress(bytes(data), store_size=False)
    return (struct.pack("<I", 1)
            + _map_param(w, h, res, x0, y0, map_id)
            + struct.pack("<I", len(comp)) + comp)


def _room_cells(x0, x1, y0, y1, ox, oy, w, h, res):
    c0 = int(round((x0 - ox) / res))
    c1 = int(round((x1 - ox) / res))
    r0 = int(round((y0 - oy) / res))
    r1 = int(round((y1 - oy) / res))
    if c0 < 0 or r0 < 0 or c1 >= w or r1 >= h:
        raise ValueError("房间超出地图画布: (%s,%s)-(%s,%s)" % (x0, y0, x1, y1))
    return c0, c1, r0, r1


def _grid_block(room, canvas, res, default, wall, inside, wall_cells):
    c0, c1, r0, r1 = room
    w, h = canvas
    buf = bytearray([default]) * (w * h)
    for row in range(max(0, r0 - wall_cells), min(h, r1 + wall_cells + 1)):
        for col in range(max(0, c0 - wall_cells), min(w, c1 + wall_cells + 1)):
            if c0 <= col <= c1 and r0 <= row <= r1:
                buf[row * w + col] = inside
            else:
                buf[row * w + col] = wall
    return buf


def build(out, width=3.0, height=5.0, res=RES,
          x0=None, y0=None, base_x=None, base_y=None, base_phi=0.0,
          wall=0.20, map_id=None):
    """生成一份 .bkmap, 返回输出路径。"""
    res = float(res)
    width, height = float(width), float(height)
    wall = max(res, float(wall))
    if x0 is None:
        # 默认：基站距左墙 0.11m，房间从基站左侧展开
        base_x = -0.64 if base_x is None else float(base_x)
        x0 = base_x - 0.11
    x0 = float(x0)
    y0 = (float(base_y) - height / 2.0) if y0 is None and base_y is not None \
        else (-height / 2.0 if y0 is None else float(y0))
    x1, y1 = x0 + width, y0 + height
    base_x = (x0 + 0.11) if base_x is None else float(base_x)
    base_y = (y0 + height / 2.0) if base_y is None else float(base_y)
    base_phi = float(base_phi)
    map_id = int(map_id or time.time())

    rec_w = int(round(width / res))
    rec_h = int(round(height / res))
    wall_cells = max(1, int(round(wall / res)))

    members = {}
    # map_record: 1..126 自由, 0 障碍
    grid = bytearray(rec_w * rec_h)
    for row in range(rec_h):
        for col in range(rec_w):
            edge = row in (0, rec_h - 1) or col in (0, rec_w - 1)
            grid[row * rec_w + col] = 0 if edge else 1
    members["map_record.map"] = bytes(grid)
    members["map_record.json"] = json.dumps({
        "charger_phi": base_phi, "charger_pose": [base_x, base_y],
        "charger_reliale": True, "height": rec_h, "map_id": map_id,
        "path_size": 23, "resolution": res, "width": rec_w,
        "x_min": x0, "y_min": y0}).encode()
    members["charger_pose.json"] = json.dumps({
        "charger_phi": base_phi, "charger_pose": [base_x, base_y]}).encode()
    area = {"autoAreaId": map_id + 17,
            "autoAreaValue": [{"active": "normal", "id": 1,
                               "mode": "autolayer", "name": "",
                               "vertexs": [[0, 0], [0, 0], [0, 0], [0, 0]]}],
            "mapId": map_id}
    members["area_info.json"] = json.dumps(area).encode()
    members["area_user.json"] = json.dumps(area).encode()
    members["navmap_bound.json"] = json.dumps({
        "navmap_max_x": x1 + 0.9, "navmap_max_y": y1 + 2.35,
        "navmap_min_x": x0 - 2.45, "navmap_min_y": y0 - 0.6}).encode()

    room = _room_cells(x0, x1, y0, y1, GRID_X0, GRID_Y0,
                       GRID_W, GRID_H, res)
    b0 = _grid_block(room, (GRID_W, GRID_H), res, 127, 0, 254, wall_cells)
    b1 = _grid_block(room, (GRID_W, GRID_H), res, 0, 60, 50, wall_cells)
    b2 = _grid_block(room, (GRID_W, GRID_H), res, 0, 130, 127, wall_cells)
    b3 = _grid_block(room, (GRID_W, GRID_H), res, 255, 100, 255, wall_cells)
    b4 = _grid_block(room, (GRID_W, GRID_H), res, 0, 150, 0, wall_cells)
    head = bytearray()
    head += struct.pack("<I", 3)                 # version
    head += struct.pack("<Q", map_id)            # map id
    head += struct.pack("<fffff", res, 10.0, -10.0, 10.0, -10.0)
    head += struct.pack("<II", GRID_W, GRID_H)
    head += struct.pack("<B", 1)                 # protocol/flag
    for blk in (b0, b1, b2, b3, b4):
        comp = lz4.block.compress(bytes(blk), store_size=False)
        head += struct.pack("<I", len(comp)) + comp
    members["map.gridmap"] = bytes(head)

    seg = bytearray([255]) * (GRID_W * GRID_H)
    for row in range(room[2], room[3] + 1):
        for col in range(room[0], room[1] + 1):
            seg[row * GRID_W + col] = 1
    members["map.segmentmap"] = _lz4_layer(
        GRID_W, GRID_H, res, GRID_X0, GRID_Y0, map_id, seg)

    path_room = _room_cells(x0, x1, y0, y1, PATH_X0, PATH_Y0,
                            PATH_W, PATH_H, res)
    path = _grid_block(path_room, (PATH_W, PATH_H), res,
                       0, 50, 5, wall_cells)
    members["path_map"] = _lz4_layer(
        PATH_W, PATH_H, res, PATH_X0, PATH_Y0, map_id, path)

    members["map.carpetmap"] = _lz4_layer(
        CARPET_W, CARPET_H, res, CARPET_X0, CARPET_Y0, 0,
        bytearray([0]) * (CARPET_W * CARPET_H))
    members["path_record"] = struct.pack("<II", 0, 0)

    out = pathlib.Path(out)
    out.parent.mkdir(parents=True, exist_ok=True)
    with tarfile.open(out, "w:gz") as t:
        for name, data in members.items():
            ti = tarfile.TarInfo("./" + name)
            ti.size = len(data)
            ti.mode = 0o644
            t.addfile(ti, io.BytesIO(data))
    return out, map_id, (x0, y0, x1, y1), (base_x, base_y)


def main():
    ap = argparse.ArgumentParser(description="生成平直矩形房间 .bkmap")
    ap.add_argument("--out", default="recharge_map.bkmap")
    ap.add_argument("--map-id", type=int, default=0,
                    help="地图 ID; 0=用当前时间戳")
    ap.add_argument("--width", type=float, default=3.0)
    ap.add_argument("--height", type=float, default=5.0)
    ap.add_argument("--res", type=float, default=RES)
    ap.add_argument("--x0", type=float, default=None,
                    help="房间左下角 x; 默认按 base_x-0.11")
    ap.add_argument("--y0", type=float, default=None,
                    help="房间左下角 y; 默认以 base_y 居中")
    ap.add_argument("--base-x", type=float, default=None)
    ap.add_argument("--base-y", type=float, default=None)
    ap.add_argument("--base-phi", type=float, default=0.0)
    ap.add_argument("--wall", type=float, default=0.20,
                    help="墙厚(m), 默认 0.20")
    args = ap.parse_args()
    out, mid, room, base = build(
        args.out, args.width, args.height, args.res, args.x0, args.y0,
        args.base_x, args.base_y, args.base_phi, args.wall, args.map_id)
    print("map: %s" % out)
    print("map_id: %s" % mid)
    print("room: (%.2f, %.2f) - (%.2f, %.2f)" % room)
    print("base: (%.2f, %.2f, %.3f)" % (base[0], base[1], args.base_phi))
    print("size: %d bytes" % out.stat().st_size)


if __name__ == "__main__":
    main()
