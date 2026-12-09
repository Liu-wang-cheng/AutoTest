# -*- coding: utf-8 -*-
"""打包产物验证 —— 打完包后跑一遍, 确认"能启动"且"关键能力没丢"。

    python tools/verify_package.py [dist/AutoTest.exe]

★ 为什么不能只看"exe 起来了"
  打包最常见的失效是**能力静默缺失**: OCR 的 onnx 模型没被收集 → 程序照常启动、
  照常跑用例, 只是识别不到任何文字(而 OCR 正是插件页读不到文本时唯一的兜底);
  Qt 的某个 DLL 被砍多了 → 界面某个控件画不出来。这些都不会让进程崩, 只会让
  真机测试悄悄给出错的结果。

  onefile 下模型/DLL 都封装在 exe 里, 静态检查够不着 —— 所以这里:
  ① 静态: exe 存在、体积合理(突然变小 = 依赖没打全)、MZ 头;
  ② 动态: offscreen 真启动一次, 进程稳定运行到超时(缺 DLL/缺插件会当场崩);
  ③ 启动后会顺带验证"首次铺资源": exe 旁应生成 config/(缺才补的默认文件)。
"""
import argparse
import os
import subprocess
import sys
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

# ★ 控制台编码兜底: 英文 Windows(cp1252)下打印中文会 UnicodeEncodeError 崩掉,
#   重定向到文件/管道时同样按 ANSI 代码页 —— CI(windows-latest) 实测全崩。
from core.console import force_utf8_stdout          # noqa: E402
force_utf8_stdout()

#: 目录模式(onedir)下**载荷**(_internal\)的合理下限(MB)。Qt 精简+模型后约 400MB;
#: 掉到几十 MB 说明依赖没打全(某个 hook 失效把大头丢了), 启动也大概率缺 DLL
_MIN_PAYLOAD_MB = 150
#: 启动稳定判定窗口(秒)。目录模式启动很快, 给 40 秒是为了容忍机械盘/杀软扫描
_LAUNCH_WAIT = 40


def _dir_size(path):
    t = 0
    for base, _dirs, files in os.walk(path):
        for f in files:
            try:
                t += os.path.getsize(os.path.join(base, f))
            except OSError:
                pass
    return t


def _static_checks(exe):
    """① 静态: exe 是 Windows 程序 + `_internal\\` 载荷看起来是完整的。

    ★ 目录模式(onedir)下"产物"是 exe + `_internal\\`, 只量 exe 没意义(exe 只有一两 MB)。
    """
    bad = []
    if not os.path.isfile(exe):
        return [f"产物不存在: {exe}"]
    with open(exe, "rb") as f:
        if f.read(2) != b"MZ":
            bad.append("不是 Windows 可执行文件(缺少 MZ 头)")
    payload = os.path.join(os.path.dirname(exe), "_internal")
    if not os.path.isdir(payload):
        bad.append(f"缺少载荷目录 _internal\\ —— 目录模式打包没生效? ({payload})")
        size_mb = 0
    else:
        size_mb = _dir_size(payload) / 1048576
        if size_mb < _MIN_PAYLOAD_MB:
            bad.append(f"_internal\\ 只有 {size_mb:.0f}MB(低于下限 {_MIN_PAYLOAD_MB}MB)"
                       f" —— 依赖可能没打全")
    print(f"① 静态: exe {os.path.getsize(exe)/1048576:.1f}MB + _internal\\ {size_mb:.0f}MB "
          + ("OK" if not bad else "有问题"))
    for b in bad:
        print(f"   [FAIL] {b}")
    return bad


#: 运行期会被程序**读取**的资源(相对包内根)。缺了不会启动失败, 而是**跑到那一步才炸**:
#: 真机一开始执行就报 "Resource assets/u2.jar not found in uiautomator2 package"(u2.jar),
#: 或 OCR 静默识别不到文字(模型)。所以这里逐个点名, 构建时就拦下。
#: ★ 教训(2026-10-10): v1.3~v1.5 三个版本都漏了 u2.jar 就发布出去了 —— 开发环境里
#:   site-packages 目录存在, 本地怎么跑都正常, 只有"打包后 + 真机执行"才暴露。
_REQUIRED_RESOURCES = (
    ("uiautomator2/assets/u2.jar", "真机执行时推给手机的驱动"),
    ("uiautomator2/assets/app-uiautomator.apk", "真机执行时的 u2 APK"),
    ("adbutils/binaries/adb.exe", "设备通信自带的 adb"),
    ("ddddocr/common.onnx", "文字识别模型"),
    ("rapidocr_onnxruntime/config.yaml", "OCR 配置"),
    # ★ OCR 的**动态导入模块**必须作为文件在包里: rapidocr 把包目录 append 进 sys.path
    #   后按裸模块名 import, 只收数据文件的话目录会变成命名空间包 -> 识别时报
    #   "module 'ch_ppocr_v3_det' has no attribute 'TextDetector'"(实测 2026-10-11)
    ("rapidocr_onnxruntime/ch_ppocr_v3_det/__init__.py", "OCR 检测模块(动态导入)"),
    ("rapidocr_onnxruntime/ch_ppocr_v3_det/text_detect.py", "OCR 检测实现"),
    ("rapidocr_onnxruntime/ch_ppocr_v3_rec/__init__.py", "OCR 识别模块(动态导入)"),
    ("rapidocr_onnxruntime/ch_ppocr_v2_cls/__init__.py", "OCR 方向分类模块(动态导入)"),
    ("rapidocr_onnxruntime/models/ch_PP-OCRv3_rec_infer.onnx", "OCR 识别模型"),
    ("pypinyin/pinyin_dict.json", "拼音词典"),
    ("config/locators.yaml", "定位器配置"),
    ("config/config.example.yaml", "配置模板"),
    ("config/fault_events/robot_onboard_ui.json", "机器人事件库基线"),
    # ★ APOS SDK 随包默认携带(用户 2026-11-27): 少了它首次连设备会弹 SDK 配置,
    #   而厂商新版 AposSdkHelp.py 已加密, 现场无法再提取 license。
    ("apos/libapos_client.dll", "APOS 客户端 DLL"),
    ("apos/librpc_base.dll", "APOS RPC DLL"),
    ("apos/license.dat", "APOS license"),
    ("gui/assets/app_icon.ico", "程序图标"),
    ("assets/recharge/recharge_dedicated.bkmap", "回充专用图(随工具携带)"),
    ("VERSION", "版本号(更新脚本读它取证)"),
    # 推理/视觉的关键二进制: 缺了会"能启动、一跑用例就崩"(本轮排查一并钉住)
    ("onnxruntime/capi/onnxruntime.dll", "OCR 推理引擎"),
    ("onnxruntime/capi/onnxruntime_pybind11_state.pyd", "OCR 推理绑定"),
    ("cv2/cv2.pyd", "图像处理"),
    ("PySide6/plugins/platforms/qwindows.dll", "真实 Windows 窗口平台"),
    ("PySide6/plugins/platforms/qoffscreen.dll", "离屏平台(本验证也用它)"),
)


def _resource_checks(exe):
    """清点运行期资源是否都在**载荷目录**(`_internal\\`)里。

    ★ 目录模式下资源是磁盘上的真文件, 直接核对文件系统 —— 比读归档更直接。
    ★ 为什么非查不可: PyInstaller 只做静态分析, 数据文件靠收集规则; 漏了的话**能启动、
      能开界面**, 直到真机执行/OCR 才炸(实测: v1.3~v1.5 都漏了 uiautomator2 的 u2.jar)。
    """
    root = os.path.join(os.path.dirname(os.path.abspath(exe)), "_internal")
    bad = []
    for rel, why in _REQUIRED_RESOURCES:
        p = os.path.join(root, rel.replace("/", os.sep))
        if not os.path.exists(p):
            bad.append(f"缺资源 {rel}({why}) —— 打包收集规则漏了它(在 {root} 下没找到)")
    print(f"② 资源完整性: {len(_REQUIRED_RESOURCES) - len(bad)}/"
          f"{len(_REQUIRED_RESOURCES)} 项在载荷里" + ("" if not bad else " ← 有问题"))
    for b in bad:
        print(f"   [FAIL] {b}")
    return bad


def _mei_dirs():
    """%TEMP% 下 PyInstaller 一次性解压目录(_MEI*)的名字集合"""
    import tempfile
    try:
        return {n for n in os.listdir(tempfile.gettempdir())
                if n.startswith("_MEI")}
    except OSError:
        return set()


def _clean_mei_leftovers(before):
    """删掉**本次启动新产生**的 _MEI* 解压目录; 返回 (释放字节, 残留名字)。

    ★ 为什么必须自己收: onefile 每次启动都把约 400MB 载荷解压到 %TEMP%\\_MEIxxxx,
      正常退出时 bootloader 会清掉 —— 但**硬杀**(taskkill /F, 本脚本就是这么收尾的)
      跳过清理。实测: 两天里攒了 6 个 403MB 的目录, 合计 2.36GB。
    ★ 只删"启动前不存在 + 里面有本程序打进包的 VERSION"的: 别的 PyInstaller 程序
      也叫 _MEI*, 一律不碰。杀完句柄释放有延迟, 所以重试几次。
    """
    import shutil
    import tempfile
    import time
    root = tempfile.gettempdir()
    freed, left = 0, []
    for name in sorted(_mei_dirs() - before):
        p = os.path.join(root, name)
        if not os.path.isfile(os.path.join(p, "VERSION")):
            left.append(f"{name}(不是本程序, 未删)")
            continue
        size = sum(os.path.getsize(os.path.join(b, f))
                   for b, _d, fs in os.walk(p) for f in fs)
        for _ in range(5):
            shutil.rmtree(p, ignore_errors=True)
            if not os.path.exists(p):
                freed += size
                break
            time.sleep(0.5)
        else:
            left.append(f"{name}(删不掉, 句柄未释放)")
    return freed, left


def _check_ocr_selfcheck(app_dir):
    """读打包程序自己写的日志, 确认 OCR 兜底**在冻结环境里真的能跑**。

    判据(程序启动 3 秒后自检, 结论写进 <程序目录>/log/test.log):
      · 有 "[OCR] 自检通过"      → 通过
      · 有 "[OCR] 不可用"        → 失败(附上程序写的原因)
      · 一行都没有               → 失败(自检没跑起来 / 日志没落盘)

    ★ 这是本项目唯一能证明"打包后 OCR 能用"的手段: 开发环境装了依赖, 怎么测都是好的;
      之前两次(缺 ch_ppocr_v3_det、缺 pyclipper)都是**只有打包版才暴露**。
    """
    log_path = os.path.join(app_dir, "log", "test.log")
    try:
        text = open(log_path, encoding="utf-8", errors="replace").read()
    except OSError:
        return [f"读不到程序日志({log_path}) —— 没法确认 OCR 自检结果"]
    if "[OCR] 自检通过" in text:
        print("   OK OCR 自检通过(文本兜底在打包版里可用)")
        return []
    bad = [ln for ln in text.splitlines() if "[OCR] 不可用" in ln]
    if bad:
        return [f"打包版 OCR 不可用 —— {bad[-1].split('[OCR] 不可用')[-1].strip()[:160]}"
                " (多半是 rapidocr 的运行时依赖没进包: pyclipper / six / shapely)"]
    return ["日志里没有 OCR 自检结论 —— 程序启动后没跑自检或没写日志(报告链路也要一起查)"]


def _launch_check(exe, app_dir, wait=_LAUNCH_WAIT):
    """offscreen 真启动一次: 活过 wait 秒 = 初始化没问题(缺 DLL 会当场崩)。

    同时确认"首次铺资源"生效: 启动后 exe 旁应有 config/(缺才补的默认文件)。
    """
    print(f"③ 启动验证(offscreen, 最多等 {wait}s)...")
    env = dict(os.environ)
    env["QT_QPA_PLATFORM"] = "offscreen"
    mei_before = _mei_dirs()          # 收尾时要认准"本次新增"的解压目录
    try:
        proc = subprocess.Popen([exe], cwd=app_dir, env=env,
                                stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    except OSError as e:
        return [f"启动失败: {e}"], False

    seeded = False
    deadline = time.time() + wait
    while time.time() < deadline:
        if proc.poll() is not None:
            break
        # 铺资源发生在日志初始化前后, 轮询观察即可(不依赖时序)
        if not seeded and os.path.isfile(os.path.join(app_dir, "config",
                                                      "config.yaml")):
            seeded = True
        time.sleep(1)

    if proc.poll() is None:
        # ★ 必须杀**整棵进程树**: onefile 是"bootloader 父进程 + 真正的应用子进程"
        #   两段结构, terminate() 只结束父进程, 用 offscreen 启动的应用子进程会活下来
        #   变成"无窗口僵尸"—— 实测就这样留下过一个跑了 15 天的进程(用户以为程序
        #   没启动, 其实僵尸占着内存、还锁着 config 等文件)。
        subprocess.run(["taskkill", "/F", "/T", "/PID", str(proc.pid)],
                       capture_output=True, timeout=30)
        try:
            proc.wait(timeout=10)
        except Exception:
            proc.kill()
        print("   OK 进程稳定运行, 已结束(含子进程)")
        print(f"   {'OK' if seeded else '[WARN]'} 首次铺资源(config/config.yaml): "
              + ("已生成" if seeded else "未见生成(可能本就存在)"))
        # ★ OCR 自检闸门(2026-10-11): 程序启动后台会真跑一次 OCR 并把结论写进日志。
        #   打包版漏收 rapidocr 的运行时依赖(实测漏过 pyclipper)时, import/构造都不报错,
        #   只有识别那一刻才炸 —— 光看"资源在不在"抓不到, 必须让**冻结后的程序自己**证明。
        errs = list(_check_ocr_selfcheck(app_dir))
        freed, left = _clean_mei_leftovers(mei_before)
        if freed:
            print(f"   OK 已清理本次启动的一次性解压目录(释放 "
                  f"{freed / 1048576:.0f}MB)")
        for x in left:
            print(f"   [WARN] %TEMP% 残留: {x}")
        return errs, seeded

    out = b""
    try:
        out = proc.stdout.read() or b""
    except Exception:
        pass
    tail = out.decode("utf-8", "replace").strip().splitlines()[-6:]
    return [f"启动后自行退出(returncode={proc.returncode}); 输出尾部: {tail}"], False


def main(argv=None):
    # ★ argparse: 裸 sys.argv 时 `--help` 会被当成"要验证的产物路径", 报一堆
    #   "产物不存在: D:\...\--help"(实测 2026-10-10)
    ap = argparse.ArgumentParser(
        description="验证打包产物: 静态检查(大小/MZ 头) + offscreen 真启动一次")
    ap.add_argument("exe", nargs="?",
                    default=os.path.join(ROOT, "dist", "AutoTest", "AutoTest.exe"),
                    help=r"产物路径(默认 dist\AutoTest\AutoTest.exe, 目录模式)")
    args = ap.parse_args(argv)
    exe = os.path.abspath(args.exe)
    app_dir = os.path.dirname(exe)
    if not os.path.isdir(app_dir):
        print(f"[FAIL] 目录不存在: {app_dir}\n       先构建: "
              f"pyinstaller AutoTest.spec")
        return 1

    print(f"验证产物: {exe}")
    bad = _static_checks(exe)
    if bad:
        # ★ 静态就不合格的产物没必要再花几十秒去启动它(还会铺出 config/ 等沙箱数据),
        #   而且"启动验证"那几行输出会让人以为问题在后面(实测: 传个不存在的路径,
        #   它照样去打启动验证, 报的却是"产物不存在")
        print("\n存在问题, 见上面 [FAIL](静态检查没过, 不再启动)")
        return 1
    res_bad = _resource_checks(exe)
    if res_bad:
        print("\n存在问题, 见上面 [FAIL](资源不全, 不再启动验证)")
        return 1
    launch_bad, _seeded = _launch_check(exe, app_dir)
    ok = not launch_bad
    print("\n" + ("全部通过" if ok else "存在问题, 见上面 [FAIL]"))
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
