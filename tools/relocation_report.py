# -*- coding: utf-8 -*-
"""重定位测试 Excel 报告生成器（版式与自动化/续航/循环清扫报告一致：
第一页「汇总」+ 第二页「点位明细」）。

用法:
  python tools/relocation_report.py <result.json> [--out x.xlsx]
"""
import argparse
import json
import os
import sys
import time

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BASE)

from openpyxl import Workbook  # noqa: E402
from openpyxl.worksheet.hyperlink import Hyperlink  # noqa: E402

from core.apos.charger_zone import bolt_polygon  # noqa: E402
from core.excel_report import ExcelReport as ER  # noqa: E402
from core.relocation import reloc_stats  # noqa: E402
from tools.report_common import (autofit as _autofit,  # noqa: E402
                                 border_row, header, kv, put, section,
                                 text_units as _text_units)

RESULT_FILL = {"成功": "C6EFCE", "失败": "FFC7CE", "跳过": "FFEB9C",
               "区域不可达": "DDEBF7"}
#: 点位图标记颜色(与重定位页一致)
RESULT_COLOR = {"成功": (22, 163, 74), "失败": (220, 38, 38),
                "跳过": (217, 119, 6), "区域不可达": (29, 78, 216)}
#: 房间分区配色(与地图选择弹窗 map_picker.ROOM_COLORS 一致)
ROOM_COLORS = [
    (231, 76, 60), (52, 152, 219), (46, 204, 113), (241, 196, 15),
    (155, 89, 182), (26, 188, 156), (230, 126, 34), (52, 73, 94),
]
SEG_SKIP = (0, 15, 255)            # 分割图里的非房间值
FORBID_COLOR = (220, 38, 38)
CHARGER_COLOR = (13, 148, 136)     # 充电桩: 与成功点绿色区分
CHARGER_CLEAR_MM = 300             # 选点时排除充电桩周围 30cm
DETAIL_COLS = 10
SUMMARY_COLS = 10


def _charger_xy(map_obj):
    """充电桩坐标(米/毫米自适应) -> 毫米; 没有返回 None."""
    cp = (map_obj or {}).get("charger_pose")
    try:
        if isinstance(cp, (list, tuple)) and len(cp) >= 2:
            return float(cp[0]) * 1000.0, float(cp[1]) * 1000.0
        if isinstance(cp, dict):
            x = cp.get("x", cp.get("X"))
            y = cp.get("y", cp.get("Y"))
            if x is not None and y is not None:
                return float(x) * 1000.0, float(y) * 1000.0
    except (TypeError, ValueError):
        pass
    return None


def _load_map_snapshot(path):
    """读 run_relocation_test 存下的 map.json(地图快照)。"""
    import base64
    import zlib
    try:
        with open(path, encoding="utf-8") as f:
            obj = json.load(f)
        grid = zlib.decompress(base64.b64decode(obj.get("grid") or ""))
        if not grid:
            return None
        obj["grid_bytes"] = grid
        seg = obj.get("segment")
        if seg:
            obj["segment_bytes"] = zlib.decompress(base64.b64decode(seg))
        return obj
    except Exception:
        return None


def _map_font(size):
    from PIL import ImageFont
    for name in ("C:/Windows/Fonts/msyh.ttc",
                 "C:/Windows/Fonts/msyhbd.ttc",
                 "C:/Windows/Fonts/simhei.ttf"):
        try:
            return ImageFont.truetype(name, size)
        except Exception:
            continue
    return ImageFont.load_default()


def render_map_png(map_obj, points, out):
    """完整地图(含房间分区/禁区) + 目标点序号标记(颜色=结果)。

    图例: 各结果数量 + 禁区; 返回写出路径或 None。
    """
    from PIL import Image, ImageDraw
    w = int(map_obj.get("width") or 0)
    h = int(map_obj.get("height") or 0)
    res = float(map_obj.get("resolution") or 0.05)
    x0 = float(map_obj.get("x_min") or 0)
    y0 = float(map_obj.get("y_min") or 0)
    grid = map_obj.get("grid_bytes") or b""
    if not w or not h or len(grid) < w * h:
        return None
    base = Image.new("RGBA", (w, h), (12, 14, 18, 255))
    px = base.load()
    for row in range(h):
        off = row * w
        image_y = h - 1 - row          # 世界 y 向上, 图像 y 向下
        for col in range(w):
            v = grid[off + col]
            if v == 127:
                r, g, b = 32, 36, 44
            elif v == 0:
                r, g, b = 12, 14, 18
            else:
                g = 150 + (v % 5) * 18
                r, b = g, g - 14
                g -= 6
            px[col, image_y] = (r, g, b, 255)
    # 房间分区: 分割图按房间 id 上色(半透明), 与地图选择弹窗一致
    seg = map_obj.get("segment_bytes") or b""
    sm = map_obj.get("segment_meta") or {}
    if seg and sm:
        sw = int(sm.get("width") or 0)
        sh = int(sm.get("height") or 0)
        sres = float(sm.get("resolution") or res)
        sx0 = float(sm.get("x_min") or 0)
        sy0 = float(sm.get("y_min") or 0)
        if sw and sh and len(seg) >= sw * sh:
            ov = Image.new("RGBA", (w, h), (0, 0, 0, 0))
            op = ov.load()
            for sy in range(sh):
                row = int((sy0 + (sy + 0.5) * sres - y0) / res)
                if row < 0 or row >= h:
                    continue
                iy = h - 1 - row
                off = sy * sw
                for sx in range(sw):
                    v = seg[off + sx]
                    if v in SEG_SKIP:
                        continue
                    col = int((sx0 + (sx + 0.5) * sres - x0) / res)
                    if col < 0 or col >= w:
                        continue
                    r, g, b = ROOM_COLORS[(v - 1) % len(ROOM_COLORS)]
                    op[col, iy] = (r, g, b, 90)
            base = Image.alpha_composite(base, ov)
    # ★ 高分辨率渲染(≈2400px 宽), Excel 里按 ~1000px 显示:
    #   2 倍超采样, 地图/点位标记/文字在高分屏和缩放显示下都清晰
    scale = max(2, min(8, int(round(2400.0 / max(w, 1)))))
    img = base.resize((w * scale, h * scale), Image.NEAREST)
    pad_top = max(30, int(scale * 7))
    legend_h = max(40, int(scale * 8))
    canvas = Image.new("RGBA",
                       (img.width, img.height + pad_top + legend_h),
                       (245, 246, 248, 255))
    canvas.alpha_composite(img, (0, pad_top))

    def w2p(x_mm, y_mm):
        return (((float(x_mm) / 1000.0 - x0) / res) * scale,
                ((h - 1 - (float(y_mm) / 1000.0 - y0) / res) * scale
                 + pad_top))

    # 禁区多边形: 红色半透明填充 + 红边
    forbids = map_obj.get("forbid_areas") or []
    if forbids:
        fo = Image.new("RGBA", canvas.size, (0, 0, 0, 0))
        fd = ImageDraw.Draw(fo)
        for area in forbids:
            vs = [v for v in (area.get("vertexs") or []) if len(v) >= 2]
            if len(vs) < 3:
                continue
            pts = [w2p(v[0], v[1]) for v in vs]
            fd.polygon(pts, fill=FORBID_COLOR + (80,))
            fd.line(pts + [pts[0]], fill=FORBID_COLOR + (255,),
                    width=max(2, int(scale * 0.7)), joint="curve")
        canvas = Image.alpha_composite(canvas, fo)

    # 充电桩禁区(矩形底座 + 前部梯形, 与 AP 一致): 半透明填充 + 边框
    zone = map_obj.get("charger_zone") or []
    if len(zone) >= 3:
        zl = Image.new("RGBA", canvas.size, (0, 0, 0, 0))
        zd = ImageDraw.Draw(zl)
        pts = [w2p(p[0], p[1]) for p in zone]
        zd.polygon(pts, fill=CHARGER_COLOR + (70,))
        zd.line(pts + [pts[0]], fill=CHARGER_COLOR + (255,),
                width=max(2, int(scale * 0.7)), joint="curve")
        canvas = Image.alpha_composite(canvas, zl)
    draw = ImageDraw.Draw(canvas)
    charger = _charger_xy(map_obj)
    if charger:
        cx, cy = w2p(charger[0], charger[1])
        r = max(9, int(scale * 3))
        draw.ellipse([cx - r, cy - r, cx + r, cy + r],
                     fill=CHARGER_COLOR, outline=(255, 255, 255), width=2)
        # 白色闪电标志(与页面图标一致)
        draw.polygon(bolt_polygon(cx, cy, r * 0.95), fill=(255, 255, 255))
    draw.text((12, max(6, int(scale * 1.2))),
              "地图点位图  mapID %s  %dx%d  %.2fm/格"
              % (map_obj.get("map_id") or "—", w, h, res),
              font=_map_font(max(18, int(scale * 5))), fill=(31, 41, 55))
    radius = max(10, int(scale * 4))
    num_font = _map_font(max(12, int(scale * 4)))
    counts = {}
    for p in points:
        try:
            cx, cy = w2p(p.get("x"), p.get("y"))
        except (TypeError, ValueError):
            continue
        color = RESULT_COLOR.get(p.get("result"), (148, 163, 184))
        counts[p.get("result")] = counts.get(p.get("result"), 0) + 1
        draw.ellipse([cx - radius, cy - radius, cx + radius, cy + radius],
                     fill=color, outline=(255, 255, 255), width=2)
        text = str(p.get("index", ""))
        bbox = draw.textbbox((0, 0), text, font=num_font)
        tw, th = bbox[2] - bbox[0], bbox[3] - bbox[1]
        draw.text((cx - tw / 2.0 - bbox[0], cy - th / 2.0 - bbox[1]),
                  text, font=num_font, fill=(255, 255, 255))
    lf = _map_font(max(14, int(scale * 4)))
    sw = max(12, int(scale * 3))          # 图例色块大小
    lx = 12
    ly = canvas.height - legend_h + 10
    for label in ("成功", "失败", "跳过", "区域不可达"):
        if label not in counts:
            continue
        color = RESULT_COLOR.get(label, (148, 163, 184))
        draw.ellipse([lx, ly + 2, lx + sw, ly + 2 + sw], fill=color,
                     outline=(90, 90, 90))
        text = "%s %d" % (label, counts[label])
        draw.text((lx + sw + 5, ly), text, font=lf, fill=(31, 41, 55))
        bbox = draw.textbbox((0, 0), text, font=lf)
        lx += sw + 5 + (bbox[2] - bbox[0]) + 24
    if forbids:
        draw.rectangle([lx, ly + 2, lx + sw, ly + 2 + sw],
                       fill=FORBID_COLOR + (80,),
                       outline=FORBID_COLOR + (255,))
        text = "禁区"
        draw.text((lx + sw + 5, ly), text, font=lf, fill=(31, 41, 55))
        bbox = draw.textbbox((0, 0), text, font=lf)
        lx += sw + 5 + (bbox[2] - bbox[0]) + 24
    if zone:
        draw.rectangle([lx, ly + 2, lx + sw, ly + 2 + sw],
                       fill=CHARGER_COLOR + (55,),
                       outline=CHARGER_COLOR)
        text = "充电桩禁区"
        draw.text((lx + sw + 5, ly), text, font=lf, fill=(31, 41, 55))
    canvas.convert("RGB").save(out)
    return out


def _embed_map(ws, base_dir, points):
    """把「地图 + 点位标记」插到点位明细表下方(没有地图快照时跳过)。"""
    snap = _load_map_snapshot(os.path.join(base_dir, "map.json"))
    if not snap:
        return ""
    png = os.path.join(base_dir, "重定位点位图.png")
    try:
        if not render_map_png(snap, points, png):
            return ""
        from openpyxl.drawing.image import Image as XLImage
        img = XLImage(png)
        # 高分辨率图按 ~1000px 显示(超采样), 屏幕/打印都清晰
        native_w, native_h = img.width, img.height
        disp_w = min(1000, native_w)
        img.width = disp_w
        img.height = int(round(native_h * disp_w / float(native_w)))
        # 数据表最后一行为 2+len(points), 再空一行放图(用户 2026-12-04)
        anchor_row = 2 + len(points or []) + 2
        ws.add_image(img, "A%d" % anchor_row)
        return png
    except Exception:
        return ""


def _pct(v):
    return "%.1f%%" % (float(v or 0) * 100)


def _dur(v):
    return ("%.1f 秒" % float(v)) if v is not None else "—"


def _summary_line(result):
    return ("全部点位: %s   通过: %s   失败: %s   跳过: %s   通过率: %s"
            % (result.get("points_total", result.get("count", 0)),
               result.get("passed", 0), result.get("failed", 0),
               result.get("skipped", 0),
               _pct(result.get("pass_rate"))))


def build_report(result, path=None):
    """result: run_relocation_test 的结果 dict。返回写出路径。

    「汇总」页：测试条件 + 一行测试结果（点一下测试项目跳到点位明细）；
    「点位明细」页：逐点结果 + 底部汇总 + 判定说明。
    """
    wb = Workbook()

    # ── 汇总 ──
    ws = wb.active
    ws.title = "汇总"
    for col, width in zip("ABCDEFGHIJ",
                          (6, 20, 22, 10, 8, 8, 8, 8, 10, 20)):
        ws.column_dimensions[col].width = width
    ws.merge_cells(start_row=1, start_column=1, end_row=1,
                   end_column=SUMMARY_COLS)
    put(ws, 1, 1, "重定位测试报告", align="center", size=16, border=False)
    ws.cell(row=1, column=1).font = ER.TITLE_FONT
    ws.row_dimensions[1].height = 40
    ws.merge_cells(start_row=2, start_column=1, end_row=2,
                   end_column=SUMMARY_COLS)
    put(ws, 2, 1, "生成时间：%s" % time.strftime("%Y-%m-%d %H:%M:%S"),
        color="808080", align="center", size=9, border=False)
    ws.merge_cells(start_row=3, start_column=1, end_row=3,
                   end_column=SUMMARY_COLS)
    put(ws, 3, 1,
        "测试项目: %s     设备 SN: %s     固件版本: %s"
        % (result.get("project") or "重定位测试",
           result.get("sn") or "—", result.get("firmware") or "—"),
        color="1F4E79", align="center", size=10, border=False,
        merge_to=SUMMARY_COLS)

    r = 5
    r = section(ws, r, "一、测试汇总", SUMMARY_COLS)
    r = header(ws, r, ["序号", "测试项目", "测试条件", "结果", "点位数",
                       "通过", "失败", "跳过", "通过率", "结束时间"])
    ws.row_dimensions[r - 1].height = 26
    # ★ 提前停止(用户停止/致命故障)的测试没有跑完, 即使失败数为 0 也不能判 PASS
    ok = (bool(result.get("completed", True))
          and int(result.get("failed") or 0) == 0)
    put(ws, r, 1, 1, align="center")
    cell = put(ws, r, 2, "重定位测试", align="center")
    cell.hyperlink = Hyperlink(
        ref=cell.coordinate, location="'点位明细'!A1")
    cell.font = ER.LINK_FONT
    cond = "%s 个点位" % (result.get("points_total")
                          or result.get("count") or "")
    if result.get("clean_mode"):
        cond += " · %s" % result.get("clean_mode")
    put(ws, r, 3, cond, align="center")
    put(ws, r, 4, "PASS" if ok else "FAIL", bold=True, align="center",
        fill="C6EFCE" if ok else "FFC7CE",
        color="006100" if ok else "9C0006")
    put(ws, r, 5, result.get("points_total", result.get("count", "")),
        align="center")
    put(ws, r, 6, result.get("passed", 0), align="center")
    put(ws, r, 7, result.get("failed", 0), align="center")
    put(ws, r, 8, result.get("skipped", 0), align="center")
    put(ws, r, 9, _pct(result.get("pass_rate")), align="center")
    put(ws, r, 10, result.get("end_time", ""), align="center")
    border_row(ws, r, SUMMARY_COLS)
    r += 2
    put(ws, r, 1, _summary_line(result), bold=True, size=11,
        merge_to=SUMMARY_COLS)
    r += 2

    # 定位统计: 成功率 + 最长/最短/平均定位用时(只统计成功点)
    st = reloc_stats(result)
    r = section(ws, r, "二、定位统计", SUMMARY_COLS)
    r = kv(ws, r, "定位成功率",
           "%.1f%%" % (st["success_rate"] * 100), SUMMARY_COLS)
    r = kv(ws, r, "最长定位用时", _dur(st["max_s"]), SUMMARY_COLS)
    r = kv(ws, r, "最短定位用时", _dur(st["min_s"]), SUMMARY_COLS)
    r = kv(ws, r, "平均定位用时", _dur(st["avg_s"]), SUMMARY_COLS)
    # 列宽按内容自适应(避免「最长定位用时」等被遮住)
    _autofit(ws, "ABCDEFGHIJ")

    # ── 点位明细 ──
    ws2 = wb.create_sheet("点位明细")
    for col, width in zip("ABCDEFGHIJ",
                          (6, 18, 14, 14, 12, 14, 10, 10, 12, 30)):
        ws2.column_dimensions[col].width = width
    r = 1
    r = header(ws2, r, ["序号", "目标坐标(mm)", "开始时间", "结束时间",
                        "定位耗时", "定位方式", "定位结果", "匹配率",
                        "目标点偏移量", "失败原因"])
    ws2.row_dimensions[1].height = 22
    for p in result.get("points") or []:
        put(ws2, r, 1, p.get("index"), align="center")
        put(ws2, r, 2, "(%s, %s)" % (p.get("x"), p.get("y")), align="center")
        put(ws2, r, 3, p.get("start_time", ""), align="center")
        put(ws2, r, 4, p.get("end_time", ""), align="center")
        put(ws2, r, 5, ("%.1f s" % p["elapsed"])
            if p.get("elapsed") is not None else "—", align="center")
        put(ws2, r, 6, p.get("method", ""), align="center")
        fill = RESULT_FILL.get(p.get("result", ""))
        put(ws2, r, 7, p.get("result", ""), align="center", fill=fill,
            bold=bool(fill))
        put(ws2, r, 8, ("%.1f%%" % (p["match_pct"] * 100))
            if p.get("match_pct") is not None else "—", align="center")
        dev = ("%.2f m" % p["deviation"]
               if p.get("deviation") is not None else "—")
        put(ws2, r, 9, dev, align="center")
        put(ws2, r, 10, p.get("reason", ""), wrap=True)
        border_row(ws2, r, DETAIL_COLS)
        r += 1
    put(ws2, r, 1, "通过: %s   失败: %s   跳过: %s   通过率: %s"
        % (result.get("passed", 0), result.get("failed", 0),
           result.get("skipped", 0), _pct(result.get("pass_rate"))),
        bold=True, size=10, merge_to=DETAIL_COLS)
    _autofit(ws2, "ABCDEFGHIJ", max_w=60)
    # 失败原因换行时把行高撑开, 避免文字被截断
    w_reason = ws2.column_dimensions["J"].width or 30
    for row_idx in range(2, 2 + len(result.get("points") or [])):
        units = _text_units(ws2.cell(row=row_idx, column=10).value or "")
        lines = max(1, -(-units // max(1, int(w_reason) - 2)))
        if lines > 1:
            ws2.row_dimensions[row_idx].height = 15.0 * lines
    ws2.freeze_panes = "A2"

    path = path or os.path.join(os.getcwd(), "重定位测试报告.xlsx")
    # 明细页右侧附「地图 + 点位标记」(开测时存下的 map.json, 没有则跳过)
    _embed_map(ws2, os.path.dirname(os.path.abspath(path)),
               result.get("points") or [])
    wb.save(path)
    return path


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("result_json")
    ap.add_argument("--out", default=None)
    args = ap.parse_args()
    with open(args.result_json, encoding="utf-8") as f:
        result = json.load(f)
    out = build_report(result, args.out or os.path.join(
        os.path.dirname(os.path.abspath(args.result_json)),
        "重定位测试报告.xlsx"))
    print("SAVED", out)


if __name__ == "__main__":
    main()
