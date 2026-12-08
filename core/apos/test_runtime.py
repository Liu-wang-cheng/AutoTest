# -*- coding: utf-8 -*-
"""测试运行期公共接口: 会话获取、保活/重连、状态/电量读取.

原先这些函数散在 core.endurance 里, 被 loop_clean / relocation / GUI 反向导入。
现在作为公共实现, endurance 保留同名别名兼容旧调用。
"""
import time

from core.apos.ap_detect import autopack_running
from core.apos.mcu import McuStream
from core.apos.stream import UploadStream


def _merge_paths(paths, stream):
    """测试重连时保留共享流原有订阅, 别把设备页曲线路径挤掉。"""
    merged = list(paths or [])
    for path in list(getattr(stream, "_paths", None) or []):
        if path not in merged:
            merged.append(path)
    return merged


def status(st):
    """当前 CleanAppStatus 字符串."""
    v = st.values().get("/CleanTask/CleanAppStatus")
    if isinstance(v, dict):
        return str(v.get("CleanAppStatus") or "")
    return str(v or "")


def battery(st):
    """电量; 读不到返回 -1."""
    try:
        return int(st.values().get("/BatteryBattery/BatteryLevel"))
    except (TypeError, ValueError):
        return -1


def battery_vol(st):
    """电池电压, 统一成 V (设备属性是 mV)."""
    try:
        v = float(st.values().get("/BatteryBattery/BatteryVol"))
    except (TypeError, ValueError):
        return None
    return round(v / 1000.0, 2) if v > 100 else round(v, 2)


def open_test_io(ip, stream=None, mcu=None, paths=None, attempts=3,
                 delay=1.5, start_kwargs=None, raise_message=""):
    """获取测试用 (APOS 流, 7809 流); 返回 (st, mcu, own_stream, own_mcu).

    stream/mcu 由设备页传入时直接复用, 不再另开会话; 未传/未运行时按需启动。
    """
    start_kwargs = dict(start_kwargs or {})
    paths = list(paths or [])
    own_stream = stream is None
    #: 测试自建的流开启看门狗: 机器人推送 ~30-40 秒会停, 不开会自动断流,
    #: 后续控制命令全部失败(用户 2026-12-04: 优先保证测试任务畅通)
    if own_stream:
        start_kwargs.setdefault("auto_restart", True)
    st = stream if stream is not None else UploadStream()
    if own_stream or not getattr(st, "running", False):
        connected = False
        for _ in range(max(1, int(attempts))):
            try:
                # 复用共享句柄时保留设备页的宽订阅; 否则测试一重连,
                # 主动轮速度等曲线参数就再也不推送了(用户 2026-12-02)。
                start_paths = _merge_paths(paths, st)
                if st.start(ip, start_paths, **start_kwargs):
                    connected = True
                    break
            except Exception:
                pass
            time.sleep(max(0.0, float(delay)))
        if not connected:
            raise RuntimeError(raise_message or ("APOS 推送流连接失败: %s" % ip))

    own_mcu = mcu is None
    if mcu is None:
        mcu = McuStream()
    if not getattr(mcu, "running", False):
        try:
            mcu.start(ip)
        except Exception:
            if own_mcu:
                mcu = None
    return st, mcu, own_stream, own_mcu


def close_test_io(st, mcu, own_stream, own_mcu):
    """收尾: 只关自己开的流, 共享流交给设备页."""
    if own_stream and st is not None:
        try:
            st.stop()
        except Exception:
            pass
    if own_mcu and mcu is not None:
        try:
            mcu.stop()
        except Exception:
            pass


def pick_shared_io(stream=None, mcu=None):
    """取设备页仍在运行的共享通道; 未运行返回 None, 由测试自建。

    返回 (stream, mcu)。续航/循环清扫/重定位的 Worker 原本各自重复这段
    判活逻辑, 现统一走这里。
    """
    use_stream = stream if getattr(stream, "running", False) else None
    use_mcu = mcu if getattr(mcu, "running", False) else None
    return use_stream, use_mcu


def stream_fresh(st, max_age=None):
    """推送通道是否新鲜(最近 max_age 秒内收到过推送).

    AP 上位机共存时本工具优先: 更短的新鲜度窗口, 尽早发现断流并重连。
    """
    if max_age is None:
        max_age = 15.0 if autopack_running() else 20.0
    if st is None or not getattr(st, "running", False):
        return False
    try:
        last = st.last_event() or 0.0
    except Exception:
        return False
    return bool(last) and (time.time() - last) <= max_age


def poke_stream(st, paths, state, interval=None):
    """在推流句柄上做一次轻量读, 保活订阅(厂商工具同款做法)."""
    if interval is None:
        # AP 共存时优先保活: 更频繁地续期, 不让 AP 把会话抢走
        interval = 5.0 if autopack_running() else 20.0
    now = time.time()
    if now - state.get("last_poke", 0.0) < interval:
        return False
    state["last_poke"] = now
    if st is None:
        return False
    try:
        st.read(paths, timeout_ms=1500)
        return True
    except Exception:
        return False


def start_preserve(st, ip, paths):
    """重建订阅并保留 auto_restart 标志, 返回是否成功.

    ★ 不能直接调 st.start(..., preserve=True): _start 会把 _auto_restart
      重置成 False, 看门狗线程下一轮就退出(2026-12-04 审查)。
    """
    try:
        return bool(st.start(
            ip, paths, preserve=True,
            auto_restart=bool(getattr(st, "_auto_restart", False))))
    except Exception:
        return False


def keepalive(st, state, log_fn, ip, paths):
    """推送流看门狗: 断了重新 Init; AP 共存时本工具优先抢回会话."""
    ap = autopack_running()
    if state.get("ap_mode") != ap:
        state["ap_mode"] = ap
        if ap:
            log_fn("[推送] 检测到 AP 上位机，本工具优先保活（加快重连）")
    now = time.time()
    poke_stream(st, paths, state)
    if now < state.get("next_try", 0.0):
        return False
    if st.running:
        last = st.last_event() or 0.0
        since = state.setdefault("since", now)
        # AP 共存时更早判定断流, 由本工具先重连
        grace = 30 if ap else 90
        fresh = 20 if ap else 60
        if not last or last < since:
            if now - since < grace:
                return False
        elif now - last < fresh:
            state["refresh_tries"] = 0     # 推送正常, 续期计数清零
            return False
    # 推送已停滞: 先重发订阅续期(同句柄), 连续两次仍无效再重建会话
    tries = int(state.get("refresh_tries", 0) or 0)
    if tries < 2:
        ok = False
        try:
            ok = bool(getattr(st, "refresh_subscription")())
        except Exception:
            ok = False
        state["refresh_tries"] = tries + 1
        state["next_try"] = now + 5.0
        state["since"] = now               # 等续期后的推送, 重新计宽限
        if ok:
            log_fn("[推送] 推送停滞, 已重发订阅续期%s"
                   % ("（AP 共存）" if ap else ""))
            return False
        # 续期发送失败: 继续走重建
    state["refresh_tries"] = 0
    state["last_restart"] = now
    delays = (0.0, 1.0, 2.0) if ap else (0.0, 3.0, 5.0)
    for delay in delays:
        if delay:
            time.sleep(delay)
        if start_preserve(st, ip, _merge_paths(paths, st)):
            state["next_try"] = 0.0
            state["since"] = time.time()
            log_fn("[推送] 数据流已重新订阅")
            return True
    cooldown = 5 if ap else 30
    state["next_try"] = time.time() + cooldown
    err = str(getattr(st, "last_error", "") or "")
    log_fn("[推送] 重连未成功%s，%d 秒后重试%s"
           % ((": " + err) if err else "", cooldown,
              "（AP 共存）" if ap else ""))
    return False


def set_sweep_only(svc, log):
    """测试开始前统一切仅扫模式(重定位/回充都必须, 用户 2026-12-07).

    失败不阻塞测试, 只记录日志; 返回是否切换成功.
    """
    try:
        ok = bool(svc.set_clean_mode("sweepOnly"))
    except Exception as e:
        log("[准备] 设置仅扫模式异常: %s" % e)
        return False
    if ok:
        log("[准备] 清扫模式: 仅扫(sweepOnly)")
    else:
        log("[准备] 设置仅扫模式失败, 按机器人当前模式继续")
    return ok
