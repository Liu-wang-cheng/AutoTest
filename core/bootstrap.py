# -*- coding: utf-8 -*-
"""首次运行的初始化: 把随包的程序资源铺到用户数据目录。

★ 为什么需要它(打包后才会暴露的问题)
  打包时 `config/locators.yaml` 与 `config/config.example.yaml` 作为**程序资源**进了包里
  (在 `_internal/config/` 下), 而程序运行期读的是 `DATA_DIR/config/...`(exe 旁边的用户
  数据目录)。不铺一次就找不到 —— 定位器配置缺失会让 click/assert 的 `${段.键}` 引用
  全部失效, 这种失败还很安静(报"找不到元素", 不像"配置没读到")。

★ 为什么 config.yaml 只"生成"不"复制"
  它含设备序列号等, 是**用户数据**、不进包、也绝不能被更新覆盖。首次运行从
  config.example.yaml 生成一份, 用户照着填 —— 比让程序读不到配置时报一堆错友好。

★ 幂等
  已存在的一律不动(用户改过的配置不能被覆盖)。开发环境下源与目标同目录, 直接跳过。

★ 清理类操作一律先过「空闲闸门」(core/idle.py, 用户要求 2026-10-12)
  `cleanup_update_leftovers` / `cleanup_old_backup` / `prune_debug_artifacts` /
  `prune_run_artifacts` / `trim_case_screenshots`
  都挂着 `@idle.gated(...)` 装饰器 —— 正在执行用例时**推迟**到本轮结束再做, 免得目录
  遍历与跑用例的内存峰值撞在一起。**新增清理函数请照挂**, 否则它就成了漏网的那个
  (有一条结构性守护测试扫描 @idle.gated)。注意: 只做"推迟", 不做"跳过" ——
  封顶最终一定会执行(见 end_run 的补做)。
"""
import os
import re
import shutil
import sys

from core import idle
from core.logger import get_logger

log = get_logger()

#: (包内相对路径, 目标相对 DATA_DIR 的路径) —— 首次运行需要铺出去的程序资源
_SEED_FILES = (
    ("config/locators.yaml", "config/locators.yaml"),
    ("config/config.example.yaml", "config/config.example.yaml"),
    ("assets/recharge/recharge_dedicated.bkmap",
     "assets/recharge/recharge_dedicated.bkmap"),
)
#: 机器人事件库(用户 2026-12-08: "要放工具里, 跟着工具走并更新")
#: ★ 不能只走 _SEED_FILES 的"缺才补": 那样新版本带来的事件永远到不了老安装。
#:   这里做**只增不减**的合并 —— 包里的新事件补进去, 本地已有的(可能刚从真机读到,
#:   语音/灯效更新)一律不动; 事件库因此既跟着工具发版, 又随每次连接机器人更新。
_EVENT_LIBRARY = "config/fault_events/robot_onboard_ui.json"
#: 默认用户数据的**目录**(逐文件"缺才补"): 用例与模板随包带一套默认的,
#: 本地没有的文件解压出来当默认值, 本地已有的**绝不覆盖** —— 更新/重装都
#: 不会动用户改过的用例与模板(用户要求 2026-09-24)。
#: screenshots 之类的运行产物在 spec 里就不进包, 这里只管"缺才补"。
# ★ 2026-10-11: 去掉 "Test_img/templates" —— 模板一律按 APP 组存放
#   (Test_cases/<组>/templates/), 那个全局目录已删(用户确认没有老版本了);
#   留着它会让程序每次启动又把空目录建回来。
#: 首次运行"缺才补"的默认数据目录(随包带一套; 用户改过的一律不动)。
#: ★ Test_preconditions 也是**默认值**(用户 2026-10-15: "这里是真实配置也是示例"):
#:   它既是用户真实在用的前置配置, 也是新装用户的开箱默认; 与 Test_cases 同待遇
#:   (进包 + 首启铺到用户目录 + OTA 更新不碰, 见 core/driver.USER_DATA_PATHS)。
#: ★ apos 也是默认资源(用户 2026-11-27): 新版厂商 AposSdkHelp.py 已加密, 无法提取
#:   license, 所以把可用的 SDK + license.dat 随包携带; 本地已有的文件不覆盖。
_SEED_DIRS = ("Test_cases", "Test_preconditions", "apos")
#: 用户配置的模板(只生成, 之后由用户在 GUI 里改)
_CONFIG_TEMPLATE = "config/config.example.yaml"
_CONFIG_TARGET = "config/config.yaml"

#: OTA 自替换可能留下的残留(更新 bat 删不掉时的兜底, 见 updater.generate_update_bat)
#: ★ 三样**故意不在**这里:
#:   ① `*.exe.bak` —— 它是"刚更新的那一版起不来就回滚"的唯一退路, 而回滚脚本要等
#:      新进程起来几秒后才判定。启动(约 1 秒)就把它删了 = 把退路拆掉, 于是 F2 那
#:      套回滚形同虚设。改由 cleanup_old_backup() 在跑稳之后删。
#:   ② `_update.bat` —— **它此刻正在运行**(就是它把本进程拉起来的)。删一个正在执行
#:      的 bat 会让 cmd 后续读不到下一行, 更新流程可能断在半路。它自己会自删,
#:      真残留了也由 cleanup_old_backup() 收尾。
#:   ③ `_internal_old` —— 与 .bak 同理, 是目录模式下"新版本起不来就换回来"的退路。
#:   ④ `_update_extracted` —— 更新脚本刚用它把新载荷 move 到位; 虽然它只做 rmdir,
#:      但没必要跟正在跑的脚本抢。
#:   ⑤ 目录里的其它文件一律不碰。
_UPDATE_LEFTOVERS = ("_update_download.zip",        # 下好的分发包(已解压或已作废)
                     "_update_download.zip.part",   # 下载中断留下的半截(200MB)
                     "_update_target.txt",          # 目标程序名标记
                     "_update_ok.txt")              # 上次启动成功标记(本次启动会重写)
#: 旧程序备份: 目录模式把当前 exe 改名成 `<名>.exe.bak`。名字不固定(用户可能重命名过
#: exe), 用 glob 找。只在 cleanup_old_backup() 里用。
_LEFTOVER_GLOB = "*.exe.bak"
#: 延迟清理时一并收尾的更新残渣(跑稳 2 分钟后 / 正常关窗时)
_LEFTOVER_LATE = ("_internal_old",                  # 旧载荷(回滚用, 跑稳后才删)
                  "_update.bat", "_update_download.zip", "_update_download.zip.part",
                  "_update_extracted",              # 解压出来的新版本
                  "_update_target.txt")


def _pending_update_package(root):
    """有"已校验、待安装"的更新包时返回 True —— 清理必须留下 zip。

    ★ 用户 2026-12-10: 更新失败后不能把下好的包删掉, 否则每次重试都要重下 400MB。
      判断放在 updater 里(状态文件 + 包内 VERSION), 这里只做一次懒导入。
    """
    try:
        from core import updater
        if updater.local_ready_update(app_dir=root):
            return True
        # 包在、状态说版本更新, 但这次读不出包内 VERSION(杀软锁定/临时 IO):
        # 按"待安装"保留, 不能把用户下好的包直接判死
        from core.version import __version__, is_newer
        st = updater.read_update_state(root)
        ver = str(st.get("version") or "")
        zip_path = os.path.join(root, updater.LOCAL_PKG)
        return bool(os.path.isfile(zip_path) and ver
                    and is_newer(ver, __version__)
                    and not updater.read_zip_version(zip_path))
    except Exception:
        return False


@idle.gated("清理更新残渣", empty=list)
def cleanup_old_backup(app_dir=None):
    """新版本**跑稳之后**再删旧程序备份(.bak)与更新残渣; 返回清掉的条目。

    ★ 为什么必须晚于启动: `*.exe.bak` 是新版本起不来时唯一的退路 —— 更新脚本靠它
      在 8 秒内判定新进程是否存活并回滚; 用户也能在几十秒内手工改回旧版本。
      `gui/main_window` 在窗口稳定运行 BACKUP_CLEANUP_DELAY_MS 之后(以及正常关窗
      时)调用这里, 那一刻才谈得上"更新确实成功了"。
    ★ 顺带收 `_update.bat`: 启动时它还在运行(不能删), 此刻必然已经跑完。
    """
    import glob as _glob
    root = _app_root(app_dir)
    if not root:
        return []
    cleaned = []
    keep_pkg = _pending_update_package(root)
    for name in _LEFTOVER_LATE:
        # 已校验、待安装: zip 留给用户重试; 解压暂存也留着 —— 可能正被重装线程使用
        if keep_pkg and name in ("_update_download.zip", "_update_extracted"):
            continue
        if _remove(os.path.join(root, name)):
            cleaned.append(name)
    for p in _glob.glob(os.path.join(root, _LEFTOVER_GLOB)):
        if _remove(p):
            cleaned.append(os.path.basename(p))
    if cleaned:
        log.info(f"[初始化] 已清理更新残渣: {', '.join(cleaned)}")
    return cleaned


def _app_root(app_dir=None):
    """程序目录: 显式给了就用它; 否则仅打包环境可从 sys.executable 推出。

    ★ 开发环境**不返回**项目根 —— 免得脚本/测试"顺手"删掉仓库里的文件
      (与 cleanup_update_leftovers 同样的保守策略)。
    """
    env_data = os.environ.get("AUTOTEST_DATA_DIR", "").strip()
    exe = os.path.basename(sys.executable or "").lower()
    packaged = (getattr(sys, "frozen", False)
                or not exe.startswith(("python", "pytest")))
    if app_dir:
        root = os.path.abspath(app_dir)
    elif env_data:
        root = os.path.abspath(env_data)
    elif packaged:
        root = os.path.dirname(os.path.abspath(sys.executable))
    else:
        return ""
    return root if root and os.path.isdir(root) else ""


def _remove(path):
    import shutil
    if not os.path.exists(path):
        return False
    try:
        if os.path.isdir(path):
            shutil.rmtree(path, ignore_errors=True)
        else:
            os.remove(path)
        return not os.path.exists(path)
    except OSError:
        return False


@idle.gated("清理更新残留", empty=list)
def cleanup_update_leftovers(app_dir=None):
    """清掉上次更新中断留下的残留; 返回清理掉的条目。

    ★ 正常情况下更新 bat 自己会清; 但杀软可能短暂锁定导致残留 —— 启动时再兜一道。
      `*.exe.bak` 与 `_update.bat` **不在这里**(见 _UPDATE_LEFTOVERS 的说明),
      它们由 cleanup_old_backup() 在跑稳之后收。任何失败都吞掉。
    """
    # ★ app_dir 必须单独判断 —— 写成 `app_dir or X if frozen else ""` 会被解析成
    #   `(app_dir or X) if frozen else ""`: 未打包时 app_dir 被整个丢掉, 清理落空
    root = _app_root(app_dir)
    if not root:
        return []
    keep_pkg = _pending_update_package(root)
    cleaned = [name for name in _UPDATE_LEFTOVERS
               if not (keep_pkg and name == "_update_download.zip")
               and _remove(os.path.join(root, name))]
    if not keep_pkg:
        # 没有待安装的包: 状态文件已无意义(上次更新已成功或包已损坏/丢失)
        try:
            from core import updater
            if updater.clear_update_state(root):
                cleaned.append(updater.UPDATE_STATE)
        except Exception:
            pass
    if cleaned:
        log.info(f"[初始化] 已清理上次更新的残留: {', '.join(cleaned)}")
    return cleaned


def _is_packaged():
    """是否是打包后的程序(PyInstaller / Nuitka), 而不是 python.exe 跑源码.

    ★ Nuitka standalone 不保证 sys.frozen=True, 但它跑的是 main.exe 而不是
      python.exe —— 用解释器名兜住, 避免把开发环境当成打包环境。
    """
    if getattr(sys, "frozen", False):
        return True
    exe = os.path.basename(sys.executable or "").lower()
    return not exe.startswith(("python", "pytest"))


def bundled_root():
    """随包资源所在目录: 打包后是 `<_internal>`, 开发环境是项目根。"""
    exe = os.path.basename(sys.executable or "").lower()
    packaged = (getattr(sys, "frozen", False)
                or not exe.startswith(("python", "pytest")))
    if packaged:
        return getattr(sys, "_MEIPASS", "") or os.path.dirname(
            os.path.abspath(sys.executable))
    return os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def ensure_data_dirs(app_dir=None, data_dir=None):
    """铺出首次运行所需的程序资源; 返回铺出去的文件列表(便于日志/测试)。

    任何失败都只记日志、不抛 —— 初始化不该拦住程序启动。
    """
    from core.driver import DATA_DIR
    src_root = os.path.abspath(app_dir or bundled_root())
    dst_root = os.path.abspath(data_dir or DATA_DIR)
    seeded = []

    # ★ 补 update 段必须在"开发环境提前返回"**之前**做: 它针对的正是**老配置文件**,
    #   而开发环境的 config.yaml 往往就是那个老文件 —— 放到后面会被跳过
    #   (实测踩过: 日志说补了, 实际文件里还是没有, 检查更新仍报"未启用")。
    try:
        _ensure_update_section(os.path.join(dst_root, _CONFIG_TARGET))
    except Exception as e:
        log.warning(f"[初始化] 补 update 段失败(忽略): {e}")

    # ★ config.yaml 的生成必须在"开发环境提前返回"之前(用户 2026-12-02):
    #   Nuitka standalone 下 bundled_root 与 DATA_DIR 都是 exe 目录, 提前返回会
    #   跳过生成, 更新检查因缺 config/config.yaml 直接失败。
    #   但**开发环境**(python.exe 跑源码)仍保持 no-op —— 那里源/目标同目录,
    #   不能因为缺 config.yaml 就往项目里生成一份(测试也依赖这个语义)。
    cfg_dst = os.path.join(dst_root, _CONFIG_TARGET)
    same_root = os.path.normcase(src_root) == os.path.normcase(dst_root)
    if (not same_root or _is_packaged()) and not os.path.exists(cfg_dst):
        tpl = os.path.join(dst_root, _CONFIG_TEMPLATE)
        if not os.path.isfile(tpl):
            tpl = os.path.join(src_root, _CONFIG_TEMPLATE)
        if os.path.isfile(tpl):
            try:
                os.makedirs(os.path.dirname(cfg_dst), exist_ok=True)
                shutil.copy2(tpl, cfg_dst)
                seeded.append(_CONFIG_TARGET)
                log.info(f"[初始化] 已从模板生成 {_CONFIG_TARGET}(请在界面里填好设备与 APP)")
            except OSError as e:
                log.warning(f"[初始化] 生成 {_CONFIG_TARGET} 失败: {e}")

    # 开发环境: 源就是目标所在目录, 没什么可铺的
    if os.path.normcase(src_root) == os.path.normcase(dst_root):
        return seeded

    for rel_src, rel_dst in _SEED_FILES:
        src = os.path.join(src_root, rel_src)
        dst = os.path.join(dst_root, rel_dst)
        if not os.path.isfile(src) or os.path.exists(dst):
            continue                     # 源没有 / 目标已存在(用户可能改过) -> 不动
        try:
            os.makedirs(os.path.dirname(dst), exist_ok=True)
            shutil.copy2(src, dst)
            seeded.append(rel_dst)
        except OSError as e:
            log.warning(f"[初始化] 复制 {rel_dst} 失败(忽略): {e}")

    # 机器人事件库: 首次运行整个铺出; 已有库只补包里新增的事件, 本地已有的
    # (通常刚从真机读到, 语音号/灯效更准)不覆盖
    try:
        if _merge_event_library(src_root, dst_root):
            seeded.append(_EVENT_LIBRARY)
    except Exception as e:
        log.warning(f"[初始化] 合并机器人事件库失败(忽略): {e}")

    # 默认用例/模板: 逐文件"缺才补" —— 用户删了某个默认用例, 下次启动会回来;
    # 用户改过的文件永不被覆盖
    for rel_dir in _SEED_DIRS:
        src_dir = os.path.join(src_root, rel_dir)
        if not os.path.isdir(src_dir):
            continue
        for base, _dirs, files in os.walk(src_dir):
            for fn in files:
                src = os.path.join(base, fn)
                # ★ 相对 src_dir(而不是 src_root): 否则目标会变成
                #   Test_cases/Test_cases/...(双重前缀), 铺错位置
                rel = os.path.relpath(src, src_dir)
                dst = os.path.join(dst_root, rel_dir, rel)
                if os.path.exists(dst):
                    continue
                try:
                    os.makedirs(os.path.dirname(dst), exist_ok=True)
                    shutil.copy2(src, dst)
                    seeded.append(os.path.join(rel_dir, rel))
                except OSError as e:
                    log.warning(f"[初始化] 铺默认文件 {rel} 失败(忽略): {e}")

    if seeded:
        log.info(f"[初始化] 首次运行, 已铺出: {', '.join(seeded)}")
    return seeded


def _merge_event_library(src_root, dst_root):
    """把包里的事件库合并到数据目录; 返回是否写了文件。

    规则(用户 2026-12-08 "事件库跟着工具走并更新"):
      - 本地没有 -> 整份铺出;
      - 本地已有 -> **只补**包里多出来的事件, 同名的本地值(刚从真机读到的语音号/
        灯效)保持不动;
      - 任一方 JSON 损坏 -> 什么都不做(不拿默认库覆盖用户可能手工改过的文件)。
    """
    import json
    src = os.path.join(src_root, _EVENT_LIBRARY)
    dst = os.path.join(dst_root, _EVENT_LIBRARY)
    if not os.path.isfile(src):
        return False
    try:
        with open(src, encoding="utf-8") as f:
            shipped = json.load(f)
    except (OSError, ValueError):
        return False
    shipped_events = shipped.get("events") if isinstance(shipped, dict) else None
    if not isinstance(shipped_events, dict):
        return False

    if not os.path.exists(dst):
        os.makedirs(os.path.dirname(dst), exist_ok=True)
        shutil.copy2(src, dst)
        return True

    try:
        with open(dst, encoding="utf-8") as f:
            local = json.load(f)
    except (OSError, ValueError):
        return False
    local_events = local.get("events") if isinstance(local, dict) else None
    if not isinstance(local_events, dict):
        return False
    added = [name for name in shipped_events if name not in local_events]
    if not added:
        return False
    for name in added:
        local_events[name] = shipped_events[name]
    tmp = dst + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(local, f, ensure_ascii=False, indent=1)
    os.replace(tmp, dst)
    log.info(f"[初始化] 机器人事件库补充 {len(added)} 个事件")
    return True


def _ensure_update_section(cfg_path):
    """config.yaml 里没有 update 段时, 追加一段默认的。

    ★ 为什么必须补: 自动更新的全部配置(仓库/分支/检查周期)都在这段里, 而它是后来
      才加进模板的 —— 老用户的 config.yaml 早就生成好了、没有这一段, 于是
      "检查更新"会静默返回"未启用自动更新", 用户以为功能坏了(实测遇到)。
      ★ 文本级追加而不是 yaml.safe_dump 重写: 保住用户自己的注释与排版。
      已有该段就一个字都不动(哪怕用户改过内容)。
    ★ 必须走 core.driver.atomic_write(先写临时文件再 os.replace): 直接 `open(w)`
      会**立刻截断**用户的 config.yaml, 写到一半进程被杀(或磁盘满)就只剩半截 ——
      而它含设备序列号等, 被 .gitignore 忽略、丢了只能手工重建。
    """
    if not os.path.isfile(cfg_path):
        return False
    try:
        with open(cfg_path, encoding="utf-8", newline="") as f:
            text = f.read()
    except OSError:
        return False
    if re.search(r"^update:", text, re.M):
        return False                      # 已有 -> 不动
    eol = "\r\n" if "\r\n" in text else "\n"
    block = (
        f"{eol}# ── OTA 自动更新 ──{eol}"
        f"# repository 留空 = 不检查更新。填 GitHub 的 owner/repo 即启用:{eol}"
        f"# 启动后自动检查一次, 之后每 8 小时一次(执行用例期间不检测)。{eol}"
        f"update:{eol}"
        f"  enabled: true{eol}"
        f'  repository: "Liu-wang-cheng/APP_AutoTest"{eol}'
        f'  branch: "master"{eol}'
        f'  version_file: "version.json"{eol}'
        f"  check_interval_hours: 8{eol}"
    )
    from core.driver import atomic_write
    atomic_write(cfg_path, text.rstrip("\r\n") + eol + block)
    log.info("[初始化] config.yaml 缺少 update 段, 已补上默认配置(自动更新启用)")
    return True


#: 调试图片的封顶策略(用户要求 2026-10-11: "测试的调试图片也要限制一下")
#: 每次真机运行都会往 Test_img/debug/ 存对比范围预览图这类排查产物 ——
#: 长期跑下来会慢慢堆满盘(打包版没有测试期那套清理)。
DEBUG_KEEP_PER_DIR = 200          # 每个子目录最多留最新的 200 个文件
DEBUG_MAX_TOTAL_MB = 300          # 整个 debug 目录最多占 300MB(超了按最旧优先删)
#: 「预览对比范围」的标注图(Test_img/debug/compare_preview/): 每点一次存一张, 只在
#: **写新图时**循环覆盖(用户 2026-10-15: "对比范围预览图的数量是不是也没做限制") ——
#: 以前只有启动时那趟 debug 扫描按"每目录 200 个"兜底, 一次编辑会话连点几十次预览
#: 就会攒几十张(而且没有哪张是看得完的: 图当场就在弹窗里看过了)。
PREVIEW_KEEP = 20

#: 2.0.21 起不再写的**历史目录**(用户 2026-10-15: "失败截图统一存用例失败时的那一张,
#: 并且和测试步骤截图放同一个目录, 其他的什么失败时序和失败步骤都不需要了" +
#: "把点击的标注图直接替换步骤截图统一放在测试步骤截图的目录中"):
#:   · clicks/    —— 模板点击标记的第二份副本(现在直接画在步骤截图上);
#:   · failures/ —— 失败截图/时序证据(现在失败图就在用例自己的截图目录里)。
#: 两者都只剩同画面的重复图, 启动清理时整棵删掉(按个数封顶收不掉: 文件太少)。
LEGACY_DUP_DIRS = ("clicks", "failures")


def _debug_entries(debug_dir):
    """[(mtime, size, path)] —— debug 目录下所有文件(含子目录)"""
    out = []
    for root, _dirs, files in os.walk(debug_dir):
        for fn in files:
            p = os.path.join(root, fn)
            try:
                st = os.stat(p)
            except OSError:
                continue
            out.append((st.st_mtime, st.st_size, p))
    return out


@idle.gated("调试产物封顶", empty=(0, 0))
def prune_debug_artifacts(app_dir=None, keep_per_dir=DEBUG_KEEP_PER_DIR,
                          max_total_mb=DEBUG_MAX_TOTAL_MB):
    """给调试产物封顶: 每个子目录只留最新的 N 个, 整体超过上限时按最旧优先删。

    返回 (删掉的文件数, 释放的字节数)。任何异常都吞掉 —— 清理绝不能影响启动。

    ★ 为什么要它: 对比范围预览图这类排查产物落在 Test_img/debug/ 下; 跑几个月能堆到
      几个 GB, 而它们只是**排查用**的中间产物。测试期有 conftest 每轮清, 打包版没有
      —— 这里补上。(失败截图不在这里: 它在用例自己的截图目录里, 随用例截图一起循环。)
    """
    root = _app_root(app_dir)
    if not root:
        return 0, 0
    debug_dir = os.path.join(root, "Test_img", "debug")
    if not os.path.isdir(debug_dir):
        return 0, 0
    try:
        entries = _debug_entries(debug_dir)
        doomed = []
        # ① 每个目录只留最新 keep_per_dir 个
        by_dir = {}
        for mt, size, p in entries:
            by_dir.setdefault(os.path.dirname(p), []).append((mt, size, p))
        for _d, items in by_dir.items():
            items.sort(reverse=True)                  # 新 → 旧
            doomed.extend(items[keep_per_dir:])
        # ② 整体体积超上限 → 按最旧优先继续删(不算已判死的)
        dead = {p for _mt, _s, p in doomed}
        total = sum(s for _mt, s, _p in entries if _p not in dead)
        if total > max_total_mb * 1024 * 1024:
            for mt, size, p in sorted(entries, key=lambda x: x[0]):   # 旧 → 新
                if total <= max_total_mb * 1024 * 1024:
                    break
                if p in dead:
                    continue
                dead.add(p)
                total -= size
        freed = n = 0
        for _mt, size, p in entries:
            if p in dead and _remove(p):
                n += 1
                freed += size
        # 顺手收掉空目录
        for root2, dirs, files in os.walk(debug_dir, topdown=False):
            if root2 != debug_dir and not os.listdir(root2):
                try:
                    os.rmdir(root2)
                except OSError:
                    pass
        # ★ 历史遗留的**重复图**目录整棵删掉(用户 2026-10-15: "看下截图中还有重复的吗"):
        #   2.0.20 及更早会把每次模板点击再存一份到 Test_img/debug/clicks/ —— 同一张
        #   画面在"步骤截图"里已经有一份带标记的了。新版本不再写它, 老装机的残留顺手收掉
        #   (按个数封顶收不掉: 那目录只有几张, 永远不到 200)。
        for legacy in LEGACY_DUP_DIRS:
            old = os.path.join(debug_dir, legacy)
            if os.path.isdir(old):
                n2, b2 = _tree_size(old)
                if _rm_tree(old):
                    n += 1 + n2
                    freed += b2
                    log.info(f"[初始化] 清理旧版重复图目录: {old}")
        if n:
            log.info(f"[初始化] 调试产物封顶: 删除 {n} 个旧文件, 释放 {freed / 1048576:.0f}MB")
        return n, freed
    except Exception as e:          # 清理失败绝不能影响启动
        log.debug(f"[初始化] 调试产物清理跳过: {e}")
        return 0, 0


#: 「跑出来的产物」封顶策略(用户要求 2026-10-12: "如何确保不会越来越大")
SCREENSHOT_KEEP_RUNS = 3          # 每个用例保留最近 3 次**运行**的截图(用户 2026-10-14:
                                  # 一次点「运行」即使跑多轮也只算一次运行)
SCREENSHOT_MAX_TOTAL_MB = 1024    # 所有用例截图目录合计上限(超了按最旧优先删)
REPORT_KEEP = 20                  # 最多保留多少份报告


def _rm_tree(path):
    try:
        shutil.rmtree(path, ignore_errors=True)
        return not os.path.exists(path)
    except Exception:
        return False


@idle.gated("运行产物封顶", empty=(0, 0, 0))
def prune_run_artifacts(app_dir=None, keep_runs=None, max_total_mb=None,
                        report_keep=None):
    """给"跑出来的产物"封顶: 用例截图按执行次数保留 + 报告按份数保留。

    返回 (删掉的目录数, 删掉的文件数, 释放字节数)。任何异常都吞掉(绝不影响启动)。
    ★ 这一趟要走遍 Test_cases 下所有组的 screenshots 树并逐个 stat, 是最重的清理 ——
      正在执行用例时整个推迟(装饰器)。

    ★ 为什么需要(2026-10-12 用户问"如何确保不会越来越大"): 每次点击都会留一张带标记的
      截图(1080x1920 PNG ≈ 340KB), 一个用例一轮十几张 —— 不封顶的话一个月能堆几十 GB。
      策略(只删**可以重跑出来的**东西, 绝不碰用例/模板/配置/备份):
        · Test_cases/<组>/screenshots/<每次执行一个目录> → 每个用例保留最近 N 次;
          所有用例合计超过上限时, 按目录时间最旧优先整目录删。
        · reports/ 下: 报告文件保留最近 N 份。

    ★ 失败截图不再单独封顶(用户 2026-10-15): 它就存在用例自己的截图目录里, 随
      "每个用例保留最近 N 次运行"一起循环覆盖 —— 不再有 Test_img/debug/failures/。
    """
    # ★ 阈值在**调用时**读取(不是写进默认参数): 默认参数在导入时就绑定了, 改不动,
    #   测试/调优都没法覆盖。
    keep_runs = SCREENSHOT_KEEP_RUNS if keep_runs is None else keep_runs
    max_total_mb = SCREENSHOT_MAX_TOTAL_MB if max_total_mb is None else max_total_mb
    report_keep = REPORT_KEEP if report_keep is None else report_keep
    root = _app_root(app_dir)
    if not root:
        return 0, 0, 0
    # ★ 顺带把 Test_img/debug(模板点击标记等排查产物)也封顶 —— 同一个入口, 启动跑一次
    prune_debug_artifacts(app_dir)
    dirs_removed = files_removed = freed = 0
    try:
        # ── ① 用例截图: 每次执行一个目录(可能叫 "用例名-第N次", 也可能是老版的 "用例名") ──
        shot_dirs = []
        cases_root = os.path.join(root, "Test_cases")
        for group in (os.listdir(cases_root) if os.path.isdir(cases_root) else []):
            gdir = os.path.join(cases_root, group, "screenshots")
            if not os.path.isdir(gdir):
                continue
            # 目录名形如 "<用例名>-第N次"(2.0.6 起); 老版只有 "<用例名>" → 两者都按用例分组
            by_case = {}
            for name in os.listdir(gdir):
                p = os.path.join(gdir, name)
                if os.path.isdir(p):
                    case = _shot_case_of(name)
                    by_case.setdefault(case, []).append(p)
            for plist in by_case.values():
                plist.sort(key=os.path.getmtime, reverse=True)     # 新 → 旧
                # ★ 保留单位是**运行**(2026-10-14): 一次点「运行」跑 R 轮 = R 个目录
                #   同属一组**整组保留**, 只算一次 —— 按轮次号回到 1 分组
                #   (见 group_runs_newest_first)
                runs = group_runs_newest_first(plist)
                for group in runs[keep_runs:]:
                    for old_run in group:                          # 整组删除
                        n, b = _tree_size(old_run)
                        if _rm_tree(old_run):
                            dirs_removed += 1
                            files_removed += n
                            freed += b
                # 容量兜底要统计的是**存活**目录 = 保留组里的全部目录(含多轮)
                shot_dirs.extend(p for g in runs[:keep_runs]
                                 for p in g if os.path.isdir(p))
        # ② 总容量兜底: 超上限 → 按目录时间最旧优先整目录删
        total = sum(_tree_size(p)[1] for p in shot_dirs)
        if total > max_total_mb * 1024 * 1024:
            for p in sorted(shot_dirs, key=lambda x: os.path.getmtime(x)):   # 旧→新
                if total <= max_total_mb * 1024 * 1024:
                    break
                n, b = _tree_size(p)
                if _rm_tree(p):
                    dirs_removed += 1
                    files_removed += n
                    freed += b
                    total -= b
        # ── ③ 报告文件: 按分类目录各自保留最近 N 份（用户 2026-11-26） ──
        from core.driver import REPORT_SUBDIRS
        rep_root = os.path.join(root, "reports")
        # 自动化/故障/历史根目录：各自保留 report_keep 份 xlsx
        for rep_dir in (os.path.join(rep_root, REPORT_SUBDIRS["automation"]),
                        os.path.join(rep_root, REPORT_SUBDIRS["fault"]),
                        rep_root):
            if not os.path.isdir(rep_dir):
                continue
            reports = [os.path.join(rep_dir, f)
                       for f in os.listdir(rep_dir)
                       if f.lower().endswith((".xlsx", ".xls"))]
            reports.sort(key=lambda x: os.path.getmtime(x), reverse=True)
            for old in reports[report_keep:]:
                if _remove(old):
                    files_removed += 1
                    freed += _file_size(old)
        # 续航：运行目录 + Excel 各保留 10 份（与 prune_runs 一致）
        end_dir = os.path.join(rep_root, REPORT_SUBDIRS["endurance"])
        if os.path.isdir(end_dir):
            runs = [os.path.join(end_dir, n) for n in os.listdir(end_dir)
                    if os.path.isdir(os.path.join(end_dir, n))
                    and n.startswith(("endurance_", "endurance_suite_",
                                      "shutdown_"))]
            runs.sort(key=os.path.getmtime, reverse=True)
            for old in runs[10:]:
                n, b = _tree_size(old)
                if _rm_tree(old):
                    dirs_removed += 1
                    files_removed += n
                    freed += b
            xlsx = [os.path.join(end_dir, f) for f in os.listdir(end_dir)
                    if f.lower().endswith((".xlsx", ".xls"))]
            xlsx.sort(key=os.path.getmtime, reverse=True)
            for old in xlsx[10:]:
                if _remove(old):
                    files_removed += 1
                    freed += _file_size(old)
        # 循环清扫：结果目录保留 10 次
        loop_dir = os.path.join(rep_root, REPORT_SUBDIRS["loop"])
        if os.path.isdir(loop_dir):
            runs = [os.path.join(loop_dir, n) for n in os.listdir(loop_dir)
                    if os.path.isdir(os.path.join(loop_dir, n))
                    and n.startswith("loop_")]
            runs.sort(key=os.path.getmtime, reverse=True)
            for old in runs[10:]:
                n, b = _tree_size(old)
                if _rm_tree(old):
                    dirs_removed += 1
                    files_removed += n
                    freed += b
        # 日志/CI 产物：保留最近 50 个文件(统一在程序根 log/ 下)
        log_dir = os.path.join(root, "log")
        if os.path.isdir(log_dir):
            logs = [os.path.join(log_dir, f) for f in os.listdir(log_dir)
                    if os.path.isfile(os.path.join(log_dir, f))]
            logs.sort(key=os.path.getmtime, reverse=True)
            for old in logs[50:]:
                if _remove(old):
                    files_removed += 1
                    freed += _file_size(old)
        if files_removed or dirs_removed:
            log.info(f"[清理] 运行产物封顶: 删 {dirs_removed} 个旧截图目录 / {files_removed} 个文件, "
                     f"释放 {freed / 1048576:.0f}MB")
        return dirs_removed, files_removed, freed
    except Exception as e:          # 清理失败绝不能影响启动
        log.debug(f"[清理] 运行产物封顶跳过: {e}")
        return dirs_removed, files_removed, freed


def _file_size(p):
    try:
        return os.path.getsize(p)
    except OSError:
        return 0


def _tree_size(path):
    """(文件数, 总字节)"""
    n = size = 0
    for r, _d, files in os.walk(path):
        for f in files:
            n += 1
            size += _file_size(os.path.join(r, f))
    return n, size


def keep_newest(paths, keep):
    """只保留最新 keep 个(按 mtime), 其余删掉 —— 返回 (删了几个, 释放多少字节)。

    ★ "到上限就循环覆盖"是**写的时候**做的(见下面三个 trim_*): 启动时那一次只是兜底 ——
      否则一次长时间运行里连着失败几十次, 图片会先涨过上限、等到下次启动才被清掉。
    """
    removed = freed = 0
    for p in sorted(paths, key=lambda x: os.path.getmtime(x), reverse=True)[keep:]:
        size = _tree_size(p)[1] if os.path.isdir(p) else _file_size(p)
        if _rm_tree(p) if os.path.isdir(p) else _remove(p):
            removed += 1
            freed += size
    return removed, freed


def _round_of(dirname):
    """截图目录名 → 轮次号(第N次的 N); 无轮次号(老式裸名)返回 None"""
    m = re.search(r"_r\d{8}_\d{6}_第(\d+)次$", dirname)
    if m:
        return int(m.group(1))
    stem, sep, tail = dirname.rpartition("-第")
    if sep and tail.endswith("次") and tail[:-1].isdigit():
        return int(tail[:-1])
    return None


_RUN_TAG_RE = re.compile(r"_r(\d{8}_\d{6})_第\d+次$")


def _run_tag_of(dirname):
    """截图目录名 → 运行标签(r 后的 14 位时间戳); 旧式目录返回 None"""
    m = _RUN_TAG_RE.search(dirname)
    return m.group(1) if m else None


def group_runs_newest_first(dirs):
    """把同用例的截图目录按**运行**分组(用户 2026-10-14: 一次点「运行」跑多轮
    = 多个目录共用一个运行标签 = 一组, **整组保留/整组删除**)。

    dirs 需已按 mtime 新→旧排序。分组依据 = 运行标签(_r<时间戳>_第N次);
    旧式目录(无标签)各自成组 —— 它们之间无法区分运行, 让循环覆盖逐个淘汰。
    返回组列表(组间新→旧, 组内也新→旧)。
    """
    groups, index = [], {}
    for p in dirs:
        tag = _run_tag_of(os.path.basename(p)) or f"__legacy_{os.path.basename(p)}"
        if tag not in index:
            index[tag] = len(groups)
            groups.append([])
        groups[index[tag]].append(p)
    return groups


def keep_newest_runs(dirs, keep):
    """循环覆盖: 只保留最近 keep 次**运行**的目录, 更旧的一组整组删除。

    返回 (删除目录数, 释放字节)。dirs 需为同用例的目录(新→旧由内部排序)。
    """
    dirs = sorted(dirs, key=os.path.getmtime, reverse=True)   # 新 → 旧
    groups = group_runs_newest_first(dirs)
    to_delete = [p for g in groups[keep:] for p in g]
    freed = 0
    for p in to_delete:
        freed += _tree_size(p)[1]
        _rm_tree(p)
    return len(to_delete), freed


def _shot_case_of(name):
    """截图目录名 → 用例键。三种形态都认:
    「用例名_r<标签>_第N次」(现行, 2026-10-14 起按运行分目录) /
    「用例名-第N次」(2.0.8~2.0.13) / 「用例名-N」(2.0.7 短暂用过)。"""
    m = _RUN_TAG_RE.search(name)
    if m:
        return name[:m.start()]
    stem, sep, tail = name.rpartition("-第")
    if sep and tail.endswith("次") and tail[:-1].isdigit():
        return stem
    stem, sep, tail = name.rpartition("-")
    if sep and tail.isdigit():
        return stem
    return name


@idle.gated(lambda shots_dir, case_name="", keep=None:
            f"截图循环({case_name or '全部'})", empty=(0, 0))
def trim_case_screenshots(shots_dir, case_name="", keep=None):
    """某个用例的截图: 只留最新 N 次执行的目录(每次执行结束后调用 → 循环覆盖)

    ★ defer 名里带用例键(审查 2026-10-12): 一轮跑 N 个用例就调 N 次, 写死"截图循环"
      会被去重成只剩第一个用例, 其余用例的封顶被静默丢弃。
    """
    keep = SCREENSHOT_KEEP_RUNS if keep is None else keep
    if not shots_dir or not os.path.isdir(shots_dir):
        return 0, 0
    dirs = []
    for name in os.listdir(shots_dir):
        p = os.path.join(shots_dir, name)
        if os.path.isdir(p) and (not case_name or _shot_case_of(name) == case_name):
            dirs.append(p)
    n, freed = keep_newest_runs(dirs, keep)
    if n:
        log.info(f"[清理] 截图循环: {case_name or '全部用例'} 删最旧 {n} 次, "
                 f"释放 {freed / 1048576:.1f}MB")
    return n, freed
