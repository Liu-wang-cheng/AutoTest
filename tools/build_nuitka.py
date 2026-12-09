# -*- coding: utf-8 -*-
"""用 Nuitka 构建加固版 AutoTest, 并组装成现有 OTA 目录布局.

    python tools/build_nuitka.py [--pack]

产物:
    dist/AutoTest/AutoTest.exe          <- 轻量启动器(PyInstaller)
    dist/AutoTest/_internal/            <- Nuitka 编译的真实程序 + 资源
    dist/AutoTest_v<ver>.zip            <- --pack 时生成

为什么保留 _internal:
  现有 OTA 的替换脚本/校验都按 `AutoTest.exe + _internal\\` 做目录切换;
  Nuitka 程序放在 _internal 里, 用户数据仍在 dist/AutoTest 外层, 既兼容
  旧更新链路, 也不会让更新覆盖 config/Test_cases/apos 等用户数据。
"""
import argparse
import os
import shutil
import subprocess
import sys
import sysconfig

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)
from core.console import force_utf8_stdout  # noqa: E402
PY = sys.executable
DIST_NUITKA = os.path.join(ROOT, "dist_nuitka")
APP_DIR = os.path.join(ROOT, "dist", "AutoTest")
LAUNCHER_DIST = os.path.join(ROOT, "build", "nuitka_launcher_dist")
LAUNCHER_WORK = os.path.join(ROOT, "build", "nuitka_launcher_work")
LAUNCHER_SPEC = os.path.join(ROOT, "build", "nuitka_launcher_spec")


def _run(args):
    print("[build_nuitka] " + " ".join(args), flush=True)
    subprocess.run(args, cwd=ROOT, check=True)


def _rm(path):
    if os.path.isdir(path):
        shutil.rmtree(path, ignore_errors=True)
    elif os.path.exists(path):
        try:
            os.remove(path)
        except OSError:
            pass


def _version_text():
    try:
        with open(os.path.join(ROOT, "VERSION"), encoding="utf-8") as f:
            return f.read().strip()
    except Exception:
        return ""


def _app_metadata_args():
    """exe 版本资源(用户 2026-12-04): 资源管理器/任务管理器显示新名称.

    ★ 只改显示名, 文件名保持 AutoTest.exe(OTA 兼容); 版本号必须是
      "1.2.3" 这类纯数字段。
    """
    ver = _version_text()
    args = ["--product-name=AP自动化测试平台",
            "--file-description=AP自动化测试平台"]
    if ver:
        args += ["--product-version=" + ver, "--file-version=" + ver]
    return args


def build_nuitka():
    _rm(DIST_NUITKA)
    icon = os.path.join(ROOT, "gui", "assets", "app_icon.ico")
    args = [
        PY, "-m", "nuitka",
        "--standalone",
        "--enable-plugin=pyside6",
        "--assume-yes-for-downloads",
        "--windows-disable-console",
        "--msvc=latest",
        "--jobs=%d" % max(1, os.cpu_count() or 1),
        "--output-dir=" + DIST_NUITKA,
        "--remove-output",
        "--include-package=rapidocr_onnxruntime",
        "--include-package-data=pypinyin",
        "--include-package-data=rapidocr_onnxruntime",
        "--include-package-data=ddddocr",
        "--include-package-data=uiautomator2",
        "--include-package-data=adbutils",
    ]
    # 只带仓库里真实存在的资源目录/文件: Test_img 等目录可能只有被 ignore 的
    # 运行产物, CI checkout 后并不存在 —— Nuitka 遇到不存在的 data-dir 直接 FATAL。
    data_dirs = (
        ("gui/assets", "gui/assets"),
        ("models", "models"),
        ("Test_cases", "Test_cases"),
        ("Test_preconditions", "Test_preconditions"),
        ("Test_img", "Test_img"),
        ("apos", "apos"),
    )
    for src, dst in data_dirs:
        if os.path.isdir(os.path.join(ROOT, src)):
            args.append("--include-data-dir=%s=%s" % (src, dst))
    # Nuitka 的 include-data-dir 不会带走 apos 下的 .dll(只带了 license/manifest);
    # 必须显式 glob, 否则打包版连不上机器人。
    apos_dir = os.path.join(ROOT, "apos")
    if os.path.isdir(apos_dir):
        for name in sorted(os.listdir(apos_dir)):
            if name.lower().endswith(".dll"):
                args.append("--include-data-file=apos/%s=apos/%s"
                            % (name, name))
    data_files = (
        ("config/locators.yaml", "config/locators.yaml"),
        ("config/config.example.yaml", "config/config.example.yaml"),
        ("config/fault_events/seed_mappings.json",
         "config/fault_events/seed_mappings.json"),
        # 机器人事件库基线(用户 2026-12-08): 随工具分发, 运行时按真机读取结果更新
        ("config/fault_events/robot_onboard_ui.json",
         "config/fault_events/robot_onboard_ui.json"),
        ("assets/recharge/recharge_dedicated.bkmap",
         "assets/recharge/recharge_dedicated.bkmap"),
        ("VERSION", "VERSION"),
        ("CHANGELOG.md", "CHANGELOG.md"),
        ("README.md", "README.md"),
    )
    for src, dst in data_files:
        if os.path.isfile(os.path.join(ROOT, src)):
            args.append("--include-data-file=%s=%s" % (src, dst))
    if os.path.isfile(icon):
        args.append("--windows-icon-from-ico=" + icon)
    args += _app_metadata_args()
    # adbutils 的 adb.exe / AdbWin*.dll 是二进制数据, include-package-data
    # 只带走了 README, 必须显式整目录带上, 否则真机测试起不来 adb。
    adb_bin = os.path.join(sysconfig.get_paths()["purelib"],
                           "adbutils", "binaries")
    if os.path.isdir(adb_bin):
        args.append("--include-data-dir=%s=adbutils/binaries" % adb_bin)
    args.append("AutoTest.py")
    _run(args)


def build_launcher():
    _rm(LAUNCHER_DIST)
    _rm(LAUNCHER_WORK)
    _rm(LAUNCHER_SPEC)
    os.makedirs(LAUNCHER_DIST, exist_ok=True)
    icon = os.path.join(ROOT, "gui", "assets", "app_icon.ico")
    # 启动器也用 Nuitka onefile: PyInstaller onefile 在旧版更新 bat 继承
    # `_PYI_APPLICATION_HOME_DIR` 时会启动失败(用户 2026-12-03)。
    args = [
        PY, "-m", "nuitka",
        "--onefile",
        "--windows-disable-console",
        "--assume-yes-for-downloads",
        "--msvc=latest",
        "--output-dir=" + LAUNCHER_DIST,
        "--output-filename=AutoTest.exe",
        "--remove-output",
    ]
    if os.path.isfile(icon):
        args.append("--windows-icon-from-ico=" + icon)
    args += _app_metadata_args()
    args.append(os.path.join(ROOT, "tools", "nuitka_launcher.py"))
    _run(args)


def assemble():
    nuitka_dir = os.path.join(DIST_NUITKA, "AutoTest.dist")
    nuitka_exe = os.path.join(nuitka_dir, "AutoTest.exe")
    if not os.path.isfile(nuitka_exe):
        raise SystemExit("Nuitka 产物不存在: %s" % nuitka_exe)
    launcher = os.path.join(LAUNCHER_DIST, "AutoTest.exe")
    if not os.path.isfile(launcher):
        raise SystemExit("启动器不存在: %s" % launcher)

    os.makedirs(APP_DIR, exist_ok=True)
    # 只替换程序文件; 保留 dist/AutoTest 下的用户数据
    _rm(os.path.join(APP_DIR, "_internal"))
    _rm(os.path.join(APP_DIR, "AutoTest.exe"))
    shutil.copytree(nuitka_dir, os.path.join(APP_DIR, "_internal"))
    shutil.copy2(launcher, os.path.join(APP_DIR, "AutoTest.exe"))

    # adbutils 的 adb.exe / AdbWin*.dll 是二进制数据, Nuitka 的
    # include-package-data 不会带二进制, 这里组装时显式补齐(真机测试要用)。
    adb_src = os.path.join(sysconfig.get_paths()["purelib"],
                           "adbutils", "binaries")
    adb_dst = os.path.join(APP_DIR, "_internal", "adbutils", "binaries")
    if os.path.isdir(adb_src):
        os.makedirs(adb_dst, exist_ok=True)
        for name in ("adb.exe", "AdbWinApi.dll", "AdbWinUsbApi.dll"):
            src = os.path.join(adb_src, name)
            if os.path.isfile(src):
                shutil.copy2(src, os.path.join(adb_dst, name))

    version_file = os.path.join(APP_DIR, "_internal", "VERSION")
    if not os.path.isfile(version_file):
        src = os.path.join(ROOT, "VERSION")
        if os.path.isfile(src):
            shutil.copy2(src, version_file)

    total = 0
    for base, _dirs, files in os.walk(APP_DIR):
        for f in files:
            try:
                total += os.path.getsize(os.path.join(base, f))
            except OSError:
                pass
    print("[build_nuitka] 完成: %s (%.0f MB)" % (APP_DIR, total / 1048576))


def pack():
    version = open(os.path.join(ROOT, "VERSION"), encoding="utf-8").read().strip()
    _run([PY, os.path.join(ROOT, "tools", "release.py"),
          "--pack-only", "--version", version, "--dist", os.path.join(ROOT, "dist")])


def main():
    force_utf8_stdout()      # CI(cp1252) 下打印中文不能崩
    ap = argparse.ArgumentParser()
    ap.add_argument("--pack", action="store_true", help="构建后打成分发 zip")
    args = ap.parse_args()
    build_nuitka()
    build_launcher()
    assemble()
    if args.pack:
        pack()


if __name__ == "__main__":
    main()
