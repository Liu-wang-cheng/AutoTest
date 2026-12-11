# -*- coding: utf-8 -*-
"""机器人地图读取: SSH 取 /userdata/run/record.tar.gz 并解析。

文件格式(2026-11-28 实测 10.21):
  map_record.map   原始栅格, width*height 字节, 5cm/格
  map_record.json  宽/高/分辨率/原点
  map.segmentmap   LZ4 压缩的房间分割图(头部 36B, 解压后 width*height 字节)
  area_info.json   已保存区域/禁区/地毯
"""
import json
import struct
import threading
import time

from core.logger import get_logger

log = get_logger()

#: 同一时刻只允许一条 SSH 地图读取。并发会话会把机器人 dropbear 卡死:
#: 实测残留 4 条客户端会话后, 新连接不再回 banner(APOS 仍正常), 关掉客户端
#: 几秒后立刻恢复(2026-11-29)。
_FETCH_LOCK = threading.Lock()

UNKNOWN = 127
SEG_UNKNOWN = 255
SEG_IGNORE = 15          # 分割图里的空白/边界标记

#: 设备当前没有可用地图(正常状态, 不是读取失败; 用户 2026-12-07)
NO_MAP_MESSAGE = "当前设备无地图"


class NoMapError(RuntimeError):
    """设备当前没有可用地图, 调用方应提示"当前设备无地图"而不是读取失败."""


def _extract_to(ssh, remote_dir):
    """在机器人 /tmp 解压 record.tar.gz, 返回远程目录。"""
    dst = "/tmp/autotest_map_view"
    cmd = ("rm -rf %s && mkdir -p %s && "
           "tar -xzf %s/record.tar.gz -C %s" % (dst, dst, remote_dir, dst))
    _i, out, err = ssh.exec_command(cmd, timeout=10)
    out.read()
    err.read()
    return dst


def _read(ssh, path):
    _i, out, _e = ssh.exec_command("cat %s" % path, timeout=10)
    return out.read()


def parse_map_files(raw_map, raw_meta, raw_area, raw_segment=b"",
                    raw_charger=b""):
    """解析地图字节, 返回 dict(纯函数, 便于单测)。"""
    meta = json.loads(raw_meta.decode("utf-8"))
    width = int(meta["width"])
    height = int(meta["height"])
    res = float(meta["resolution"])
    x_min = float(meta["x_min"])
    y_min = float(meta["y_min"])
    grid = raw_map[:width * height]
    segment = b""
    if raw_segment:
        try:
            import lz4.block
            # 头部: [4]version [4]width [4]height [4]res [4]x_min [4]y_min,
            # 数据从 36 字节开始(实测), 解压后正好 width*height
            _ver, seg_w, seg_h = struct.unpack("<III", raw_segment[:12])
            seg_res, seg_x, seg_y = struct.unpack("<fff", raw_segment[12:24])
            segment = lz4.block.decompress(
                raw_segment[36:], uncompressed_size=seg_w * seg_h)
            segment_meta = {"width": seg_w, "height": seg_h,
                            "resolution": seg_res,
                            "x_min": seg_x, "y_min": seg_y}
        except Exception as e:
            log.warning("[地图] 房间分割图解析失败(忽略): %s" % e)
            segment, segment_meta = b"", {}
    else:
        segment_meta = {}
    areas = {}
    if raw_area:
        try:
            areas = json.loads(raw_area.decode("utf-8"))
        except Exception:
            areas = {}
    charger = None
    charger_phi = None
    if raw_charger:
        try:
            _ch = json.loads(raw_charger.decode("utf-8"))
            charger = _ch.get("charger_pose")
            charger_phi = _ch.get("charger_phi")
        except Exception:
            charger = None
    return {"width": width, "height": height, "resolution": res,
            "x_min": x_min, "y_min": y_min, "grid": grid,
            "segment": segment, "segment_meta": segment_meta,
            "areas": areas, "meta": meta, "charger_pose": charger,
            "charger_phi": charger_phi}


def maps_info_path(st, mapid):
    """从 maps_info.json 取该 mapId 的注册 bkmap 路径。"""
    for item in maps_info(st).get("maps") or []:
        if str(item.get("mapId")) == str(mapid):
            return item.get("bkmapPath") or ""
    return ""


def maps_info(st):
    """读机器人已保存地图列表 maps_info.json。

    ★ 不能用 read_file(FileStrOp): 它只返回第一行("{"), 解析不出内容;
      用 read_file_bytes(FileByOffset) 读完整文件。
    """
    try:
        raw = st.read_file_bytes("/userdata/store/maps/maps_info.json",
                                 timeout_ms=5000, max_bytes=256 * 1024)
        data = json.loads((raw or b"").decode("utf-8", "replace"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}



def active_map_id(st):
    """当前正在使用的地图 ID(GetMapInfo); 与 record 包里的 mapId 不一定相同。

    ★ 定位失败时固件会切到"建图"的临时地图(实测 mapID=1, 400x400),
      必须用这个接口才能发现, record.tar.gz 可能还是旧图(2026-11-30)。
    ★ 2026-12-08 实测: 设备明明有地图(界面正常显示), 但 GetMapInfo 服务
      偶发返回空; 以前会直接判"设备无地图"。现在再从 maps_info.json /
      multi_map_info.json 里挑最新的一张兜底, 避免误报。
    """
    mid = str((map_info(st) or {}).get("mapID") or "")
    if mid:
        return mid
    return _active_map_id_from_info(st)


def active_map_id_raw(st):
    """只读 GetMapInfo 的 mapID, 不用地图清单兜底.

    ★ 控制流(判断"当前图是否就是要的图"、恢复/保存校验)必须用它:
      清单兜底给出的是"最近保存的图", 不代表机器人当前活动图; 拿它比较
      会误判已恢复/已保存, 从而跳过真正的加载或保存(2026-12-09 审核)。
    """
    return str((map_info(st) or {}).get("mapID") or "")


def _safe_int(value):
    """字段转 int 的容错转换(固件里 tag/updateTime 偶尔不是数字)."""
    try:
        return int(float(value or 0))
    except (TypeError, ValueError):
        return 0


def _active_map_id_from_info(st):
    """GetMapInfo 不可用时, 从地图清单文件里挑最新的 mapID。"""
    def _num(value):
        return _safe_int(value)

    def _newest(entries):
        best = ""
        best_key = None
        for e in entries:
            if not isinstance(e, dict):
                continue
            mid = str(e.get("mapId") or e.get("map_id") or "").strip()
            if not mid:
                continue
            key = (_num(e.get("tag")), _num(e.get("updateTime")),
                   _num(e.get("useTimes")))
            if best_key is None or key >= best_key:
                best, best_key = mid, key
        return best

    for path in ("/userdata/store/maps/maps_info.json",
                 "/userdata/store/maps/multi_map_info.json"):
        try:
            raw = st.read_file_bytes(path, timeout_ms=4000)
            data = json.loads(raw.decode("utf-8")) if raw else None
        except Exception:
            continue
        if not isinstance(data, dict):
            continue
        if isinstance(data.get("maps"), list):
            mid = _newest(data["maps"])
        else:
            mid = _newest(list(data.values()))
        if mid:
            log.info("[地图] GetMapInfo 为空, 用地图清单兜底 mapID=%s" % mid)
            return mid
    return ""


def get_map_id(st, map_data=None, retries=3):
    """读当前 mapID：优先取地图包里的 area_info.json/meta(无需服务)，再问服务。"""
    areas = (map_data or {}).get("areas") or {}
    meta = (map_data or {}).get("meta") or {}
    for src in (areas.get("mapId") if isinstance(areas, dict) else None,
                meta.get("map_id"), meta.get("mapID")):
        if src:
            return str(src)
    for _ in range(max(1, int(retries))):
        try:
            r = st.call_service("/MapData/GetMapInfo", {}, timeout_ms=8000)
        except Exception:
            r = {}
        data = (r or {}).get("data") or {}
        mi = data.get("Mapinfo") if isinstance(data, dict) else None
        if isinstance(mi, dict) and mi.get("mapID"):
            return str(mi["mapID"])
        time.sleep(1)
    return ""


def map_info(st):
    """读当前地图信息 Mapinfo dict。"""
    try:
        data = st.call_service("/MapData/GetMapInfo", {}, timeout_ms=8000)
    except Exception:
        return {}
    return ((data or {}).get("data") or {}).get("Mapinfo") or {}


def _saved_map_candidates(st):
    """地图清单里已保存的地图 [(mapID, bkmapPath)], 新的在前。

    ★ 2026-12-08 实测 10.123: GetMapInfo 返回的活动地图 1796719566 是
      400x400 的建图临时图, 没有对应 bkmap; 真正保存过的图在
      multi_map_info.json 里(1796713410)。活动图读不到时要能回退到它。
    """
    entries = []
    for path in ("/userdata/store/maps/multi_map_info.json",
                 "/userdata/store/maps/maps_info.json"):
        try:
            raw = st.read_file_bytes(path, timeout_ms=6000)
            data = json.loads(raw.decode("utf-8")) if raw else None
        except Exception:
            continue
        if not isinstance(data, dict):
            continue
        vals = data.get("maps") if isinstance(data.get("maps"), list) \
            else list(data.values())
        for e in vals:
            if not isinstance(e, dict):
                continue
            mid = str(e.get("mapId") or e.get("map_id") or "").strip()
            if not mid:
                continue
            entries.append((mid, str(e.get("bkmapPath") or ""),
                            _safe_int(e.get("tag")),
                            _safe_int(e.get("updateTime"))))
    entries.sort(key=lambda x: (x[2], x[3]), reverse=True)
    out, seen = [], set()
    for mid, bk, _tag, _upd in entries:
        if mid in seen:
            continue
        seen.add(mid)
        out.append((mid, bk or "/userdata/store/maps/%s.bkmap" % mid))
    return out


def read_active_map(st, log=None, need_pack_info=True, require_mapid=True):
    """读机器人当前活动地图(优先活动地图 bkmap, 回退 record 包)。

    返回 (map_data, mapid, bkmap, can_pack):
      - map_data: 解析后的地图 dict(含栅格/房间分割图/禁区);
      - mapid:    地图 ID;
      - bkmap:    该地图注册的 bkmap 路径(测试中重载地图用);
      - can_pack: record 包与活动地图一致时可用 SSH 补全分割图。

    ★ 重建地图后 `/userdata/run/record.tar.gz` 可能仍是旧图(实测 2026-11-30),
      必须优先用活动地图的 bkmap, 不能拿 record 包当原图。
    ★ 读取效率(用户 2026-12-01): 先读活动地图 bkmap, 读到了就不再读
      record 包(几百 KB、二十多个分块); need_pack_info=False(只看地图预览)
      时完全跳过 record 包读取。只有拿不到活动地图时才回退 record 包。
    """
    active_id = active_map_id(st)
    map_data = None
    bkmap = ""
    mapid = ""
    if active_id:
        candidates = []
        p = maps_info_path(st, active_id)
        if p:
            candidates.append(p)
        candidates.append("/userdata/store/maps/%s.bkmap" % active_id)
        candidates.append("/userdata/store/maps/%s/map/%s.bkmap"
                          % (active_id, active_id))
        best = None
        for cand in candidates:
            try:
                raw_bk = st.read_file_bytes(cand, timeout_ms=10000)
            except Exception:
                continue
            try:
                md_bk = parse_map_tar(raw_bk or b"")
            except Exception:
                # 该路径的包不完整/格式不同, 换下一个候选
                continue
            if not (md_bk.get("width") and md_bk.get("segment")):
                continue
            has_forbid = bool((md_bk.get("areas") or {}).get(
                "forbidAreaValue"))
            if best is None:
                best = (md_bk, cand)
            if has_forbid:
                # 优先带禁区的完整面积数据, 否则采样可能落到禁区里
                best = (md_bk, cand)
                break
        if best is not None:
            map_data, bkmap = best
            mapid = active_id
            if log:
                log("[准备] 使用活动地图 %s 的 bkmap(%sx%s, 禁区%s)"
                    % (mapid, map_data.get("width"), map_data.get("height"),
                       "有" if (map_data.get("areas") or {}).get(
                           "forbidAreaValue") else "无"))
    if map_data is None:
        # 活动地图没保存(典型: 还在建图的临时图, mapID 400x400 但没有 bkmap)
        # 或 GetMapInfo 为空: 用清单里最近保存过的一张地图兜底。
        for saved_id, saved_bk in _saved_map_candidates(st):
            if str(saved_id) == str(active_id):
                continue
            try:
                raw_bk = st.read_file_bytes(saved_bk, timeout_ms=10000)
                md_bk = parse_map_tar(raw_bk or b"")
            except Exception:
                continue
            if not (md_bk.get("width") and md_bk.get("segment")):
                continue
            map_data, mapid, bkmap = md_bk, saved_id, saved_bk
            if log:
                log("[准备] 活动地图 %s 没有可用 bkmap, 使用最近保存地图 %s"
                    % (active_id or "?", saved_id))
            break
    record_md = {}
    record_id = ""
    if map_data is None or need_pack_info:
        raw = st.read_file_bytes(MAP_TAR_PATH, timeout_ms=8000)
        if raw:
            try:
                record_md = parse_map_tar(raw)
                record_id = get_map_id(st, record_md)
            except Exception:
                # record 包可能是不完整的旧包/新格式包; 活动地图 bkmap 优先
                record_md = {}
                record_id = ""
    can_pack = False
    if map_data is None:
        if not record_md.get("width"):
            if str(active_id or "").strip() in ("", "0"):
                # 活动 mapID 为空/0 且 record 里也没有地图: 设备本来就没地图
                raise NoMapError(NO_MAP_MESSAGE)
            raise RuntimeError(
                "无法解析当前地图: record 包不完整且活动地图 bkmap 读取失败")
        map_data = record_md
        mapid = record_id
        bkmap = "/userdata/store/maps/%s/map/%s.bkmap" % (mapid, mapid)
        can_pack = True
    else:
        # record 包与活动地图一致时才允许 SSH 补充打包
        can_pack = bool(record_id) and str(record_id) == str(mapid)
    if not mapid and require_mapid:
        raise RuntimeError("读取当前地图 mapID 失败，无法重载地图")
    # 充电桩禁区是地图显示的一部分: 统一在这里算好(用户 2026-12-04)
    _attach_charger_zone(map_data, st)
    return map_data, mapid, bkmap, can_pack


def _attach_charger_zone(map_data, st=None, ip=""):
    """给地图补 charger_zone(页面/报告共用); 失败不影响读图."""
    try:
        from core.apos.charger_zone import attach_charger_zone
        attach_charger_zone(map_data, st=st, ip=ip)
    except Exception:
        pass



def _connect(ip, timeout):
    """按厂商密码表逐个尝试 SSH, 返回 (client, last_error)。

    ★ banner 阶段被 reset 多半是 dropbear 未认证会话占满/负载高, 换密码没用;
      这里对这类错误整体退避重试一次(用户 2026-12-09)。
    """
    import paramiko
    import time
    from core.apos import voice_package as vp

    last = None
    for attempt in range(2):
        banner_failed = False
        for pwd in vp.SSH_PASSWORDS:
            c = None
            try:
                c = paramiko.SSHClient()
                c.set_missing_host_key_policy(paramiko.AutoAddPolicy())
                c.connect(ip, username=vp.SSH_USER, password=pwd,
                          timeout=timeout, banner_timeout=timeout,
                          auth_timeout=timeout, look_for_keys=False,
                          allow_agent=False)
                try:
                    c.get_transport().set_keepalive(10)
                except Exception:
                    pass
                return c, None
            except Exception as e:
                # ★ 失败也必须销毁 client/transport: 否则密码错误/banner
                #   失败会在本机和机器人侧留下半开会话, 攒几次后 dropbear
                #   不再发 banner(用户 2026-12-09 实测)。
                if c is not None:
                    try:
                        tr = c.get_transport()
                        if tr is not None:
                            tr.close()
                            sock = getattr(tr, "sock", None)
                            if sock is not None:
                                sock.close()
                    except Exception:
                        pass
                    try:
                        c.close()
                    except Exception:
                        pass
                last = e
                low = str(e).lower()
                if "banner" in low or "connection reset" in low:
                    banner_failed = True
                    break          # 握手层失败, 换密码没意义
        if banner_failed and attempt == 0:
            log.info("[SSH] banner 异常, 2 秒后重试一次: %s" % ip)
            time.sleep(2)
            continue
        break
    return None, last


def parse_map_tar(raw_tar):
    """record.tar.gz 字节 → 地图 dict（与 SSH 读取走同一套解析）。

    机器人把地图文件打包在 `/userdata/run/record.tar.gz`；APOS 的
    `/System/FileByOffset` 可以分块把整个包读出来（上位机也是走 APOS，
    不连 SSH —— 用户 2026-11-29 实测）。
    """
    import io
    import tarfile

    wanted = ("map_record.map", "map_record.json", "area_info.json",
              "map.segmentmap", "charger_pose.json")
    members = {}
    with tarfile.open(fileobj=io.BytesIO(raw_tar), mode="r:gz") as tf:
        for m in tf.getmembers():
            if not m.isfile():
                continue
            base = m.name.rsplit("/", 1)[-1]
            if base in wanted:
                f = tf.extractfile(m)
                if f is not None:
                    members[base] = f.read()
    raw_map = members.get("map_record.map", b"")
    raw_meta = members.get("map_record.json", b"")
    if not raw_map or not raw_meta:
        raise RuntimeError("机器人地图文件不完整(record.tar.gz 里缺文件)")
    return parse_map_files(raw_map, raw_meta,
                           members.get("area_info.json", b""),
                           members.get("map.segmentmap", b""),
                           members.get("charger_pose.json", b""))


#: 机器人地图包路径（record/ 目录并不存在，地图只在 tar.gz 里）
MAP_TAR_PATH = "/userdata/run/record.tar.gz"


def _fetch_map_apos(ip, timeout, stream=None):
    """用 APOS 读**当前活动地图**(优先活动地图 bkmap, 回退 record 包)。

    ★ 有共享推送流时必须用它: 同一进程里再开一个 libapos 句柄,
      两个 libapos 句柄会抢 SDK 全局锁 —— 实测读到地图后第一次发事件就卡死
      (2026-11-30)。没有共享流时才临时自建一个。
    ★ 所有页面的地图读取统一走 read_active_map(用户 2026-12-01):
      原来只读 /userdata/run/record.tar.gz, 重建地图后它可能还是旧图,
      循环清扫/续航测试会拿到上一张旧地图。
    """
    st = stream
    own = False
    if st is None or not getattr(st, "running", False):
        from core.apos.stream import UploadStream
        st = UploadStream()
        own = True
        if not st.start(str(ip), ["/CleanTask/CleanAppStatus"]):
            raise RuntimeError("APOS 连接失败")
    try:
        # 预览/选区域只需要地图内容: 允许 mapID 读不到(老固件/测试桩)
        data, _mapid, _bkmap, _can = read_active_map(
            st, need_pack_info=False, require_mapid=False)
        return data
    finally:
        if own:
            try:
                st.stop()
            except Exception:
                pass


#: 跨页面地图读取串行锁 + 最近一次结果缓存(用户 2026-12-01):
#: 续航/循环清扫/重定位页都会在连接后预取地图, 多线程并行"暂停设备页-停流-
#: 建会话"会互相踩(实测出现订阅失败/闪退)。这里统一串行, 并缓存最近一次结果,
#: 多页面同时预取只真正读一次。
_MAP_IO_LOCK = threading.RLock()
_LAST_MAP = {"ip": "", "ts": 0.0, "data": None, "token": None}
#: 只在拿不到轻量 token(没有共享流/老固件)时按 TTL 兜底
LAST_MAP_TTL = 20.0


def _map_token(st):
    """轻量地图变化标识: mapID/尺寸 + 源文件大小。

    比整包地图(几百 KB)便宜得多; token 不变就复用缓存, 变了才重新下载。
    """
    if st is None or not getattr(st, "running", False):
        return None
    try:
        info = map_info(st) or {}
    except Exception:
        info = {}
    # 用 active_map_id 而不是直接取 map_info: GetMapInfo 为空时还有清单兜底
    try:
        mapid = active_map_id(st) or ""
    except Exception:
        mapid = str(info.get("mapID") or "")
    try:
        bkmap = maps_info_path(st, mapid) if mapid else ""
    except Exception:
        bkmap = ""
    source = bkmap or MAP_TAR_PATH
    try:
        size = st.file_size(source)
    except Exception:
        size = -1
    try:
        info_size = st.file_size("/userdata/store/maps/maps_info.json")
    except Exception:
        info_size = -1
    return (mapid, info.get("width"), info.get("height"),
            info.get("xmin"), info.get("ymin"), str(source), size, info_size)


def map_token(st):
    """轻量地图变化标识(页面判断"地图有没有更新"用, 不下载整包)."""
    return _map_token(st)


def fetch_map_isolated(ip, peer=None, stream=None, ttl=LAST_MAP_TTL):
    """串行读取地图(跨页面共用)。

    ★ 地图只在**变化/更新时**重新下载: 先用 mapID/尺寸/文件大小做轻量 token,
      token 与缓存一致就直接复用(不再按 20 秒 TTL 反复拉整包地图)。
      没有共享流拿不到 token 时, 才退回 ttl 兜底。
    peer 仅为兼容旧调用保留: 现在不再暂停设备页/停流, 传了也不会用到。

    ★ 用户 2026-12-01 闪退复盘: 早先"暂停设备页→停共享流→另开会话读→恢复"
      会频繁 DeInit/新建会话, 机器人还没释放旧会话时新会话订阅失败, 再退回
      SSH, 进程里同时存在多个 libapos 会话 —— 反而更容易触发原生崩溃。
      现在改为: 有共享推流就直接在共享句柄上读(SDK/BinPack 调用已进程级
      串行化), 没有共享流时才临时自建; 不再停流/暂停设备页。
    """
    ip = str(ip or "").strip()
    with _MAP_IO_LOCK:
        last = _LAST_MAP
        use = stream if (stream is not None
                         and getattr(stream, "running", False)) else None
        token = _map_token(use) if use is not None else None
        if last["data"] is not None and last["ip"] == ip:
            if token is not None:
                if last.get("token") == token:
                    return last["data"]
            elif time.time() - last["ts"] <= float(ttl):
                return last["data"]
        data = fetch_map(ip, stream=use)
        token_after = _map_token(use) if use is not None else None
        _LAST_MAP.update(ip=ip, ts=time.time(), data=data,
                         token=token_after)
        # 读取期间有人请求过失效(重连等): 这份数据可能已过时, 直接清掉缓存
        if ip in _PENDING_INVALIDATE or "" in _PENDING_INVALIDATE:
            _PENDING_INVALIDATE.discard(ip)
            _PENDING_INVALIDATE.discard("")
            _invalidate_locked(ip)
        return data


#: 锁被地图读取占用时登记"待失效"的 IP(读取结束后再清缓存)
_PENDING_INVALIDATE = set()


def _invalidate_locked(ip):
    if ip == "" or _LAST_MAP["ip"] == ip:
        _LAST_MAP.update(ip="", ts=0.0, data=None, token=None)


def invalidate_shared_map(ip=None):
    """地图可能变了(重连/测试结束)时清掉跨页面缓存。

    ★ 必须非阻塞(用户 2026-12-11 切 IP 卡死): 地图读取会在锁里做 SSH/APOS
      读, 最长可达几十秒; 连接成功回调在 UI 线程调到这里, 以前直接
      `with _MAP_IO_LOCK` —— 锁被占时界面就"无响应"。现在锁忙只登记,
      地图读完后再应用(见 _MAP_IO_LOCK 持有处)。
    """
    ip = str(ip or "").strip()
    if not _MAP_IO_LOCK.acquire(blocking=False):
        _PENDING_INVALIDATE.add(ip)
        return
    try:
        _invalidate_locked(ip)
    finally:
        _MAP_IO_LOCK.release()


def fetch_map(ip, timeout=8.0, attempts=2, stream=None):
    """读取机器人当前地图; 失败抛异常。

    ★ 地图可能变化, **不允许退回上次缓存**(用户 2026-11-29): 读不到就直接报错,
      让用户处理连接, 而不是拿旧地图选区域。
    ★ 优先 APOS 分块读 `/userdata/run/record.tar.gz`（有共享流时复用同一个
      句柄）；APOS 不可用时再退回 SSH 读同样的包。
    ★ 串行化: 预取和点击可能同时来, 并发读取会把机器人卡死(见 _FETCH_LOCK)。
    """
    if not _FETCH_LOCK.acquire(timeout=1.0):
        raise RuntimeError("地图正在读取中，请稍后重试")
    try:
        try:
            md = _fetch_map_apos(ip, timeout, stream=stream)
            _attach_charger_zone(md, stream, ip)
            return md
        except NoMapError:
            # 设备没地图: 不是读取失败, 不要回退 SSH/反复重试
            raise
        except Exception as e:
            log.info("[地图] APOS 读取失败，回退 SSH: %s" % e)
        md = _fetch_map_ssh(ip, timeout, attempts)
        _attach_charger_zone(md, None, ip)
        return md
    finally:
        _FETCH_LOCK.release()


def _fetch_map_ssh(ip, timeout, attempts):
    import time

    ssh = None
    last = None
    for _ in range(max(1, int(attempts))):
        ssh, last = _connect(ip, timeout)
        if ssh is not None:
            break
        time.sleep(1.0)
    if ssh is None:
        raise RuntimeError(
            "机器人 SSH(22 端口) 连接失败: %s。APOS 连接正常也不代表能读地图"
            "文件 —— 请确认机器人 22 端口可连，或重启机器人后再试"
            % (last.__class__.__name__ if last is not None else "unknown"))
    try:
        remote = _extract_to(ssh, "/userdata/run")
        base = remote + "/record"
        raw_map = _read(ssh, base + "/map_record.map")
        raw_meta = _read(ssh, base + "/map_record.json")
        raw_area = _read(ssh, base + "/area_info.json")
        raw_seg = _read(ssh, base + "/map.segmentmap")
        raw_charger = _read(ssh, base + "/charger_pose.json")
        if not raw_map or not raw_meta:
            raise RuntimeError("机器人地图文件不完整(record.tar.gz 里缺文件)")
        return parse_map_files(raw_map, raw_meta, raw_area, raw_seg,
                               raw_charger)
    finally:
        # 彻底断开: 只 close() 时, 机器人负载高会把半关连接挂着, 攒够几条后
        # dropbear 就不再接受新连接(实测 2026-11-29)
        try:
            tr = ssh.get_transport()
            if tr is not None:
                tr.close()
                sock = getattr(tr, "sock", None)
                if sock is not None:
                    sock.close()
        except Exception:
            pass
        try:
            ssh.close()
        except Exception:
            pass
