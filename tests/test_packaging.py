# -*- coding: utf-8 -*-
"""打包准备(阶段 1)的守护: 版本号单一真源 / 程序目录与数据目录拆分 / 自动备份。

这三件都是"为了能打包发布并做 OTA"才引入的 —— 它们的共同风险是**悄悄改变现有
行为**(路径解析)或**悄悄不生效**(备份没做、版本号读不到)。所以逐条钉住。
"""
import os
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

ROOT = str(Path(__file__).resolve().parent.parent)


# ── 版本号: OTA 的比较基准 ──

def test_version_parse_tolerates_garbage():
    """远程版本串是**外部数据**, 解析必须容错而不是抛异常。

    抛了就会打断整个"检查更新"流程 —— 一个畸形版本号不该让更新功能瘫痪。
    """
    from core.version import parse
    assert parse("1.2.3") == (1, 2, 3)
    assert parse("v1.2") == (1, 2)
    assert parse("") == (0,)
    assert parse(None) == (0,)
    assert parse("1.2-beta") == (1, 2)      # 后缀截断
    assert parse("垃圾") == (0,)


@pytest.mark.parametrize("remote,local,want", [
    ("1.1", "1.0", True),
    ("1.0", "1.0", False),
    ("1.0", "1.1", False),      # 远程比本地旧 -> 不算更新
    ("1.2.0", "1.2", False),    # 补零后相等 -> 不算更新(否则会反复提示更新)
    ("1.2.1", "1.2", True),
    ("2.0", "1.9.9", True),
    ("", "1.0", False),
    (None, "1.0", False),
])
def test_version_is_newer(remote, local, want):
    from core.version import is_newer
    assert is_newer(remote, local) is want


def test_gui_title_uses_core_version():
    """★ 版本号必须单一真源: GUI 显示的就是 core.version 里的那个值。

    回归守护: 版本号原先硬编码在 gui/main_window.py, 而 OTA 要在**不导入 PySide6**
    的前提下读到它(更新器/打包脚本不该为了一个字符串拖上一整份 Qt)。两处各写一份,
    迟早改了一处忘了另一处 —— 那会让"检查更新"永远判断错。
    """
    from core import version
    import gui.main_window as mw
    assert mw.APP_VERSION == version.__version__


# ── 程序目录 / 用户数据目录拆分 ──

def test_dirs_identical_in_dev_env():
    """★ 未打包时三者都是项目根 —— 这次拆分对现有使用必须**零影响**

    注: 这里不比对 CONFIG_PATH —— 它已被 conftest 的 _isolate_config_file 指向
    临时副本(那是有意的隔离), 比对它会变成在测隔离夹具而不是在测本模块。
    """
    from core.driver import APP_DIR, BASE_DIR, DATA_DIR
    assert APP_DIR == DATA_DIR == BASE_DIR == ROOT


def test_resolve_dirs_uses_exe_dir_when_frozen(monkeypatch, tmp_path):
    """★ 打包后必须取 exe 所在目录, **不能**用 __file__ 推。

    PyInstaller 把代码收在 _internal/ 下, __file__ 指向 _internal/core/driver.py,
    推出的是 _internal/ 而不是 exe 旁边 —— 于是既找不到用户的 config/ 也找不到
    Test_cases/。这里用 sys.frozen + sys.executable 模拟打包环境。
    """
    from core.driver import _resolve_dirs
    exe = tmp_path / "AutoTest.exe"
    exe.write_bytes(b"")
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "executable", str(exe))
    app_dir, data_dir = _resolve_dirs()
    assert app_dir == str(tmp_path)
    assert data_dir == str(tmp_path)


def test_user_data_paths_cover_all_user_data():
    """★ OTA 靠这份清单决定"更新时什么不能碰", 漏一项那类数据就会被覆盖。

    config.yaml 尤其要命: 它被 gitignore 忽略、没有版本保护, 丢了只能手工重建。
    """
    from core.driver import USER_DATA_PATHS
    need = {"config/config.yaml", "Test_cases", "Test_preconditions",
            "Test_img"}
    missing = need - set(USER_DATA_PATHS)
    assert not missing, f"这些用户数据没被保护, OTA 更新会覆盖它们: {missing}"
    # locators.yaml / config.example.yaml 是随版本走的程序资源, 不该被保护
    # (否则它们的修 bug 就永远发不出去)
    assert "config/locators.yaml" not in USER_DATA_PATHS


# ── OTA 的 GUI 接入 ──

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")


@pytest.fixture(scope="module")
def qapp():
    pytest.importorskip("PySide6")
    from PySide6.QtWidgets import QApplication
    return QApplication.instance() or QApplication([])


@pytest.fixture
def win(qapp, monkeypatch, tmp_path):
    """真实的 MainWindow(用于验证装配/按钮状态)。

    ★ 必须 stub DeviceScanThread: 真实版要跑 adb 子进程(最坏 30s)并留一个后台
      QThread; 这些测试建的窗口不会真的被销毁, 残留线程/定时器会污染**后面**的
      测试 —— 实测: 与 test_preconditions.py 一起跑时, 后者会卡死在一个
      再普通不过的对话框用例上(单独跑却通过)。
    ★ 同时停掉 _update_timer, 避免每 8 小时的定时器在测试期间触发真实网络检查。
    """
    from PySide6.QtCore import QObject, Signal

    import gui.main_window as mw
    monkeypatch.setattr(mw, "CASES_DIR", str(tmp_path / "Test_cases"), raising=False)
    monkeypatch.setattr(mw, "load_config", lambda: {"app": {}, "device": {}},
                        raising=False)

    class _NoScan(QObject):
        done = Signal(list, str)

        def __init__(self, *a, **k):
            super().__init__()

        def start(self):
            pass

    monkeypatch.setattr(mw, "DeviceScanThread", _NoScan)
    w = mw.MainWindow()
    w._update_timer.stop()
    w._first_check_timer.stop()      # 别让"启动 3 秒后检查"在测试期间触发真实网络
    # 真发检查已由 tests/conftest.py 的 _no_real_update_check 在**类**上统一拦住
    # (需要真实实现的用例自己置 _allow_real_check=True) —— 这里不再重复 stub,
    # 否则实例级 stub 会盖住那个开关。
    yield w
    w.worker = None
    w.close()
    # ★ 彻底销毁 + 排空事件队列: close() 只是隐藏窗口, 对象本身(以及它身上的定时器、
    #   信号连接)还在。这些窗口累积下来, 残留回调会在**后面测试**的 processEvents
    #   里被派发, 把不相干的用例拖死(实测: 与 test_preconditions 同跑时, 后者卡在
    #   一个普通对话框用例上; 单个跑却通过)。
    w.deleteLater()
    from PySide6.QtWidgets import QApplication as _QApp
    _app = _QApp.instance()
    if _app is not None:
        for _ in range(3):
            _app.processEvents()


def test_update_timer_period_follows_config(win, monkeypatch):
    """★ 每 8 小时自动检测: 周期取自配置(默认 8 小时), 不是写死的"""
    from core import updater
    assert win._update_timer.interval() == \
        int(updater.CHECK_INTERVAL_HOURS * 3600 * 1000), "默认应为 8 小时"

    # 配置里改成 2 小时 -> 新窗口的周期跟着变
    import gui.main_window as mw
    monkeypatch.setattr(mw, "load_config",
                        lambda: {"update": {"check_interval_hours": 2}}, raising=False)
    w2 = mw.MainWindow()
    try:
        assert w2._update_timer.interval() == 2 * 3600 * 1000
    finally:
        w2.close()


def test_check_skipped_while_running_cases(win, monkeypatch):
    """★ 用例执行期间**不检测**新版本(用户明确要求) —— 不建线程、不发请求"""
    started = []
    import gui.main_window as mw

    # 这个用例要测**真实**的 _check_update_now, 而 conftest 在类上 stub 了它
    # (防测试期真联网) —— 打开它提供的开关即可(见 tests/conftest.py)
    win._allow_real_check = True

    class _FakeThread:
        def __init__(self, *a, **k):
            started.append(1)
    monkeypatch.setattr(mw, "UpdateCheckThread", _FakeThread)

    win.worker = object()          # 模拟"正在跑用例"
    try:
        win._check_update_now()
    finally:
        # ★ 必须清掉: 否则 teardown 的 close() 会因为它弹「正在执行,停止并退出?」
        #   的**模态**对话框 —— 断言一旦失败就会挂死(踩过)
        win.worker = None
    assert started == [], "执行用例期间不该发起检查"

    win._check_update_now()
    assert started == [1], "空闲时应该发起检查"


def _capture_dialogs(win, monkeypatch):
    """把更新弹窗换成记录器。

    ★ 必须拦: _update_message 内部是**模态** box.exec(), 测试里没有真人点按钮,
      真跑就会一直等 —— 一旦漏拦, 整个测试进程挂死(踩过两次)。
    返回 [(heading, body, kind, buttons)]; 模拟用户点默认按钮。
    """
    calls = []

    def fake(heading, body="", kind="info", buttons=None, default=0):
        texts = list(buttons or ["知道了"])
        calls.append((heading, body, kind, texts))
        return texts[default]

    monkeypatch.setattr(win, "_update_message", fake)
    return calls


def test_only_new_version_pops_dialog(win, monkeypatch):
    """自动检查只在「有新版本」时打扰用户; 已是最新/失败/没配仓库都只写日志"""
    from core import updater
    dialogs = _capture_dialogs(win, monkeypatch)

    win._update_manual = False
    win._on_update_checked(updater.CheckResult("up_to_date", "已是最新(1.2)"))
    win._on_update_checked(updater.CheckResult("error", "网络不通"))
    win._on_update_checked(updater.CheckResult("skipped", "未配置仓库"))
    assert dialogs == [], "自动检查不该为这些状态弹窗"

    info = updater.parse_version_info({"version": "2.0", "release_notes": "修了 X",
                                       "release_date": "2026-10-01"})
    win._on_update_checked(updater.CheckResult("has_update", "发现新版本 2.0",
                                               info, None, False))
    assert len(dialogs) == 1, "有新版本应该弹窗"
    heading, body, _kind, buttons = dialogs[0]
    assert "2.0" in heading and "修了 X" in body
    assert buttons == ["立即更新", "稍后再说"]


def test_force_update_mentions_mandatory(win, monkeypatch):
    """低于 min_version 时只给「立即更新」一个选择, 且标题说明"需更新"""
    from core import updater
    dialogs = _capture_dialogs(win, monkeypatch)
    info = updater.parse_version_info({"version": "3.0", "min_version": "2.0"})
    win._update_manual = False
    win._on_update_checked(updater.CheckResult("has_update", "x", info, None, True))
    assert dialogs[0][3] == ["立即更新"], dialogs[0][3]
    assert "需更新" in dialogs[0][0], dialogs[0][0]


# ── OTA 弹窗只能出现一次(用户 2026-11-30) ──

def _update_result(version, force=False):
    from core import updater
    return updater.CheckResult(
        "has_update", f"发现新版本 {version}",
        updater.VersionInfo(version=version, release_date="2026-11-30",
                            release_notes="更新内容"),
        None, force)


def _capture_update_dialogs(win, monkeypatch, pick="稍后再说"):
    """记录更新弹窗并按 pick 返回(默认模拟用户点「稍后再说」)。"""
    calls = []
    state = {"dived": False}

    def fake(heading, body="", kind="info", buttons=None, default=0):
        texts = list(buttons or ["知道了"])
        calls.append((heading, body, kind, texts))
        return pick if pick in texts else texts[default]

    monkeypatch.setattr(win, "_update_message", fake)
    return calls, state, fake


def _clear_update_dismissal():
    """清掉"已提示过"记录(conftest 的 QSettings 替身是进程内共享的)。"""
    import gui.main_window as mw
    try:
        mw.QSettings("vacuum_test", "case_studio").remove(
            "update/dismissed_version")
    except Exception:
        pass


def test_auto_check_does_not_repeat_same_version_prompt(win, monkeypatch):
    """同一版本的自动检查只弹一次窗 —— 点过「稍后」后不重复打扰(用户 2026-11-30)。"""
    _clear_update_dismissal()
    dialogs, _state, _fake = _capture_update_dialogs(win, monkeypatch)
    win._update_manual = False

    win._on_update_checked(_update_result("71.1"))
    assert len(dialogs) == 1, "第一次发现新版本应弹窗"

    win._on_update_checked(_update_result("71.1"))
    assert len(dialogs) == 1, "同一版本的自动检查又弹了一次窗"

    # 更新的版本仍然要提示
    win._on_update_checked(_update_result("71.2"))
    assert len(dialogs) == 2, "出现了更新的版本应当再次提示"
    _clear_update_dismissal()


def test_dismissed_update_not_prompted_again_after_restart(win, monkeypatch):
    """「稍后」的决定要跨重启生效: 新窗口/下次启动不再为同一版本弹窗。"""
    import gui.main_window as mw
    _clear_update_dismissal()
    dialogs, _state, _fake = _capture_update_dialogs(win, monkeypatch)
    win._update_manual = False
    win._on_update_checked(_update_result("72.1"))
    assert len(dialogs) == 1

    w2 = mw.MainWindow()
    try:
        w2._update_timer.stop()
        w2._first_check_timer.stop()
        dialogs2, _s2, _f2 = _capture_update_dialogs(w2, monkeypatch)
        w2._update_manual = False
        w2._on_update_checked(_update_result("72.1"))
        assert dialogs2 == [], "重启后同一版本不应再次弹窗"
    finally:
        w2.close()
        w2.deleteLater()
    _clear_update_dismissal()


def test_manual_check_still_answers_for_dismissed_version(win, monkeypatch):
    """用户主动点「检查更新」时仍要回应 —— 这是明确意图, 不是自动打扰。"""
    _clear_update_dismissal()
    dialogs, _state, _fake = _capture_update_dialogs(win, monkeypatch)
    win._update_manual = False
    win._on_update_checked(_update_result("73.1"))
    assert len(dialogs) == 1

    win._update_manual = True
    win._on_update_checked(_update_result("73.1"))
    assert len(dialogs) == 2, "手动检查应当再次给出更新提示"
    _clear_update_dismissal()


def test_force_update_ignores_previous_dismissal(win, monkeypatch):
    """低于 min_version 的强制更新不受"稍后"影响, 必须继续提示。"""
    _clear_update_dismissal()
    dialogs, _state, _fake = _capture_update_dialogs(win, monkeypatch)
    win._update_manual = False
    win._on_update_checked(_update_result("74.1"))
    assert len(dialogs) == 1

    win._on_update_checked(_update_result("74.1", force=True))
    assert len(dialogs) == 2, "强制更新必须再次提示"
    assert dialogs[-1][3] == ["立即更新"], dialogs[-1][3]
    _clear_update_dismissal()


def test_update_prompt_is_single_instance(win, monkeypatch):
    """弹窗还没关时又收到检查结果: 只保留一个弹窗, 不叠窗。"""
    _clear_update_dismissal()
    dialogs, state, fake = _capture_update_dialogs(win, monkeypatch)

    def fake_dive(heading, body="", kind="info", buttons=None, default=0):
        texts = list(buttons or ["知道了"])
        dialogs.append((heading, body, kind, texts))
        if not state["dived"]:
            state["dived"] = True
            win._on_update_checked(_update_result("75.1"))   # 弹窗期间又来一个结果
        return "稍后再说"

    monkeypatch.setattr(win, "_update_message", fake_dive)
    win._update_manual = False
    win._on_update_checked(_update_result("75.1"))
    assert len(dialogs) == 1, "弹窗未关时不能叠出第二个更新弹窗"
    _clear_update_dismissal()


def test_ready_prompt_not_repeated_on_auto_check(win, tmp_path, monkeypatch):
    """下载好但点了「稍后」: 后续自动检查不再反复弹「更新包已下载」。"""
    _clear_update_dismissal()
    bat = tmp_path / "_update.bat"
    bat.write_text("@echo off\r\n", encoding="utf-8")
    win._update_bat_path = str(bat)
    win._update_ready_version = "76.1"
    dialogs, _state, _fake = _capture_update_dialogs(win, monkeypatch, pick="稍后")

    win._update_manual = False
    win._on_update_checked(_update_result("76.1"))
    assert len(dialogs) == 1 and dialogs[0][0] == "更新包已下载", dialogs

    win._on_update_checked(_update_result("76.1"))
    assert len(dialogs) == 1, "自动检查重复弹出「更新包已下载」"

    win._update_manual = True
    win._on_update_checked(_update_result("76.1"))
    assert len(dialogs) == 2, "手动检查仍应提示已下载的更新包"
    _clear_update_dismissal()


def test_download_done_prompt_is_not_repeated_by_auto_check(win, tmp_path,
                                                            monkeypatch):
    """下载完成弹「更新已就绪」后, 自动检查不能再弹一次同样的提示。"""
    _clear_update_dismissal()
    bat = tmp_path / "_update.bat"
    bat.write_text("@echo off\r\n", encoding="utf-8")
    win._update_target_version = "77.1"
    dialogs, _state, _fake = _capture_update_dialogs(win, monkeypatch,
                                                     pick="稍后")
    win._on_download_done(str(bat), "")
    assert dialogs and dialogs[0][0] == "更新已就绪", dialogs

    win._update_manual = False
    win._on_update_checked(_update_result("77.1"))
    assert len(dialogs) == 1, "「更新已就绪」之后自动检查又弹了一次"
    _clear_update_dismissal()


def test_check_update_never_raises_in_gui(win, monkeypatch):
    """检查更新出岔子不能把界面搞崩(它跑在启动路径上)。"""
    import gui.main_window as mw

    calls = []

    def boom(*_a, **_k):
        calls.append(1)
        raise RuntimeError("模拟: 线程起不来")

    win._allow_real_check = True     # conftest 默认把检查 stub 掉, 这里要真走到起线程
    monkeypatch.setattr(mw, "UpdateCheckThread", boom)
    win._check_update_now()          # 不得抛
    assert calls, "检查更新应真的尝试起线程(异常被吞掉)"


def test_manual_check_gives_feedback_on_every_result(win, monkeypatch):
    """★ 手动检查**必须有反馈**: 已是最新/失败/没配仓库都要说一声。

    自动检查每 8 小时静默跑一次, 只在有新版时弹窗; 手动点是用户的明确意图,
    点了没反应会让人以为按钮坏了。
    """
    from core import updater
    dialogs = _capture_dialogs(win, monkeypatch)

    # 自动检查: 已是最新 -> 不打扰
    win._update_manual = False
    win._on_update_checked(updater.CheckResult("up_to_date", "已是最新(1.1)"))
    assert dialogs == [], "自动检查不该为'已是最新'弹窗"

    # 手动检查: 已是最新 -> 必须回话
    win._update_manual = True
    win._on_update_checked(updater.CheckResult("up_to_date", "已是最新(1.1)"))
    assert dialogs and dialogs[0][2] == "info" and "最新" in dialogs[0][0], dialogs

    dialogs.clear()
    win._update_manual = True
    win._on_update_checked(updater.CheckResult("error", "所有镜像都取不到版本清单"))
    assert dialogs and dialogs[0][2] == "warn", dialogs
    # 原始技术原因要带上(排查靠它), 但不能只甩一句冷冰冰的错误
    assert "镜像" in dialogs[0][1] and "网络" in dialogs[0][1], dialogs[0][1]

    dialogs.clear()
    win._update_manual = True
    win._on_update_checked(updater.CheckResult("skipped", "未配置更新仓库"))
    assert dialogs and "update.repository" in dialogs[0][1], dialogs


def test_check_update_skipped_while_running(win, monkeypatch):
    """用例执行期间定时检查整轮跳过(不弹窗、不联网)。"""
    import gui.main_window as mw
    calls = []
    monkeypatch.setattr(mw, "UpdateCheckThread",
                        lambda *a, **k: calls.append(1))
    win._allow_real_check = True       # 解开 conftest 的检查桩
    win.worker = object()
    try:
        assert win._check_update_now() is False
        assert calls == [], "执行用例期间不该发起检查"
    finally:
        win.worker = None


# ── 首次运行的资源铺出(打包后才会暴露的问题) ──

def _seed_src(root):
    """造一份"包内资源"(模拟 _internal/ 里的样子)"""
    os.makedirs(root / "config", exist_ok=True)
    (root / "config" / "locators.yaml").write_text(
        "预约清扫:\n  添加按钮: 添加预约.png\n", encoding="utf-8")
    (root / "config" / "config.example.yaml").write_text(
        "app:\n  name: 示例\n", encoding="utf-8")


def test_bootstrap_seeds_program_resources(tmp_path):
    """★ config/locators.yaml 在包里(程序资源), 程序却读 exe 旁的数据目录 ——
    不铺一次就找不到, 而定位器缺失会让 ${段.键} 引用**安静地**全部失效。"""
    from core import bootstrap
    src, dst = tmp_path / "pkg", tmp_path / "data"
    _seed_src(src)
    dst.mkdir()

    seeded = bootstrap.ensure_data_dirs(app_dir=str(src), data_dir=str(dst))
    assert "config/locators.yaml" in seeded
    assert (dst / "config" / "locators.yaml").is_file()
    # 没有用户配置时, 从模板生成一份, 免得程序一上来就读不到配置
    assert (dst / "config" / "config.yaml").is_file()


def test_bootstrap_seeds_default_cases_only_when_missing(tmp_path):
    """★ 默认用例/模板: 本地**缺**的文件解压出来当默认值; 已有的**绝不覆盖**。

    用户要求(2026-09-24): 更新/重装不替换本地的用例或模板之类的数据,
    只有本地没有这些文件才解压出来变成默认的。
    """
    from core import bootstrap
    src, dst = tmp_path / "pkg", tmp_path / "data"
    # 包内自带一套默认用例与模板
    (src / "Test_cases" / "三星").mkdir(parents=True)
    (src / "Test_cases" / "三星" / "a.yaml").write_text("module: a\n",
                                                        encoding="utf-8")
    (src / "Test_cases" / "三星" / "templates").mkdir()
    (src / "Test_cases" / "三星" / "templates" / "t.png").write_bytes(b"png")
    dst.mkdir()
    # 用户本地已有一个改过的同名用例
    (dst / "Test_cases" / "三星").mkdir(parents=True)
    (dst / "Test_cases" / "三星" / "a.yaml").write_text("module: 用户改过的\n",
                                                        encoding="utf-8")

    bootstrap.ensure_data_dirs(app_dir=str(src), data_dir=str(dst))

    # 缺的补上
    assert (dst / "Test_cases" / "三星" / "templates" / "t.png").read_bytes() == b"png"
    # 已有的绝不覆盖
    assert (dst / "Test_cases" / "三星" / "a.yaml").read_text(
        encoding="utf-8") == "module: 用户改过的\n"


def test_bootstrap_never_overwrites_user_data(tmp_path):
    """★ 已存在的文件一律不动 —— 用户改过的定位器/配置不能被初始化覆盖"""
    from core import bootstrap
    src, dst = tmp_path / "pkg", tmp_path / "data"
    _seed_src(src)
    os.makedirs(dst / "config", exist_ok=True)
    (dst / "config" / "locators.yaml").write_text("用户改过的\n", encoding="utf-8")
    (dst / "config" / "config.yaml").write_text("target_device: 我的扫地机\n",
                                                encoding="utf-8")
    bootstrap.ensure_data_dirs(app_dir=str(src), data_dir=str(dst))
    assert (dst / "config" / "locators.yaml").read_text(encoding="utf-8") == "用户改过的\n"
    assert "我的扫地机" in (dst / "config" / "config.yaml").read_text(encoding="utf-8")


def test_bootstrap_noop_in_dev_env(tmp_path):
    """开发环境源与目标同目录 -> 不做任何事(不能把项目里的文件复制一遍)"""
    from core import bootstrap
    _seed_src(tmp_path)
    assert bootstrap.ensure_data_dirs(app_dir=str(tmp_path), data_dir=str(tmp_path)) == []


def test_bootstrap_never_raises(tmp_path, monkeypatch):
    """初始化失败不能拦住启动。"""
    from core import bootstrap
    src, dst = tmp_path / "pkg", tmp_path / "data"
    _seed_src(src)
    dst.mkdir()

    def boom(*_a, **_k):
        raise OSError("模拟: 目录只读")

    monkeypatch.setattr(bootstrap.shutil, "copy2", boom)
    seeded = bootstrap.ensure_data_dirs(app_dir=str(src), data_dir=str(dst))
    assert seeded == [], "复制失败时不应报告已铺出文件"
    assert dst.is_dir(), "失败也要保留数据目录, 不能拦住启动"


def test_bootstrap_seeds_apos_sdk_only_when_missing(tmp_path):
    """APOS SDK 随包默认携带: 首次运行铺到 exe 旁 apos\\, 已有 license 不覆盖。"""
    from core import bootstrap
    src, dst = tmp_path / "pkg", tmp_path / "data"
    _seed_src(src)
    (src / "apos").mkdir()
    (src / "apos" / "libapos_client.dll").write_bytes(b"dll")
    (src / "apos" / "license.dat").write_text("lic-from-package\n",
                                              encoding="utf-8")
    (dst / "apos").mkdir(parents=True)
    (dst / "apos" / "license.dat").write_text("用户已有 license\n",
                                              encoding="utf-8")

    bootstrap.ensure_data_dirs(app_dir=str(src), data_dir=str(dst))

    assert (dst / "apos" / "libapos_client.dll").read_bytes() == b"dll"
    # 已有 license 绝不覆盖(用户换过厂商目录时保留自己的)
    assert (dst / "apos" / "license.dat").read_text(
        encoding="utf-8") == "用户已有 license\n"


def test_bootstrap_seeds_shipped_event_library(tmp_path):
    """事件库随工具分发: 首次运行整份铺到用户数据目录(未连接机器人也能识别事件)."""
    import json
    from core import bootstrap
    src, dst = tmp_path / "pkg", tmp_path / "data"
    _seed_src(src)
    lib = src / "config" / "fault_events" / "robot_onboard_ui.json"
    lib.parent.mkdir(parents=True)
    lib.write_text(json.dumps({"version": 1, "events": {
        "error_a": {"name": "故障A", "sound": "0001"}}}),
        encoding="utf-8")
    dst.mkdir()

    seeded = bootstrap.ensure_data_dirs(app_dir=str(src), data_dir=str(dst))

    assert "config/fault_events/robot_onboard_ui.json" in seeded
    got = json.loads((dst / "config" / "fault_events" /
                      "robot_onboard_ui.json").read_text(encoding="utf-8"))
    assert got["events"]["error_a"]["sound"] == "0001"


def test_bootstrap_updates_event_library_without_overwriting_local(tmp_path):
    """★ 新版工具带来的新事件要补进本地事件库; 本地已有事件(真机读到的语音/灯效)
    绝不能被包里的旧基线覆盖 —— 否则每次更新都把最新数据打回默认值。"""
    import json
    from core import bootstrap
    src, dst = tmp_path / "pkg", tmp_path / "data"
    _seed_src(src)
    shipped = src / "config" / "fault_events" / "robot_onboard_ui.json"
    shipped.parent.mkdir(parents=True)
    shipped.write_text(json.dumps({"version": 1, "events": {
        "error_a": {"name": "故障A", "sound": "默认"},
        "error_b": {"name": "故障B", "sound": "0002"}}}),
        encoding="utf-8")
    local = dst / "config" / "fault_events" / "robot_onboard_ui.json"
    local.parent.mkdir(parents=True)
    local.write_text(json.dumps({"version": 1, "saved_at": "真机读取",
                                 "events": {"error_a": {"name": "故障A",
                                                        "sound": "真机"}}}),
                     encoding="utf-8")

    bootstrap.ensure_data_dirs(app_dir=str(src), data_dir=str(dst))

    got = json.loads(local.read_text(encoding="utf-8"))
    assert got["saved_at"] == "真机读取"          # 本地元数据保留
    assert got["events"]["error_a"]["sound"] == "真机"   # 不覆盖本地
    assert got["events"]["error_b"]["sound"] == "0002"   # 补上新事件


def test_bootstrap_leaves_broken_event_library_alone(tmp_path):
    """本地事件库损坏时不拿默认库覆盖(用户可能手工改过), 也不能拦住启动."""
    from core import bootstrap
    src, dst = tmp_path / "pkg", tmp_path / "data"
    _seed_src(src)
    shipped = src / "config" / "fault_events" / "robot_onboard_ui.json"
    shipped.parent.mkdir(parents=True)
    shipped.write_text('{"events": {"a": {}}}', encoding="utf-8")
    local = dst / "config" / "fault_events" / "robot_onboard_ui.json"
    local.parent.mkdir(parents=True)
    local.write_text("{坏掉的 json", encoding="utf-8")

    bootstrap.ensure_data_dirs(app_dir=str(src), data_dir=str(dst))

    assert local.read_text(encoding="utf-8") == "{坏掉的 json"


def test_config_gets_update_section_when_missing(tmp_path):
    """★ 老 config.yaml 没有 update 段时要补上 —— 否则"检查更新"静默报"未启用",
    用户以为功能坏了(实测遇到: 源码版的 config 是 update 段之前生成的)。

    用户的注释与原有内容必须原样保住(文本级追加, 不重写整个文件)。
    """
    from core import bootstrap
    cfg = tmp_path / "config.yaml"
    cfg.write_text("app:\n  name: 涂鸦\n# 用户自己的注释\ntarget_device: SE3L\n",
                   encoding="utf-8", newline="\n")
    boot_cfg = tmp_path / "repo" / "config"
    boot_cfg.mkdir(parents=True, exist_ok=True)   # 隔离夹具已建过同名目录
    (boot_cfg / "config.yaml").write_text(cfg.read_text(encoding="utf-8"),
                                          encoding="utf-8")
    (tmp_path / "repo" / "config" / "config.example.yaml").write_text(
        "app:\n  name: x\n", encoding="utf-8")
    # 直接调补段函数(它才是被测对象)
    assert bootstrap._ensure_update_section(str(cfg)) is True
    text = cfg.read_text(encoding="utf-8")
    assert "update:" in text and "repository" in text
    assert "# 用户自己的注释" in text and "target_device: SE3L" in text
    import yaml
    assert (yaml.safe_load(text).get("update") or {}).get("repository")
    # 幂等: 再调一次什么都不做
    assert bootstrap._ensure_update_section(str(cfg)) is False


def test_config_keeps_user_update_section(tmp_path):
    """用户已有 update 段时一个字都不能动(哪怕内容是错的/留空的)"""
    from core import bootstrap
    cfg = tmp_path / "config.yaml"
    mine = "update:\n  repository: 我自己填的/仓库\n"
    cfg.write_text(mine, encoding="utf-8", newline="\n")
    assert bootstrap._ensure_update_section(str(cfg)) is False
    assert cfg.read_text(encoding="utf-8") == mine


def test_cleanup_update_leftovers_at_startup_is_conservative(tmp_path):
    """★ 启动时的清理只管**更新残渣**, 绝不碰退路。

    `*.exe.bak` 是"刚更新的那一版起不来就回滚"的唯一退路, 而回滚脚本要等新进程起来
    8 秒后才判定 —— 启动(约 1 秒)就把它删了, 那套回滚形同虚设(F2)。
    `_update.bat` 此刻**正在运行**(就是它把本进程拉起来的), 删它会让 cmd 读不到下一行。
    """
    from core import bootstrap
    (tmp_path / "_update_download.zip").write_bytes(b"partial")
    (tmp_path / "_update_download.zip.part").write_bytes(b"half")
    (tmp_path / "_update_target.txt").write_text("AutoTest.exe", encoding="utf-8")
    (tmp_path / "AutoTest.exe.bak").write_bytes(b"old")
    (tmp_path / "_update.bat").write_bytes(b"@echo off")
    cleaned = bootstrap.cleanup_update_leftovers(app_dir=str(tmp_path))
    for gone in ("_update_download.zip", "_update_download.zip.part",
                 "_update_target.txt"):
        assert gone in cleaned and not (tmp_path / gone).exists(), gone
    assert (tmp_path / "AutoTest.exe.bak").exists(), "启动就删了唯一的退路"
    assert (tmp_path / "_update.bat").exists(), "删了正在运行的替换脚本"
    # 没有残渣时是安静的无操作
    assert bootstrap.cleanup_update_leftovers(app_dir=str(tmp_path)) == []


def _write_pending_pkg(tmp_path, version="9.9"):
    """造一个只含 VERSION 的 zip + 配套状态文件(启动清理只读 zip 里的版本号)"""
    import zipfile
    from core import updater
    with zipfile.ZipFile(tmp_path / updater.LOCAL_PKG, "w") as z:
        z.writestr("_internal/VERSION", version + "\n")
    assert updater.write_update_state(version, "sha-x", app_dir=str(tmp_path))
    return tmp_path / updater.LOCAL_PKG


def test_cleanup_keeps_verified_package_pending_install(tmp_path):
    """★ 更新失败后保留的包, 不能在下次启动时被清理掉(用户 2026-12-10)。

    否则"更新失败保留安装包"就形同虚设 —— 重启一次就没了, 又得重下 400MB。
    """
    from core import bootstrap, updater
    pkg = _write_pending_pkg(tmp_path)
    cleaned = bootstrap.cleanup_update_leftovers(app_dir=str(tmp_path))
    assert pkg.exists(), "启动清理删掉了待安装的更新包"
    assert updater.read_update_state(app_dir=str(tmp_path)), "待安装状态被清了"
    assert updater.LOCAL_PKG not in cleaned


def test_cleanup_drops_stale_state_without_package(tmp_path):
    """状态文件在、包没了(被手工删/下载中断) -> 状态也清掉, 不留下"假待安装"。"""
    from core import bootstrap, updater
    assert updater.write_update_state("9.9", "x", app_dir=str(tmp_path))
    bootstrap.cleanup_update_leftovers(app_dir=str(tmp_path))
    assert updater.read_update_state(app_dir=str(tmp_path)) == {}


def test_cleanup_keeps_state_when_pkg_unreadable(tmp_path):
    """zip 暂时读不出(杀软锁定)时, 不能把待安装状态和包一起清掉."""
    from core import bootstrap, updater
    (tmp_path / updater.LOCAL_PKG).write_bytes(b"locked-not-a-zip")
    assert updater.write_update_state("9.9", "x", app_dir=str(tmp_path))
    bootstrap.cleanup_update_leftovers(app_dir=str(tmp_path))
    assert updater.read_update_state(app_dir=str(tmp_path)), \
        "读包失败时把待安装状态删了"
    assert (tmp_path / updater.LOCAL_PKG).exists(), "读包失败时把包删了"


def test_cleanup_old_backup_keeps_pending_package(tmp_path):
    """跑稳后的延迟清理同样不能删待安装的包(只清解压暂存/替换脚本)。"""
    from core import bootstrap, updater
    pkg = _write_pending_pkg(tmp_path)
    (tmp_path / "_update_extracted").mkdir()
    (tmp_path / "_update.bat").write_text("@echo off", encoding="utf-8")
    bootstrap.cleanup_old_backup(app_dir=str(tmp_path))
    assert pkg.exists(), "延迟清理删掉了待安装的更新包"
    # 解压暂存也保留(可能正被重装线程使用; 失败时 bat 会清掉它)
    assert (tmp_path / "_update_extracted").exists()
    assert not (tmp_path / "_update.bat").exists()


def test_cleanup_old_backup_runs_late(tmp_path):
    """跑稳之后(与关窗时)才收旧程序备份与替换脚本残渣 —— 那一刻才谈得上"更新成功" """
    from core import bootstrap
    (tmp_path / "AutoTest.exe.bak").write_bytes(b"old")
    (tmp_path / "_update.bat").write_bytes(b"@echo off")
    (tmp_path / "_update_download.zip").write_bytes(b"pkg")
    (tmp_path / "_internal_old").mkdir()
    (tmp_path / "_internal_old" / "VERSION").write_text("1.5", encoding="utf-8")
    (tmp_path / "_update_extracted").mkdir()
    cleaned = bootstrap.cleanup_old_backup(app_dir=str(tmp_path))
    assert "AutoTest.exe.bak" in cleaned and "_update.bat" in cleaned
    assert "_internal_old" in cleaned and "_update_extracted" in cleaned
    assert not (tmp_path / "AutoTest.exe.bak").exists()
    assert not (tmp_path / "_update.bat").exists()
    assert not (tmp_path / "_update_download.zip").exists()
    assert not (tmp_path / "_internal_old").exists()
    assert not (tmp_path / "_update_extracted").exists()
    assert bootstrap.cleanup_old_backup(app_dir=str(tmp_path)) == []


def test_update_cleanup_never_touches_dev_tree(monkeypatch):
    """★ 开发/测试环境(未打包)**必须**什么都不清: 传空 app_dir 时按 sys.executable
    推出来的会是解释器目录, 而不是项目根 —— 否则测试会"顺手"删仓库里的文件。"""
    from core import bootstrap
    monkeypatch.setattr(bootstrap.sys, "frozen", False, raising=False)
    assert bootstrap.cleanup_update_leftovers() == []
    assert bootstrap.cleanup_old_backup() == []


def test_ensure_update_section_writes_atomically(tmp_path, monkeypatch):
    """补 update 段必须原子落盘(F12): 直接 open(w) 会先截断用户的 config.yaml,
    写一半崩掉就只剩半截 —— 它含设备序列号, 丢了只能手工重建。"""
    from core import bootstrap, driver
    cfg = tmp_path / "config.yaml"
    cfg.write_text("app:\n  name: 涂鸦\n", encoding="utf-8", newline="\n")
    import os as _os
    replaced, tmp_files = [], []
    real_replace = _os.replace

    def spy_replace(src, dst):
        replaced.append((src, dst))
        return real_replace(src, dst)

    real_mkstemp = driver.tempfile.mkstemp

    def spy_mkstemp(*a, **k):
        tmp_files.append(k.get("dir"))
        return real_mkstemp(*a, **k)

    monkeypatch.setattr(driver.os, "replace", spy_replace)
    monkeypatch.setattr(driver.tempfile, "mkstemp", spy_mkstemp)
    assert bootstrap._ensure_update_section(str(cfg)) is True
    assert replaced, "没有走 os.replace —— 不是原子写"
    assert replaced[0][0].startswith(str(tmp_path)), "临时文件必须同目录(同一文件系统)"
    # 没有留下临时文件
    leftovers = [p for p in tmp_files if p and any(
        f.startswith(".tmp_") for f in _os.listdir(p))]
    assert not leftovers, f"临时文件残留: {leftovers}"


# ── 下载与自替换的 GUI 流程 ──

def _update_host():
    """更新逻辑测试的哑宿主: 只提供 _apply_update_and_restart / _on_update_checked
    用到的属性, 不构造 MainWindow —— 它的装配已由其他测试覆盖, 而且在部分 monkeypatch
    组合下构造会卡死(实测), 没必要为验证更新逻辑再冒险。"""
    class _Host:
        worker = None
        _update_bat_path = ""
        dialogs = []

        def __init__(self):
            self.order = []
            self.detached = 0

        def _detach_log_handler(self):
            self.detached += 1
            self.order.append("detach")

        def _start_update_download(self, r):
            pass

        def _update_message(self, heading, body="", kind="info", buttons=None,
                            default=0):
            """替身: 记录并返回默认按钮 —— 真实实现是模态 exec(), 测试里不能真跑"""
            texts = list(buttons or ["知道了"])
            self.dialogs.append((heading, body, kind, texts))
            return texts[default]
    return _Host()


def test_download_done_flow(monkeypatch, tmp_path):
    """确认更新 -> 启动替换脚本并 os._exit(0); bat 缺失/用例执行中则报错不退出"""
    import gui.main_window as mw
    import subprocess
    host = _update_host()
    called = {}
    monkeypatch.setattr(mw.QMessageBox, "information",
                        lambda *a, **k: mw.QMessageBox.Ok)
    monkeypatch.setattr(mw.QMessageBox, "warning", lambda *a, **k: None)

    def fake_popen(*a, **k):
        called["popen"] = (a, k)
        host.order.append("popen")

    monkeypatch.setattr(subprocess, "Popen", fake_popen)

    # os._exit 是真实退进程 —— 用哨兵异常拦截, 验证确实以 0 退出
    class _Exit(Exception):
        pass

    def fake_exit(code):
        called["exit"] = code
        host.order.append("exit")
        raise _Exit()

    monkeypatch.setattr(mw.os, "_exit", fake_exit)

    bat = tmp_path / "_update.bat"
    bat.write_text("@echo off\r\n", encoding="utf-8")
    host._update_bat_path = str(bat)
    with pytest.raises(_Exit):
        mw.MainWindow._apply_update_and_restart(host)
    assert called.get("exit") == 0, \
        "必须以 os._exit(0) 退出 —— 否则 DLL 句柄不释放, 替换会失败"
    assert called.get("popen"), "没有启动替换脚本"
    assert called["popen"][1].get("creationflags") is not None, \
        "更新窗口必须独立可见(CREATE_NEW_CONSOLE), 藏起来用户会以为没反应"
    assert called["popen"][1]["cwd"] == str(tmp_path), "bat 必须在自己的目录里执行"
    # ★ 用户 2026-12-02 OTA 崩溃: 必须先摘 GUI 日志桥, 再启动替换脚本/退出
    assert host.order[:3] == ["detach", "popen", "exit"], host.order
    assert host.detached == 1

    # bat 不存在时: 报错而不是退进程
    host._update_bat_path = str(tmp_path / "不存在.bat")

    def no_exit(_code):
        raise AssertionError("bat 不存在却退出了进程")

    monkeypatch.setattr(mw.os, "_exit", no_exit)
    mw.MainWindow._apply_update_and_restart(host)      # 不得退出

    # 用例执行中: 拒绝重启更新(带着正在跑的用例 os._exit 会毁掉这一轮)
    def never(_code):
        raise AssertionError("执行用例时仍退出了进程")

    monkeypatch.setattr(mw.os, "_exit", never)
    host.worker = object()
    host.dialogs = []
    host._update_bat_path = str(bat)       # bat 存在, 但必须被 worker 守卫拦住
    mw.MainWindow._apply_update_and_restart(host)
    assert host.dialogs, "执行用例时应弹窗拒绝而不是退出"
    assert host.dialogs[0][2] == "warn", host.dialogs
    host.worker = None


def test_download_worker_emits_bat(monkeypatch, tmp_path):
    """UpdateDownloadThread: mock 掉下载/校验/bat 生成, 验证成功路径发 (bat, "")"""
    import gui.main_window as mw
    from core import updater

    monkeypatch.setattr(updater, "apply_download_prefix",
                        lambda u, p: u or "https://e/AutoTest.exe")
    monkeypatch.setattr(updater, "download", lambda url, dest, progress_cb=None, connections=None: None)
    monkeypatch.setattr(updater, "verify_sha256", lambda f, s: True)
    # ★ 目录模式的接线: 校验 zip -> 解压 -> 生成替换脚本。三个都要打桩并留下痕迹,
    #   否则"更新包根本没校验/没解压"这种事测试也发现不了。
    seen = {}
    monkeypatch.setattr(updater, "validate_update_zip",
                        lambda p, v="": seen.setdefault("zip", p) or p)
    monkeypatch.setattr(updater, "extract_update",
                        lambda z, d: seen.setdefault("extract", (z, d)) or d)

    def fake_bat(app, pid, exe_name=None):
        # ★ F3 的接线: 必须把"正在运行的那个 exe 名"交给替换脚本, 否则它只能靠
        #   字母序猜目标, 目录里多一个 exe 就换错文件
        seen["name"] = exe_name
        return str(tmp_path / "_update.bat")

    monkeypatch.setattr(updater, "generate_update_bat", fake_bat)
    # run() 里是 from core.driver import DATA_DIR(调用时才取), 钉住它
    monkeypatch.setattr("core.driver.DATA_DIR", str(tmp_path), raising=False)

    th = mw.UpdateDownloadThread(
        {"update": {}},
        updater.VersionInfo(version="2.0",
                            download_url="https://e/AutoTest_v2.0.exe"),
        None)
    results = []
    th.done.connect(lambda bat, err: results.append((bat, err)))
    th.run()      # 直接调 run(QThread.start 会真开线程, 时序不好控制)
    assert results == [(str(tmp_path / "_update.bat"), "")], results
    assert seen.get("name") == os.path.basename(sys.executable), seen
    assert str(seen.get("zip", "")).endswith("_update_download.zip"), seen
    assert str(seen["extract"][1]).endswith("_update_extracted"), seen


def test_download_worker_reports_sha_mismatch(monkeypatch, tmp_path):
    """校验失败必须报错并删掉坏包, 不能让坏包流入替换流程"""
    import gui.main_window as mw
    from core import updater

    removed = []
    monkeypatch.setattr(updater, "apply_download_prefix",
                        lambda u, p: u or "https://e/pkg.zip")

    def fake_download(url, dest, progress_cb=None, connections=None):
        open(dest, "wb").close()

    monkeypatch.setattr(updater, "download", fake_download)
    monkeypatch.setattr(updater, "verify_sha256", lambda f, s: False)

    real_remove = os.remove

    def spy_remove(p):
        removed.append(p)
        real_remove(p)

    monkeypatch.setattr(mw.os, "remove", spy_remove)
    monkeypatch.setattr("core.driver.DATA_DIR", str(tmp_path), raising=False)

    th = mw.UpdateDownloadThread(
        {"update": {}},
        updater.VersionInfo(version="2.0", download_url="https://e/pkg.zip"),
        None)
    results = []
    th.done.connect(lambda bat, err: results.append((bat, err)))
    th.run()
    assert results and results[0][0] == "" and "校验失败" in results[0][1]
    assert removed, "坏包没被删除"



def test_download_done_restores_window_when_later(win, monkeypatch, tmp_path):
    """下载完成点「稍后」要恢复主界面(下载期间主界面是隐藏的)."""
    bat = tmp_path / "_update.bat"
    bat.write_text("@echo off", encoding="utf-8")
    win._update_target_version = "9.9"
    monkeypatch.setattr(win, "_update_message", lambda *a, **k: "稍后")
    win.hide()
    win._on_download_done(str(bat), "")
    assert win.isVisible()
    win._update_bat_path = ""


def test_download_error_restores_window(win, monkeypatch):
    monkeypatch.setattr(win, "_update_message", lambda *a, **k: "知道了")
    win.hide()
    win._on_download_done("", "下载失败")
    assert win.isVisible()


def test_ota_only_hides_window_and_restores(win, qapp):
    """OTA 下载期间隐藏主界面, 且关掉"最后窗口关闭即退出"(否则进度卡一关就退)."""
    from gui.update_ui import enter_ota_only, leave_ota_only
    win.show()
    try:
        enter_ota_only(win)
        assert not win.isVisible()
        assert qapp.quitOnLastWindowClosed() is False
    finally:
        leave_ota_only(win)
    assert win.isVisible() and qapp.quitOnLastWindowClosed() is True


def test_card_messagebox_keeps_yes_no_semantics(monkeypatch):
    """卡片兼容层必须保持 QMessageBox.question 的返回值语义."""
    import gui.card_messagebox as cm

    # conftest 的 autouse 把 question 统一 mock 成 Yes; 这里恢复真实实现
    monkeypatch.setattr(cm.QMessageBox, "question",
                        staticmethod(cm._question_impl))
    monkeypatch.setattr(cm.QMessageBox, "warning",
                        staticmethod(cm._message_impl))
    monkeypatch.setattr(cm, "card_message", lambda *a, **k: "否")
    assert cm.QMessageBox.question(
        None, "t", "b", cm.QMessageBox.Yes | cm.QMessageBox.No,
        cm.QMessageBox.No) == cm.QMessageBox.No
    # 不传 buttons 时与原 QMessageBox 一致: Yes/No
    monkeypatch.setattr(cm, "card_message", lambda *a, **k: "是")
    assert cm.QMessageBox.question(None, "t", "b") == cm.QMessageBox.Yes
    # warning 被用作确认框时也要返回选择结果
    monkeypatch.setattr(cm, "card_message", lambda *a, **k: "否")
    assert cm.QMessageBox.warning(
        None, "t", "b", cm.QMessageBox.Yes | cm.QMessageBox.No,
        cm.QMessageBox.No) == cm.QMessageBox.No


def test_card_dialog_is_frameless(qapp):
    from PySide6.QtCore import Qt
    from gui.card_dialog import CardDialog
    dlg = CardDialog(None, title="测试")
    assert dlg.windowFlags() & Qt.FramelessWindowHint
    assert dlg.testAttribute(Qt.WA_TranslucentBackground)
    assert dlg.card.objectName() == "cardDialogCard"
    dlg.close()


def test_update_progress_dialog_shows_percent(qapp):
    """OTA 进度卡片: 有总大小显示百分比, 解压阶段显示滚动条和状态。"""
    from gui.update_ui import UpdateProgressDialog
    dlg = UpdateProgressDialog(None, "2.0.59")
    dlg.update(5 << 20, 10 << 20, "1.0 MB/s")
    assert dlg.bar.maximum() == 100 and dlg.bar.value() == 50
    assert "50%" in dlg.detail.text()
    dlg.update(0, 0, "正在解压更新包…")
    assert dlg.bar.maximum() == 0
    assert "解压" in dlg.status.text()
    dlg.close()


def test_local_package_worker_skips_download(monkeypatch, tmp_path):
    """本地已有校验过的包时: 不再下载, 直接解压并生成替换脚本, 并写下待安装状态。"""
    import zipfile
    import gui.main_window as mw
    from core import updater

    pkg = tmp_path / updater.LOCAL_PKG
    with zipfile.ZipFile(pkg, "w") as z:
        z.writestr("AutoTest.exe", b"MZ" + b"x" * 2048)
        z.writestr("_internal/_pad.bin", os.urandom(1 << 20))
        z.writestr("_internal/VERSION", "2.0\n")
        for r in updater._SPOT_RESOURCES:
            z.writestr(r, b"x" * 1024)

    def no_download(*a, **k):
        raise AssertionError("本地包模式不该再走网络下载")

    monkeypatch.setattr(updater, "download", no_download)
    monkeypatch.setattr(updater, "verify_sha256", lambda f, s: True)
    seen = {}
    monkeypatch.setattr(updater, "extract_update",
                        lambda z, d: seen.setdefault("extract", (z, d)) or d)
    monkeypatch.setattr(updater, "generate_update_bat",
                        lambda *a, **k: str(tmp_path / "_update.bat"))
    monkeypatch.setattr("core.driver.DATA_DIR", str(tmp_path), raising=False)

    th = mw.UpdateDownloadThread(
        {"update": {}},
        updater.VersionInfo(version="2.0", sha256="sha-x"),
        None, pkg_path=str(pkg))
    results = []
    th.done.connect(lambda bat, err: results.append((bat, err)))
    th.run()
    assert results == [(str(tmp_path / "_update.bat"), "")], results
    assert str(seen["extract"][0]) == str(pkg)
    st = updater.local_ready_update(current="1.0", app_dir=str(tmp_path))
    assert st["version"] == "2.0", "本地包没有写成待安装状态"


class _LocalPkgWin:
    """prompt_local_update 的最小宿主(不建真窗口)"""

    def __init__(self, picked):
        self.picked = picked
        self.msgs = []
        self.status = []
        self._update_prompt_open = False
        self._ready_prompted_version = ""

    def _update_message(self, *a, **k):
        self.msgs.append((a, k))
        return self.picked

    def _set_status(self, msg):
        self.status.append(msg)


def test_update_prompts_deferred_while_test_running(monkeypatch):
    """★ 正在跑用例时不弹 OTA 提示(用户 2026-12-10)。"""
    from gui import dialogs
    from core import updater
    win = _LocalPkgWin("重新安装")
    win.worker = object()

    res = updater.CheckResult("has_update", "x",
                              updater.VersionInfo(version="9.9"))
    assert dialogs.prompt_update(win, res, False) is True
    assert dialogs.prompt_local_update(win, manual=True) is True
    assert win.msgs == [], "用例执行中仍弹了更新窗"


def test_postpone_if_busy_stores_ready_update():
    from gui.update_ui import postpone_if_busy

    class W:
        worker = object()
        _update_target_version = "9.9"

        def isHidden(self):
            return False

    w = W()
    assert postpone_if_busy(w, "C:/x/_update.bat", "") is True
    assert w._update_bat_path.endswith("_update.bat")
    assert w._update_ready_version == "9.9"

    class Idle:
        worker = None

    assert postpone_if_busy(Idle(), "C:/x/_update.bat", "") is False


def test_pause_for_test_closes_progress_card():
    from gui.update_ui import pause_for_test

    class D:
        closed = False

        def close(self):
            self.closed = True

    class W:
        pass

    w = W()
    d = D()
    w._update_progress = d
    pause_for_test(w)
    assert w._update_progress is None and d.closed


def test_prompt_local_update_upgrade(monkeypatch):
    from gui import dialogs
    from core import updater
    monkeypatch.setattr(updater, "local_ready_update",
                        lambda *a, **k: {"version": "9.9", "sha256": "x",
                                         "zip_path": "z.zip"})
    started = {}
    monkeypatch.setattr(dialogs, "_start_local_update",
                        lambda win, st: started.update(st))
    win = _LocalPkgWin("重新安装")
    assert dialogs.prompt_local_update(win, manual=True) is True
    assert started.get("version") == "9.9"
    assert win.msgs, "没有弹窗让用户选择"


def test_prompt_local_update_delete(monkeypatch):
    from gui import dialogs
    from core import updater
    monkeypatch.setattr(updater, "local_ready_update",
                        lambda *a, **k: {"version": "9.9", "sha256": "x",
                                         "zip_path": "z.zip"})
    monkeypatch.setattr(updater, "discard_local_update",
                        lambda *a, **k: [updater.LOCAL_PKG])
    win = _LocalPkgWin("删除安装包")
    assert dialogs.prompt_local_update(win, manual=True) is False
    assert win.status == ["已删除本地更新包"]


def test_prompt_local_update_keeps_old_pkg_when_remote_is_newer(monkeypatch):
    """远程更新时保留本地旧包: 新包下载失败的话它还能离线重试."""
    from gui import dialogs
    from core import updater
    monkeypatch.setattr(updater, "local_ready_update",
                        lambda *a, **k: {"version": "9.9", "sha256": "x",
                                         "zip_path": "z.zip"})
    discarded = []
    monkeypatch.setattr(updater, "discard_local_update",
                        lambda *a, **k: discarded.append(True) or [])
    win = _LocalPkgWin("重新安装")
    assert dialogs.prompt_local_update(win, manual=True,
                                       remote_version="10.0") is False
    assert not discarded, "新包还没下载成功就删了旧包"
    assert win.msgs == [], "过期的本地包不该弹窗"


def test_all_bat_files_use_crlf():
    r"""★ 仓库里的 .bat 必须是 CRLF 换行。

    cmd 读裸 LF 的批处理会**把行切成碎片**执行 —— 实测(2026-10-09) build.bat 被写成
    纯 LF(49 个裸 LF、0 个 CRLF), 一跑就是
        '\python.exe' is not recognized as an internal or external command
        '包依赖检查...' is not recognized ...
    整个发版流程根本跑不起来。core/updater.generate_update_bat 早就为此统一写 CRLF,
    但仓库里手写的 .bat 没人守 —— 而 core.autocrlf=true 只在 git 写文件时才转 CRLF,
    用工具直接写盘就是 LF。
    """
    import glob
    bad = []
    for p in glob.glob(os.path.join(ROOT, "*.bat")):
        data = open(p, "rb").read()
        if not data:
            continue
        if data.count(b"\n") != data.count(b"\r\n"):
            bad.append(os.path.basename(p))
    assert not bad, f"这些 .bat 不是 CRLF 换行(cmd 会把命令切碎): {bad}"


def test_build_bat_only_removes_program_files():
    r"""★ build.bat 只许删**程序文件**(exe + _internal\), 不许删 dist\AutoTest\ 整个目录。

    目录模式下用户数据(config\ Test_cases\ backups\ ...)就跑在**同一个目录里**,
    整目录删除会连带毁掉(实测踩过: 构建前得先把它们挪走才敢跑)。
    同时钉住新形态的两个关键动作: 验证 onedir 产物 + 打分发 zip。
    """
    text = open(os.path.join(ROOT, "build.bat"), encoding="utf-8",
                errors="replace").read().lower()
    for bad in (r"rmdir /s /q dist", r"rd /s /q dist", r'rmdir /s /q "dist"',
                r"rmdir /s /q distutotest"):
        assert bad not in text, f"build.bat 又在整目录删了: {bad}"
    assert "_internal" in text, r"没有清 _internal\ 载荷目录"
    assert r"auto" + "testutotest.exe" in text or "autotest.exe" in text,         "没有删旧的 exe"
    assert r"rmdir /s /q build" in text, r"build\ 中间产物该删(可再生产)"
    assert "verify_package.py" in text, "没有验证产物"
    assert "--pack-only" in text, "没有打分发 zip 这一步"


# ── 调试产物封顶(用户要求 2026-10-11: "测试的调试图片也要限制一下") ──

def test_prune_debug_artifacts_keeps_newest_per_dir(tmp_path, monkeypatch):
    """每个子目录只留**最新**的 N 个; 用户数据(debug 之外)一律不动"""
    import os as _os
    from core import bootstrap

    monkeypatch.setattr(bootstrap, "_app_root", lambda app_dir=None: str(tmp_path))
    notes = tmp_path / "Test_img" / "debug" / "notes" / "用例A"
    notes.mkdir(parents=True)
    for i in range(5):
        f = notes / f"f{i}.png"
        f.write_bytes(b"x" * 10)
        _os.utime(f, (1000 + i, 1000 + i))          # mtime 递增: f4 最新
    keep = tmp_path / "Test_img" / "templates" / "模板.png"   # 不该被碰
    keep.parent.mkdir(parents=True)
    keep.write_bytes(b"TPL")

    n, freed = bootstrap.prune_debug_artifacts(keep_per_dir=2)
    assert n == 3 and freed == 30, (n, freed)
    assert sorted(p.name for p in notes.iterdir()) == ["f3.png", "f4.png"]
    assert keep.exists(), "debug 之外的文件被误删了"


def test_prune_debug_artifacts_removes_legacy_duplicate_dirs(tmp_path, monkeypatch):
    """★ 旧版**重复图**目录整棵删掉(用户 2026-10-15: "看下截图中还有重复的吗" +
    "失败截图统一存用例失败时的那一张…其他的什么失败时序和失败步骤都不需要了"):

      · clicks/   —— 2.0.20 及更早把每次模板点击再存一份到这里(同画面的第二张);
      · failures/ —— 旧版失败截图/时序证据目录(失败图现在就在用例自己的截图目录里)。
    两个目录新版本都不再写, 老装机的残留要收掉 —— 按个数封顶收不掉: 文件太少,
    永远到不了 200 的上限。
    """
    from core import bootstrap

    monkeypatch.setattr(bootstrap, "_app_root", lambda app_dir=None: str(tmp_path))
    debug = tmp_path / "Test_img" / "debug"
    for name in ("clicks", "failures"):
        old = debug / name / "用例A"
        old.mkdir(parents=True)
        (old / "a.png").write_bytes(b"x" * 10)
    keep = debug / "compare_preview"
    keep.mkdir(parents=True)
    (keep / "预览.png").write_bytes(b"p" * 10)       # 还在用的目录不能被误删

    n, freed = bootstrap.prune_debug_artifacts()
    assert not (debug / "clicks").exists(), "旧版点击标记目录应整棵删除"
    assert not (debug / "failures").exists(), "旧版失败证据目录应整棵删除"
    assert n == 4 and freed == 20, (n, freed)      # 2 个目录 + 各 1 张 10 字节的图
    assert (keep / "预览.png").exists(), "在用的预览目录被误删了"


def test_prune_debug_artifacts_caps_total_size(tmp_path, monkeypatch):
    """整体体积超上限 → 按**最旧优先**继续删(数量没超也一样)"""
    import os as _os
    from core import bootstrap

    monkeypatch.setattr(bootstrap, "_app_root", lambda app_dir=None: str(tmp_path))
    d = tmp_path / "Test_img" / "debug" / "notes"
    d.mkdir(parents=True)
    for i in range(4):
        f = d / f"big{i}.bin"
        f.write_bytes(b"y" * 1024)
        _os.utime(f, (2000 + i, 2000 + i))
    # 上限 2KB: 4×1KB → 必须删到只剩 2 个(最旧的两个)
    n, freed = bootstrap.prune_debug_artifacts(keep_per_dir=99, max_total_mb=2 / 1024)
    assert n == 2 and sorted(p.name for p in d.iterdir()) == ["big2.bin", "big3.bin"], \
        sorted(p.name for p in d.iterdir())


def test_prune_debug_artifacts_is_safe_when_missing(tmp_path, monkeypatch):
    """没有 debug 目录 / 清理出错都不能影响启动"""
    from core import bootstrap
    monkeypatch.setattr(bootstrap, "_app_root", lambda app_dir=None: str(tmp_path))
    assert bootstrap.prune_debug_artifacts() == (0, 0)
    monkeypatch.setattr(bootstrap, "_app_root", lambda app_dir=None: "")
    assert bootstrap.prune_debug_artifacts() == (0, 0)


# ── 运行产物封顶(用户 2026-10-12: "如何确保不会越来越大") ──

def test_prune_run_artifacts_keeps_recent_runs_per_case(tmp_path, monkeypatch, mk_run_dirs):
    """★ 每个用例只保留最近 N 次执行的截图目录, 更旧的整目录删; 不碰用例/模板"""
    from core import bootstrap
    monkeypatch.setattr(bootstrap, "_app_root", lambda app_dir=None: str(tmp_path))
    shots = tmp_path / "Test_cases" / "组甲" / "screenshots"
    for i in range(5):                       # 用例甲跑了 5 次
        mk_run_dirs(shots, [(f"甲用例-第{i + 1}次", 1000 + i)])
    # 另一个用例, 只跑过 1 次 → 不该被删
    mk_run_dirs(shots, [("乙用例-第1次", 1000)])
    keep = tmp_path / "Test_cases" / "组甲" / "templates" / "按钮.png"
    keep.parent.mkdir(parents=True)
    keep.write_bytes(b"TPL")

    dirs, files, freed = bootstrap.prune_run_artifacts(keep_runs=2)
    left = sorted(p.name for p in shots.iterdir())
    assert dirs == 3 and left == ["乙用例-第1次", "甲用例-第4次", "甲用例-第5次"], left
    assert freed == 6 * 1024, freed
    assert keep.exists(), "用例/模板被误删了"


def test_prune_run_artifacts_caps_total_and_reports(tmp_path, monkeypatch, mk_run_dirs):
    """总体积超上限按最旧优先删; reports 按份数封顶

    ★ 失败截图不再单独封顶(用户 2026-10-15: "失败截图统一存用例失败时的那一张, 并且
      和测试步骤截图放同一个目录") —— 它在用例自己的截图目录里, 随"保留最近 N 次运行"
      一起循环; 旧的 Test_img/debug/failures/ 由启动清理整棵删掉。
    """
    from core import bootstrap
    monkeypatch.setattr(bootstrap, "_app_root", lambda app_dir=None: str(tmp_path))
    shots = tmp_path / "Test_cases" / "组甲" / "screenshots"
    for i in range(3):
        mk_run_dirs(shots, [(f"甲用例-第{i + 1}次", 2000 + i)], n_files=1)
    reps = tmp_path / "reports"
    reps.mkdir(parents=True)
    for i in range(5):
        f = reps / f"report_{i}.xlsx"
        f.write_bytes(b"r")
        import os as _os
        _os.utime(f, (3000 + i, 3000 + i))
    # 旧版失败证据目录(整棵删掉的老目录)
    fdir = tmp_path / "Test_img" / "debug" / "failures"
    fdir.mkdir(parents=True)
    for i in range(4):
        f = fdir / f"c{i}.png"
        f.write_bytes(b"p")
        import os as _os
        _os.utime(f, (4000 + i, 4000 + i))

    dirs, files, _freed = bootstrap.prune_run_artifacts(
        keep_runs=9, max_total_mb=2 / 1024, report_keep=2)
    left = sorted(p.name for p in shots.iterdir())
    assert left == ["甲用例-第2次", "甲用例-第3次"], left      # 2KB 上限 → 只剩最新两个
    assert sorted(p.name for p in reps.glob("*.xlsx")) == ["report_3.xlsx", "report_4.xlsx"]
    assert not fdir.exists(), "旧版失败证据目录应整棵删掉"


def test_case_screenshots_recycle_at_write_time(tmp_path, monkeypatch):
    """用例截图: 每次执行结束后按**运行**循环掉旧的(默认保留最近 3 次运行;
    一次运行跑多轮 = 多个目录同标签整组保留 —— 用户 2026-10-14)"""
    import os as _os
    from core import bootstrap
    monkeypatch.setattr(bootstrap, "_app_root", lambda app_dir=None: str(tmp_path))
    shots = tmp_path / "Test_cases" / "组甲" / "screenshots"
    # 4 次运行: 运行1 两轮(第1/2次), 运行2~4 各一轮 —— 默认保留最近 3 次 → 运行1 整组删
    for name, mt in [("甲用例_r20260101_090000_第1次", 3000),
                     ("甲用例_r20260101_090000_第2次", 3001),
                     ("甲用例_r20260101_090001_第1次", 3002),
                     ("甲用例_r20260101_090002_第1次", 3003),
                     ("甲用例_r20260101_090003_第1次", 3004)]:
        d = shots / name
        d.mkdir(parents=True)
        (d / "step01.png").write_bytes(b"x")
        _os.utime(d, (mt, mt))
    (shots / "乙用例_r20260101_090004_第1次").mkdir()   # 别的用例: 不该被动
    n, _freed = bootstrap.trim_case_screenshots(str(shots), case_name="甲用例")
    left = sorted(p.name for p in shots.iterdir())
    assert n == 2, n
    assert "乙用例_r20260101_090004_第1次" in left, left
    assert "甲用例_r20260101_090000_第1次" not in left, left
    assert len([x for x in left if x.startswith("甲用例")]) == 3, left
