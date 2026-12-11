# -*- coding: utf-8 -*-
"""Nuitka 发行包冒烟: 静态资源 + 离屏启动 15 秒.

    python tools/smoke_nuitka.py [dist/AutoTest]
"""
import os
import subprocess
import sys
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

_REQUIRED = (
    "_internal/AutoTest.exe",
    "_internal/VERSION",
    "_internal/config/locators.yaml",
    "_internal/config/fault_events/robot_onboard_ui.json",
    "_internal/assets/recharge/recharge_dedicated.bkmap",
    "_internal/apos/libapos_client.dll",
    "_internal/rapidocr_onnxruntime/models/ch_PP-OCRv3_rec_infer.onnx",
    "_internal/uiautomator2/assets/u2.jar",
    "_internal/adbutils/binaries/adb.exe",
)

#: Nuitka 把 PySide6 插件放在 qt-plugins/; 旧布局是 plugins/ —— 两个都认。
_REQUIRED_ANY = (
    ("_internal/PySide6/plugins/platforms/qwindows.dll",
     "_internal/PySide6/qt-plugins/platforms/qwindows.dll"),
)


def _exists(app_dir, rel):
    return os.path.exists(os.path.join(app_dir, rel.replace("/", os.sep)))


def _auto_test_pids():
    """当前名为 AutoTest.exe 的进程(启动器与 _internal 子进程同名)。"""
    try:
        r = subprocess.run(
            ["tasklist", "/FI", "IMAGENAME eq AutoTest.exe",
             "/FO", "CSV", "/NH"],
            capture_output=True, text=True, errors="replace")
    except OSError:
        return set()
    pids = set()
    for line in (r.stdout or "").splitlines():
        parts = [p.strip('"') for p in line.split(",")]
        if len(parts) >= 2 and parts[1].isdigit():
            pids.add(int(parts[1]))
    return pids


def main():
    app_dir = os.path.abspath(sys.argv[1] if len(sys.argv) > 1
                              else os.path.join(ROOT, "dist", "AutoTest"))
    exe = os.path.join(app_dir, "AutoTest.exe")
    missing = [rel for rel in _REQUIRED if not _exists(app_dir, rel)]
    missing += [" | ".join(alts) for alts in _REQUIRED_ANY
                if not any(_exists(app_dir, rel) for rel in alts)]
    if not os.path.isfile(exe):
        missing.insert(0, "AutoTest.exe")
    if missing:
        print("SMOKE FAIL: missing " + ", ".join(missing))
        return 1
    before = _auto_test_pids()
    env = os.environ.copy()
    env["QT_QPA_PLATFORM"] = "offscreen"
    env["PYTEST_CURRENT_TEST"] = "1"      # 不自动连真机
    env["AUTOTEST_DATA_DIR"] = app_dir
    # 冒烟不弹人为登录窗: 打包版只认 --no-login 参数(环境变量已不再能绕过登录)
    # 启动器拉起 _internal\AutoTest.exe 后立即退出(为了 OTA 能改名),
    # 所以不能再用 launcher.pid 判活/收尾, 改用新增进程 PID。
    subprocess.Popen([exe, "--no-login"], cwd=app_dir, env=env,
                     stdout=subprocess.DEVNULL,
                     stderr=subprocess.DEVNULL)
    new_pids = set()
    try:
        time.sleep(15)
        new_pids = _auto_test_pids() - before
        alive = bool(new_pids)
        cfg = os.path.isfile(os.path.join(app_dir, "config", "config.yaml"))
        print("SMOKE: alive=%s config=%s pids=%s"
              % (alive, cfg, sorted(new_pids)))
        return 0 if alive and cfg else 1
    finally:
        for pid in new_pids:
            subprocess.run(["taskkill", "/PID", str(pid), "/T", "/F"],
                           capture_output=True)


if __name__ == "__main__":
    raise SystemExit(main())
