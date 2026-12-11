# -*- coding: utf-8 -*-
"""关窗时收尾 QThread 的安全兜底。

运行中的 QThread 如果随父窗口一起被析构, Qt 会直接 qFatal(闪退)。
以前的做法是 shutdown 里 `wait()` 一直等 —— 但线程可能卡在 SSH/网络
超时上, 关窗就"无响应"几十秒(实测 16~53 秒)。

这里: 先给少量时间正常收尾, 还在跑就**屏蔽信号并把线程脱离父对象**,
让窗口可以立即关闭, 线程自己跑完退出; 进程退出时 main.py 用 os._exit,
不会去析构它。

★ 必须用**强引用**保存脱管线程: 只存 weakref 时调用方一丢引用, 无 parent
  的 QThread 包装就会消失 → 遗留的 C++ 对象无人持有, 实测会 0xC0000409。
"""

#: 脱管中的线程(强引用); 下次调用时顺手清掉已结束的
_DETACHED = []


def _prune():
    alive = []
    for t in _DETACHED:
        try:
            if t.isRunning():
                alive.append(t)
        except RuntimeError:
            pass
    _DETACHED[:] = alive


def stop_worker_for_close(worker, timeout_ms=3000):
    """关窗用: 先请求停止, 再等一小会儿, 收不了尾就脱管。"""
    if worker is None:
        return True
    try:
        worker.request_stop()
    except Exception:
        pass
    return detach_running_thread(worker, timeout_ms)


def detach_running_thread(thread, timeout_ms=3000):
    """等线程 timeout_ms; 仍在跑就屏蔽信号并脱离父对象. 返回是否已退出."""
    if thread is None:
        return True
    try:
        if not thread.isRunning():
            return True
    except RuntimeError:
        return True
    try:
        thread.wait(int(timeout_ms))
    except Exception:
        pass
    try:
        if not thread.isRunning():
            return True
    except RuntimeError:
        return True
    # 还在跑: 屏蔽信号(避免再往已销毁的窗口 emit), 脱离父对象
    try:
        thread.blockSignals(True)
    except Exception:
        pass
    try:
        thread.setParent(None)
    except Exception:
        pass
    _prune()
    _DETACHED.append(thread)
    return False
