# -*- coding: utf-8 -*-
"""按机器人 IP 的跨进程连接锁(用户 2026-12-01)。

支持「每台设备开一个工具实例」：两个窗口各连一台机器人做不同测试。
同一台机器人同时被两个实例连接会争用 SDK 连接(推流中断、发送失败)，
所以按 IP 加锁：同一 IP 只允许一个工具实例占用。

锁文件在系统临时目录：AutoTest-device-<IP>.lock。
窗口关闭/切换机器人时释放；进程崩溃时 QLockFile 会按陈旧锁规则回收。
"""
import os
import re
import tempfile

from PySide6.QtCore import QLockFile

_LOCKS = {}


def _lock_path(ip):
    safe = re.sub(r"[^0-9A-Za-z._-]", "_", str(ip or "").strip())
    return os.path.join(tempfile.gettempdir(),
                        "AutoTest-device-%s.lock" % safe)


def acquire(ip):
    """占用某台机器人的连接锁; 已被其他实例占用返回 False。"""
    ip = str(ip or "").strip()
    if not ip:
        return False
    if ip in _LOCKS:
        return True
    lock = QLockFile(_lock_path(ip))
    # 50ms 足够拿到本机锁文件; 被别的实例占用时立刻失败并提示,
    # 不要卡 UI(用户 2026-12-11 反馈切换 IP 时偶发卡顿)
    if not lock.tryLock(50):
        return False
    _LOCKS[ip] = lock
    return True


def release(ip):
    lock = _LOCKS.pop(str(ip or "").strip(), None)
    if lock is not None:
        try:
            lock.unlock()
        except Exception:
            pass


def release_all():
    for ip in list(_LOCKS):
        release(ip)


def held_ips():
    return list(_LOCKS)
