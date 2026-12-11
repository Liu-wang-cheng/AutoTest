"""用例编排器主窗口(卡片式简洁版)

布局: 顶部工具栏(文件/设备/前置/运行) + 快捷组件条 + 步骤卡片列表 + 底部结果页签
- 添加步骤: 点快捷组件或「＋添加步骤」分类菜单
- 编辑参数: 点卡片原位展开,高级参数折叠收起
- 数据模型: dict 列表,YAML 文件是唯一持久化格式
"""
import copy
import os
import shutil
import re
import time

import yaml
from PySide6.QtCore import QSettings, QSize, Qt, QTimer, Signal
from PySide6.QtGui import QAction, QColor, QIcon, QIntValidator, QPixmap
from PySide6.QtWidgets import (
    QAbstractItemView, QApplication, QComboBox, QDialog, QFileDialog,
    QFrame, QHBoxLayout, QHeaderView, QLabel, QLineEdit, QListWidgetItem,
    QMainWindow, QMenu, QPlainTextEdit, QPushButton, QScrollArea,
    QSizePolicy, QSplitter, QTabWidget, QTableWidget, QTableWidgetItem,
    QVBoxLayout, QWidget,
)
from gui.card_messagebox import QMessageBox
from core import app_detect
from core.driver import BASE_DIR, load_config, update_config, is_case_file
from core.logger import get_logger
from core.version import __version__ as APP_VERSION   # 版本号单一真源: core/version.py

log = get_logger()
from gui import schema
from gui.case_files import CaseFileMixin, battery_start_options
from gui.report_panel import ReportsPanel
from gui.runner_thread import RunWorker
from gui.app_pages import install_pages
from gui.update_ui import (setup_update_check, update_message, start_progress,
                           update_progress, finish_progress, postpone_if_busy, pause_for_test, enter_ota_only, leave_ota_only)
from gui.window_state import (clamp_to_screen, install_autosave,
                              restore_geometry, save_geometry)


CASES_DIR = os.path.join(BASE_DIR, "Test_cases")

# 首次启动默认窗口尺寸(客户区, 逻辑像素; 用户 2026-12-01 按当前实际使用尺寸定,
# 取代原来的「屏幕可用区域 80%」; 小屏幕上会收缩到可用区域以内)
DEFAULT_WIN_W = 1015
DEFAULT_WIN_H = 669


class MainWindow(CaseFileMixin, QMainWindow):
    log_signal = Signal(str)      # 后台线程/核心模块的日志 → 运行日志页签
    #: 自动化测试运行状态(跨页测试互斥用: 运行中其它页面执行按钮置灰)
    runningChanged = Signal(bool)

    def __init__(self):
        super().__init__()
        self.setWindowTitle(f"AP自动化测试平台 v{APP_VERSION}")
        # 应用图标(自绘 乐动品牌融合): ico 含 16~256 多尺寸(高分屏不发虚)
        _icon_path = os.path.join(_ASSETS, "app_icon.ico")
        if not os.path.isfile(_icon_path):
            _icon_path = os.path.join(_ASSETS, "app_icon.png")
        if os.path.isfile(_icon_path):
            self.setWindowIcon(QIcon(_icon_path))
        self.case_path = None
        self.data = self._empty_data()
        self.case_idx = 0
        self.worker = None
        self.expanded_key = None  # 展开的卡片: (顶层序号,) 或 (父序号, 子序号)
        self._preview_path = None  # 当前预览的截图路径

        page = QWidget()
        v = QVBoxLayout(page)
        v.setContentsMargins(8, 6, 8, 6)
        v.setSpacing(5)
        v.addWidget(self._build_toolbar())
        # ★ 三条提示合并成一行(用户 2026-11-06): 用例状态 | 运行状态 | 环境提示
        v.addWidget(self._build_hint_row())
        v.addWidget(self._build_env_strip())
        # ★ 用例列表(左,固定宽 170) | 右列 = 组/用例信息条(上)+ 步骤详情(下)
        #   同一垂直列 —— 步骤详情与组信息同列,不横跨在列表/信息条下方
        #   (2026-09-21 二次调整;列表仍在左侧,右侧是「组信息+步骤详情」)
        case_panel = self._build_case_list()
        right = QWidget()
        rv = QVBoxLayout(right)
        rv.setContentsMargins(0, 0, 0, 0)
        rv.setSpacing(5)
        rv.addWidget(self._build_chip_strip())
        rv.addWidget(self._make_cards_area(), 1)
        mid = QWidget()
        h = QHBoxLayout(mid)
        h.setContentsMargins(0, 0, 0, 0)
        h.setSpacing(6)
        h.addWidget(case_panel)
        h.addWidget(right, 1)
        # ★ 用户 2026-12-11: 用例步骤区域要更大一些 —— 步骤区:底部结果区 = 4:2
        v.addWidget(mid, 4)
        v.addWidget(self._make_bottom(), 2)

        self.setCentralWidget(install_pages(self, page))
        self.setStyleSheet(STYLESHEET)

        # 快捷键: Ctrl+S 保存
        from PySide6.QtGui import QKeySequence, QShortcut
        QShortcut(QKeySequence("Ctrl+S"), self, self.on_save)

        # ★ 窗口几何(用户 2026-11-06 要求): 记住上次的大小/位置/最大化状态,
        #   下次启动沿用; 只有首次启动(或设置丢失)才用默认尺寸居中。
        #   ★ 默认尺寸不再取屏幕 80%(用户 2026-12-01), 改为当前实际使用尺寸,
        #     小屏幕上收缩到可用区域内。
        if not (restore_geometry(self)):
            avail = QApplication.primaryScreen().availableGeometry()
            w = min(DEFAULT_WIN_W, avail.width() - 20)
            h = min(DEFAULT_WIN_H, avail.height() - 20)
            self.resize(w, h)
            self.move(avail.x() + (avail.width() - w) // 2,
                      avail.y() + (avail.height() - h) // 2)
        else:
            # 保存的几何可能来自更大/已拔掉的显示器: 收缩到当前可用区域
            clamp_to_screen(self)
        # 拖完大小若程序被强杀, 只在 closeEvent 保存会丢; 这里防抖自动记住
        self._geometry_saver = install_autosave(self)

        self._load_case_into_ui()
        self.render_cards()
        self._fill_env_from_config()
        self._attach_log_handler()      # core 日志 → 运行日志页签
        # ★ OTA 检查必须等登录成功后才开始(用户 2026-12-10): 登录前不建线程/不访问网络
        self._update_enabled = False
        self._setup_update_check()      # OTA: 启动后延迟检查 + 每 8 小时自动检测

    # ── 顶部工具栏 ──
    # ── OTA 自动更新 ──

    def _update_message(self, heading, body="", kind="info", buttons=None,
                        default=0):
        return update_message(self, heading, body, kind, buttons, default)

    def enable_update_check(self):
        """登录成功后允许 OTA 检查(之前只建定时器, 不发起网络请求)."""
        self._update_enabled = True

    def _setup_update_check(self):
        """OTA 定时器初始化(实现见 gui/update_ui.setup_update_check)."""
        setup_update_check(self)

    #: 窗口稳定运行多久之后, 才认定"这次更新确实成功了"
    BACKUP_CLEANUP_DELAY_MS = 120_000

    def _setup_backup_cleanup(self):
        """延迟清理更新留下的旧程序备份(*.exe.bak)与残渣。

        ★ 为什么不在启动时清: .bak 是"新版本起不来就回滚"的唯一退路 —— 更新脚本
          要在新进程起来 8 秒后才判定存活, 启动那一瞬间把它删掉, 回滚脚本将无路可退
          (F2)。所以延到窗口稳定运行 2 分钟后, 以及正常关窗时(见 closeEvent)。
        """
        self._backup_cleanup_timer = QTimer(self)
        self._backup_cleanup_timer.setSingleShot(True)
        self._backup_cleanup_timer.setInterval(self.BACKUP_CLEANUP_DELAY_MS)
        self._backup_cleanup_timer.timeout.connect(self._cleanup_update_backups)
        self._backup_cleanup_timer.start()

    def _cleanup_update_backups(self):
        """真正干活的那个(幂等; 任何失败都只记日志)。

        ★ 故意**不传** app_dir: 由 bootstrap 自己只在打包环境推程序目录。开发环境
          (APP_DIR 就是仓库根)传进去等于允许"顺手删仓库里的文件", 与项目铁律
          「脚本绝不改动用户/仓库状态」冲突 —— 而开发环境根本不会产生这些残渣。
        """
        try:
            self._backup_cleanup_timer.stop()   # 已经清了, 别再排着(关窗路径也会走到这)
        except Exception:
            pass
        # ★ 已下好、但用户还没点「立即重启」的那次更新不能清: 包和替换脚本都还要用
        #   (下载完成的弹窗上点「稍后」就是这种状态 —— 定时器到点会把它们一并删掉,
        #    用户再点重启就变成"替换脚本不存在")
        pending = getattr(self, "_update_bat_path", "")
        if pending and os.path.exists(pending):
            log.debug("[更新] 有已就绪的更新未执行, 跳过本次清理")
            return
        try:
            from core.bootstrap import cleanup_old_backup
            cleanup_old_backup()
        except Exception as e:
            log.debug(f"[更新] 清理旧程序备份失败(忽略): {e}")

    def _check_update_now(self):
        """发起一次检查; 返回是否真的起了后台线程。

        正在跑用例时**整轮跳过**(用户要求: 执行期间不检测新版本)。
        """
        if not getattr(self, "_update_enabled", False):
            log.debug("[更新] 登录尚未完成, 跳过本次检查")
            return False
        if self.worker:
            log.info("[更新] 正在执行用例, 跳过本次检查")
            return False
        if self._update_thread is not None and self._update_thread.isRunning():
            return False                             # 上一次还没结束
        try:
            self._update_thread = UpdateCheckThread(load_config(), self)
            self._update_thread.done.connect(self._on_update_checked)
            self._update_thread.start()
            return True
        except Exception as e:
            log.warning(f"[更新] 检查失败(忽略): {e}")
            return False

    def _on_update_checked(self, result):
        """检查结果: 自动检查只在「有新版本」时打扰用户; 手动检查则任何结果都要回话"""
        if getattr(self, "_closing", False):
            return                      # 关窗后迟到的结果不再弹模态框
        manual = bool(getattr(self, "_update_manual", False))
        self._update_manual = False
        log.info(f"[更新] {result.message}")
        # ★ 弹窗只能有一个: 上一个更新弹窗还没关时, 迟到的检查结果直接忽略
        #   (包括手动检查的"已是最新/失败"反馈 —— 不能叠在已有更新弹窗上)
        if getattr(self, "_update_prompt_open", False):
            log.info("[更新] 已有更新弹窗打开，忽略本次结果，不叠加提示")
            return
        # ★ 检查失败/未配置仓库时, 本地可能还躺着上次下载好的包(更新失败后保留),
        #   照样让用户选直接升级或删除 —— 不能因为网络不通就把升级路堵死
        if result.status != "has_update" and prompt_local_update(self, manual):
            return

        if result.status != "has_update":
            if manual:
                if result.status == "up_to_date":
                    self._update_message(
                        "已是最新版本",
                        f"当前版本 v{APP_VERSION} 就是最新的。\n\n"
                        "程序在启动时、以及之后每 8 小时会自动检查一次，"
                        "有新版本会第一时间提示你。")
                elif result.status == "error":
                    self._update_message(
                        "暂时无法检查更新",
                        f"{result.message}\n\n"
                        "多半是网络或代理限制，稍后会自动重试 —— 不影响程序正常使用。",
                        kind="warn")
                else:                      # skipped: 没配仓库
                    self._update_message(
                        "未启用自动更新",
                        "如需启用，请在 config/config.yaml 的 update.repository "
                        "里填入 GitHub 的 owner/repo。\n\n"
                        "（企业内网环境如果不方便外联，保持现状即可。）")
                self._set_status("就绪", self.status_label)
            return

        # ★ 弹窗去重/展示的细节在 gui/dialogs.prompt_update(控制主窗口行数):
        #   同一版本自动检查只弹一次、稍后记录持久化、弹窗未关时不叠窗。
        prompt_update(self, result, manual)

    def _start_update_download(self, result):
        """后台下载更新包(下载中再次触发直接忽略)"""
        if getattr(self, "_update_download_thread", None) and \
                self._update_download_thread.isRunning():
            self._set_status("更新包正在下载，请稍候…", self.status_label)
            return
        enter_ota_only(self); start_progress(self, result.info.version, "正在下载更新包…"); self._update_target_version = result.info.version
        self._update_download_thread = UpdateDownloadThread(
            load_config(), result.info, result.mirror, self,
            ranked=getattr(result, "ranked", None))
        self._update_download_thread.progress.connect(self._on_download_progress)
        self._update_download_thread.done.connect(self._on_download_done)
        self._update_download_thread.start()

    def _on_download_progress(self, got, total, speed):
        """下载进度只在顶部导航条中间显示。

        ★ 用户 2026-12-02: 自动化测试页不要再显示 OTA 下载进度, 也不要把进度
          写进运行日志/状态栏 —— 只保留导航条空闲区那一条提示。
        """
        update_progress(self, got, total, speed)
        self._set_nav_message(f"正在下载更新 {got * 100 // total}%（{speed}）"
                              if total > 0 else f"正在下载更新… {speed}")

    def _on_download_done(self, bat_path, err):
        finish_progress(self); self._set_nav_message("")   # 关闭进度卡片, 清导航条
        if postpone_if_busy(self, bat_path, err): return
        if err:
            self._update_ready_version = ""; leave_ota_only(self)   # 下载失败: 恢复主界面
            self._set_nav_message("更新失败")
            self._update_prompt_open = True
            try:
                self._update_message(
                    "更新没有成功",
                    f"{err}\n\n程序仍是可用的，联网正常时再试一次即可。",
                    kind="error")
            finally:
                self._update_prompt_open = False
            return
        self._update_bat_path = bat_path
        self._update_ready_version = getattr(self, "_update_target_version", "")
        # ★ 这里就是"更新包已下载"的第一次提示; 记下来, 免得后续自动检查
        #   再弹一次同样的窗(用户 2026-11-30: OTA 弹窗只能有一个)。
        self._ready_prompted_version = self._update_ready_version
        self._update_prompt_open = True
        try:
            picked = self._update_message(
                "更新已就绪",
                "新版本下载完成并通过校验。\n\n"
                "点「立即重启」后程序会关闭、自动完成替换并重新启动。",
                buttons=["立即重启", "稍后"], default=0)
        finally:
            self._update_prompt_open = False
        if picked == "立即重启":
            self._apply_update_and_restart(); leave_ota_only(self); return
        # 「稍后」/关窗: 恢复主界面, 更新包留着下次再装
        leave_ota_only(self)

    def _apply_update_and_restart(self):
        """启动替换脚本并立刻退出本进程(实现在 gui.dialogs, 2026-11-27 挪出)。"""
        apply_update_and_restart(self)

    def _set_status(self, msg, label=None):
        """同时更新界面提示并写运行日志。

        ★ 用户反馈: 保存配置 / APP 检测这类提示原来只 setText 到界面, 不走
        logging → 运行日志里看不到。统一走这里, 界面与日志都有。
        """
        (label or self.env_status).setText(msg)
        # 提示标签(textChanged sink)会自己写运行日志, 这里不再 log.info,
        # 否则同一条提示会在运行日志里出现两遍(用户 2026-12-11)

    def _set_nav_message(self, text):
        """在顶部导航条正中间显示全局提示(更新下载进度), 各页面都可见。"""
        try:
            nav = getattr(self, "nav", None)
            if nav is not None and hasattr(nav, "set_center_message"):
                nav.set_center_message(text)
        except Exception:
            pass

    def _attach_log_handler(self):
        """把 core.logger 的日志转到 GUI「运行日志」页签(用户要求界面可见)。"""
        import logging
        from gui.log_bridge import GuiLogHandler
        self._log_view_alive = True
        if getattr(self, "_log_handler", None) is not None:
            return
        self._log_handler = GuiLogHandler(self.log_signal.emit)
        logging.getLogger("vacuum_test").addHandler(self._log_handler)
        self.log_signal.connect(self.log_view.appendPlainText)
        self.destroyed.connect(self._detach_log_handler)

    def _detach_log_handler(self, *_):
        """关窗/销毁时摘掉日志→界面信号, 后台日志不再打到已销毁的窗口。"""
        self._log_view_alive = False
        # ★ 扫描摘除所有 GUI 桥: 只摘 self._log_handler 时, 若存在重复/残留
        #   桥, 更新退出期间仍会 emit 到已销毁窗口 → access violation。
        try:
            from gui.log_bridge import detach_gui_handlers
            detach_gui_handlers()
        except Exception:
            pass
        handler = getattr(self, "_log_handler", None)
        self._log_handler = None
        if handler is None:
            return
        try:
            handler.close_bridge()
        except Exception:
            pass
        import logging
        try:
            logging.getLogger("vacuum_test").removeHandler(handler)
        except Exception:
            pass

    def _build_toolbar(self):
        bar = QWidget()
        # ★ 流式布局(2026-11-06): 原来是一整行 QHBoxLayout, 十几个按钮的最小宽度
        #   之和超过 1280 宽屏 → 窗口右侧被顶出屏幕(电量/运行等按钮看不到, 顶部
        #   设备状态也被挤出可视区)。改成 FlowLayout 后窗口窄了自动换行。
        lay = FlowLayout(bar, margin=0, spacing=8)

        for text, fn, attr in [("新建", self.on_new, "new_btn"),
                               ("打开", self.on_open, "open_btn"),
                               ("保存", self.on_save, "save_btn")]:
            b = QPushButton(text)
            b.clicked.connect(fn)
            setattr(self, attr, b)
            lay.addWidget(b)
        self.save_btn.setEnabled(False)   # 初始无修改,保存置灰(有修改才亮起)
        # ★ 新建/打开/保存靠左, 其余按钮靠右(用户 2026-11-06)
        lay.addStretch()
        # ★ 「故障检测」按钮(用户 2026-10-13): 在线改故障/空闲词表 —— 运行时即时生效
        #   不重启(写 config.yaml 并同步到 core.session 的全局词表), 加在前置条件左边。
        #   弹窗里两个文本框, 一并编辑, 词以逗号/顿号分隔。
        self.fault_btn = QPushButton("故障检测")
        self.fault_btn.setToolTip(
            "配置文本等待与断言轮询里的**故障词**与**空闲词**——\n"
            "· 故障词命中 → 立即报错, 报错和日志带整段原文\n"
            "· 空闲词命中 → 立即判不成立, 不再傻等超时\n"
            "修改后即时生效, 不重启。")
        self.fault_btn.clicked.connect(self.on_edit_status_words)
        lay.addWidget(self.fault_btn)

        pre_btn = QPushButton("前置条件")
        self.pre_menu = QMenu(pre_btn)
        pre_btn.setMenu(self.pre_menu)
        lay.addWidget(pre_btn)
        # 从配置加载前置项(无则用默认 4 项) → 动态生成菜单
        self.preconditions = self._load_preconditions()
        self._build_pre_menu()

        # ★ 启动时把 config 的故障/空闲词表同步到全局(2026-10-13):
        #   不调的话, 之前发的 2.0.12 用内置默认; 现在 GUI 显式弹窗可见默认值,
        #   与 config 注释保持一致。ActionRunner 每次启动也会再调一次, 这里双保险。
        self._load_status_words_from_config()

        # ── 测试次数(用户 2026-11-03: 「次数」改「测试次数」, 输入框缩短) ──
        lay.addWidget(QLabel("测试次数"))
        self.repeat_spin = CompactSpin()
        self.repeat_spin.setRange(1, 99)
        self.repeat_spin.setValue(1)
        self.repeat_spin.setFixedWidth(64)
        self.repeat_spin.setAlignment(Qt.AlignCenter)
        # 全局 QSpinBox 内距 8/22px 会吃掉 64px 框的文字区 → 单独收紧; 右侧点击
        # 由 CompactSpin 重定向到数字末尾
        self.repeat_spin.setStyleSheet("QSpinBox { padding: 4px 20px 4px 4px; }")
        self.repeat_spin.setToolTip("勾选用例队列重复的轮数")
        lay.addWidget(self.repeat_spin)

        # ── 电量监测(用户 2026-11-03): 参数收进弹窗, 按钮只显示 启用/关闭 ──
        self.batt_enabled = False       # 是否启用(运行时后台采样)
        self.batt_step = 5              # 里程碑步长 %
        self.batt_interval = 60         # 采样间隔 秒
        #: 指定开始步骤 {"case","desc"}; None = 前置后第一条用例步骤开始(默认)
        self.batt_start = None
        self.batt_btn = QPushButton("电量监测：关闭")
        self.batt_btn.setToolTip(
            "点击配置电量监测: 启用后从本轮第一条用例开始后台采样,\n"
            "报告新增一页「电量监测」(汇总 + 详细, 每 N% 里程碑用时)")
        self.batt_btn.clicked.connect(self.on_battery_settings)
        lay.addWidget(self.batt_btn)
        self._load_battery_monitor_settings()

        self.run_btn = QPushButton("▶ 运行")
        self.run_btn.setObjectName("runBtn")
        self.run_btn.clicked.connect(self.on_run)
        lay.addWidget(self.run_btn)
        self.pause_btn = QPushButton("⏸ 暂停")
        self.pause_btn.setObjectName("pauseBtn")
        self.pause_btn.setEnabled(False)
        self.pause_btn.clicked.connect(self.on_pause)
        self.pause_btn.setToolTip(
            "暂停执行: 当前步骤跑完后挂起(设备保持现状)\n"
            "再点一次(变成「▶ 继续」)接着跑; 暂停中超时不计时\n"
            "挂起中随时可以点「停止」")
        lay.addWidget(self.pause_btn)
        self.stop_btn = QPushButton("■ 停止")
        self.stop_btn.setObjectName("stopBtn")
        self.stop_btn.setEnabled(False)
        self.stop_btn.clicked.connect(self.on_stop)
        lay.addWidget(self.stop_btn)

        # ★ 不再放「检查更新」按钮(用户 2026-12-01): 启动时自动检查一次、
        #   之后每 8 小时自动检查, 发现新版本才弹窗, 用户自己决定何时更新。

        return bar

    # ── 提示行 ──

    def _build_hint_row(self):
        """工具栏下方的一行提示: 用例状态 | 运行状态 | 环境提示。

        ★ 2026-11-06 用户要求: 原来「未选中用例」(工具栏内)、「就绪」、「扫地机
          已连接」各占一行, 界面显得空。合并成一行: 左=用例, 中=运行状态(居中,
          沿用旧行为), 右=环境/配置提示。控件构造见 gui.widgets.build_hint_row。
        """
        (self.hint_row, self.file_label, self.status_label,
         self.env_status) = build_hint_row(on_text=self._hint_log)
        self.hint_row.setVisible(False)   # 提示改走运行日志(用户 2026-12-11)
        return self.hint_row

    def _hint_log(self, text):
        view = getattr(self, "log_view", None)
        if view is not None and str(text or "").strip():
            view.appendPlainText(str(text))
    # ── 名称输入(自适应 + 历史下拉 + ×清除) ──

    def _make_name_combo(self, tip, cfg_key, hist_key, record_on_save=True):
        """名称输入框: 宽度随内容自适应, 历史值可下拉选择, 条目右侧 ✕ 删除。

        record_on_save=False(测试APP): 编辑不记历史, 只有「检测成功」才记
        (用户要求: 检测不到的 APP 不该进历史)
        """
        combo = _HistCombo()
        combo.setEditable(True)
        combo.setToolTip(tip + " · 可从历史记录下拉选择, 点条目右侧 ✕ 删除该条")
        combo.setProperty("cfg_key", cfg_key)
        combo.setProperty("hist_key", hist_key)
        combo.setProperty("base_tip", tip)
        combo.setProperty("record_on_save", record_on_save)
        combo.setSizeAdjustPolicy(QComboBox.AdjustToContents)
        combo.setMinimumContentsLength(6)
        combo.addItems(self._load_name_history(hist_key))
        # ★ 下拉每项右侧 ✕ 删除该条历史(用户要求: 删的是历史记忆, 不是输入框)
        combo.setItemDelegate(_HistComboDelegate(combo.view()))
        combo.removed.connect(lambda row, c=combo: self._remove_name_history(c, row))
        # ★ 宽度随内容自适应(editable combo 的 AdjustToContents 不随输入变化)
        combo.currentTextChanged.connect(lambda _t, c=combo: self._refresh_name_tip(c))
        self._refresh_name_tip(combo)
        combo.activated.connect(lambda _i, c=combo: self._save_env_field_of(c))
        combo.lineEdit().editingFinished.connect(lambda c=combo: self._save_env_field_of(c))
        return combo

    @staticmethod
    def _refresh_name_tip(combo):
        """名称框: 宽度自适应(基类 fit_width) + 悬停显示完整值 + popup 尺寸同步"""
        combo.fit_width()
        txt = combo.currentText()
        combo.setToolTip((combo.property("base_tip") or "") +
                         (("当前值: " + txt) if txt else ""))
        combo.fit_popup_now()

    def _remove_name_history(self, combo, row):
        """删除下拉中第 row 条历史(同步 QSettings + 刷新列表, 当前值被删则清空)"""
        hist_key = combo.property("hist_key")
        if not hist_key or row < 0 or row >= combo.count():
            return
        removed_text = combo.itemText(row)
        hist = self._load_name_history(hist_key)
        hist = [v for v in hist if v != removed_text]
        st = QSettings("vacuum_test", "case_studio")
        st.setValue(hist_key, hist)
        keep = combo.currentText()
        removed_current = bool(keep) and keep == removed_text
        combo.blockSignals(True)
        combo.clear()
        combo.addItems(hist)
        if removed_current:
            combo.setCurrentText("")     # 删掉的正是当前值 → 清空
        elif keep:
            combo.setCurrentText(keep)
        combo.blockSignals(False)
        # ★ 信号屏蔽期间宽度不重算, 这里补一次(删除后内容可能变化)
        self._refresh_name_tip(combo)
        self._set_status(f"已删除历史记录: {removed_text}")
        if removed_current:
            # ★ 用户要求: 删的若是「当前生效的值」, 就把它连 config 一起清掉。
            #   否则输入框清空了、配置里还在 → 重启按配置回填回来, 用户看到
            #   的却是"删了下次启动又出现"(真机实测)。
            self._clear_env_field(combo)

    def _reload_name_combo(self, combo):
        """按最新历史重载下拉项(保留当前输入), 并同步宽度"""
        hist_key = combo.property("hist_key")
        if not hist_key:
            return
        keep = combo.currentText()
        combo.blockSignals(True)
        combo.clear()
        combo.addItems(self._load_name_history(hist_key))
        combo.setCurrentText(keep)
        combo.blockSignals(False)
        # ★ 信号被屏蔽期间宽度不会自动重算, 这里显式补一次
        self._refresh_name_tip(combo)

    def _purge_name_history(self, hist_key, value):
        """把某个值从历史中移除(用于「检测不到的 APP 不该记历史」, 用户要求)"""
        if not hist_key or not value:
            return
        hist = self._load_name_history(hist_key)
        if value not in hist:
            return
        hist = [v for v in hist if v != value]
        st = QSettings("vacuum_test", "case_studio")
        st.setValue(hist_key, hist)
        combo = getattr(self, "app_name_edit", None)
        if combo is not None and combo.property("hist_key") == hist_key:
            keep = combo.currentText()
            combo.blockSignals(True)
            combo.clear()
            combo.addItems(hist)
            combo.setCurrentText(keep)     # 输入框保留用户所写, 只是不再进历史
            combo.blockSignals(False)

    @staticmethod
    def _load_name_history(hist_key):
        st = QSettings("vacuum_test", "case_studio")
        val = st.value(hist_key, [])
        if isinstance(val, str):
            val = [val] if val else []
        return list(val or [])[:10]

    @staticmethod
    def _push_name_history(hist_key, value):
        """把值记入历史(去重, 最近在前, 最多 10 条)"""
        if not value:
            return
        st = QSettings("vacuum_test", "case_studio")
        cur = st.value(hist_key, [])
        if isinstance(cur, str):
            cur = [cur] if cur else []
        cur = [v for v in (cur or []) if v != value]
        cur.insert(0, value)
        st.setValue(hist_key, cur[:10])

    def _save_env_field_of(self, combo):
        """combo 版环境字段保存: 写 config + 记历史 + 刷新下拉项"""
        from PySide6.QtWidgets import QComboBox as _C
        w = combo if isinstance(combo, _C) else self.sender()
        if w is None:
            return
        key = w.property("cfg_key")
        value = w.currentText().strip()
        if not key or not value:
            return
        # ★ 同值不重复保存: 从下拉点选一项时 activated 与 editingFinished 会各发一次
        #   (见 _make_name_combo 的接线), 不去重会写两次盘、运行日志出现两行相同提示
        #   (用户真机实测: 同一秒两条「配置已保存: target_device = ...」)
        if w.property("last_saved_value") == value:
            return
        try:
            update_config({key: value})
            self._set_status(f"配置已保存: {key} = {value}")
        except Exception as e:
            QMessageBox.critical(self, "保存配置失败", str(e))
            return
        w.setProperty("last_saved_value", value)
        hist_key = w.property("hist_key")
        if hist_key and w.property("record_on_save") is not False:
            self._push_name_history(hist_key, value)
            self._reload_name_combo(w)

    def _clear_env_field(self, combo):
        """把该字段对应的配置值清空(值写为 "")

        ★ 用户要求: 点 ✕ 删掉的若是「当前生效的值」, 连 config 一起清 ——
        否则输入框清空了、配置里还留着, 重启又回填回来。

        注意: 这只由「✕ 删除当前值」这个明确动作触发; 输入框手动清空后失焦
        不会清配置(_save_env_field_of 对空值直接 return), 避免误清。
        """
        key = combo.property("cfg_key")
        if not key:
            return
        try:
            update_config({key: ""})
        except Exception as e:
            QMessageBox.critical(self, "清空配置失败", str(e))
            return
        combo.setProperty("last_saved_value", "")   # 空值如今也是"已写盘"
        self._set_status(f"已清空配置: {key}")

    def _build_env_strip(self):
        """环境配置条(流式布局,窗口窄时自动换行): 设备优先,其次测试APP"""
        strip = QFrame()
        strip.setObjectName("chipStrip")
        lay = FlowLayout(strip, margin=5, spacing=6)
        self.env_strip = strip
        self.env_strip_lay = lay

        # ── APP 设备(最前) ──
        lay.addWidget(QLabel("APP设备"))
        self.device_combo = NoWheelComboBox()
        # 按最长项自适应宽度:设备标签「MuMu模拟器 (127.0.0.1:7555)」较长,
        # 默认策略会截断显示不全
        self.device_combo.setSizeAdjustPolicy(QComboBox.AdjustToContents)
        self.device_combo.setMinimumContentsLength(18)
        self.device_combo.setToolTip("自动检测 adb 在线的真机/模拟器,选择执行设备")
        lay.addWidget(self.device_combo)

        refresh_btn = QPushButton("↻")
        refresh_btn.setToolTip("重新检测在线设备")
        refresh_btn.clicked.connect(self._refresh_devices)
        lay.addWidget(refresh_btn)

        sep = QLabel("|")
        sep.setStyleSheet("color:#e2e8f0;")
        lay.addWidget(sep)

        # ── 测试APP ──
        lay.addWidget(QLabel("测试APP"))
        self.app_name_edit = self._make_name_combo(
            "测试APP名称(中文/英文均可),作为包名自动检测依据", "app.name",
            "hist/app_name", record_on_save=False)   # 仅检测成功才记历史
        lay.addWidget(self.app_name_edit)

        self.detect_btn = QPushButton("🔍 检测")
        self.detect_btn.setToolTip("按APP名称在设备已装应用中匹配包名,并自动解析启动页")
        self.detect_btn.clicked.connect(self.on_detect_app)
        lay.addWidget(self.detect_btn)

        # 包名/启动页不常驻界面: 点「检测」后结果直接显示在右侧状态文字,并写入配置

        lay.addWidget(QLabel("设备名称"))
        self.device_name_edit = self._make_name_combo(
            "APP 内的扫地机设备名称(如 SE3L),前置阶段自动点击进入该设备页",
            "target_device", "hist/device_name")
        lay.addWidget(self.device_name_edit)
        # ★ env_status 不放在这条流式布局里(会被长文本撑宽) —— 见 _build_hint_row
        return strip

    def _fill_env_from_config(self):
        cfg = {}
        try:
            cfg = load_config()
        except Exception:
            pass
        app = cfg.get("app", {})
        # ★ YAML 会把纯数字值解析成 int(如 target_device: 111), 必须转字符串
        #   —— 否则 setCurrentText(int) 抛 TypeError, 窗口构造直接失败(启动"卡住")
        self.app_name_edit.setCurrentText(str(app.get("name") or ""))
        self.device_name_edit.setCurrentText(str(cfg.get("target_device") or ""))
        # ★ 登记"当前已写盘的值": 启动回填的值本来就是 config 里的值, 不算一次修改。
        #   否则用户只是点一下输入框再点到别处(editingFinished, 值没变)就会触发一次
        #   "保存" —— 不但重复写盘, 还会把这个值重新记回历史, 等于把用户刚用 ✕
        #   删掉的历史项又撤销回来(用户真机实测: 删了下次启动又出现)。
        for c in (self.app_name_edit, self.device_name_edit):
            c.setProperty("last_saved_value", c.currentText().strip())
        self._refresh_devices()

    # ── 设备检测 ──
    def _refresh_devices(self):
        """后台线程扫描设备并回填下拉框(检测在 GUI 线程跑会卡死界面)"""
        if getattr(self, "_scan_thread", None) and self._scan_thread.isRunning():
            return                       # 上一次扫描还没完,避免堆积
        self.device_combo.blockSignals(True)
        self.device_combo.clear()
        self.device_combo.addItem("正在检测设备...", None)
        self.device_combo.blockSignals(False)
        self._set_status("正在检测设备...")
        try:
            cfg = load_config()
        except Exception:
            cfg = {}
        self._scan_thread = DeviceScanThread(cfg, self)
        self._scan_thread.done.connect(self._fill_devices)
        self._scan_thread.start()

    def _fill_devices(self, devices, err):
        """设备扫描结果回填(GUI 线程,由 DeviceScanThread.done 触发)"""
        self.device_combo.blockSignals(True)
        self.device_combo.clear()
        if err:
            self._set_status(f"adb 检测失败: {err}")
        elif devices:
            self.env_status.setText("")
        if not devices:
            self.device_combo.addItem("未检测到设备(检查 adb)", None)
        for dev in devices:
            self.device_combo.addItem(dev["label"], dev["id"])
        self.device_combo.blockSignals(False)

    def _build_case_list(self):
        """用例列表面板:Test_cases/ 下全部用例,复选框勾选参与批量执行。
        每行右侧 ↑/↓ 箭头调整执行顺序,顺序写回各用例 YAML 顶层 case_order 字段。
        位于环境条(设备)下方,与组/用例信息条左右并排。返回面板容器。"""
        panel = QWidget()
        v = QVBoxLayout(panel)
        v.setContentsMargins(0, 0, 0, 0)
        v.setSpacing(2)
        head = QHBoxLayout()
        list_title = QLabel("用例列表")   # 与「测试步骤详情」同一标题样式(用户要求)
        list_title.setStyleSheet("color:#2563eb; font-weight:bold; font-size:13px;")
        head.addWidget(list_title)
        head.addStretch(1)
        self.all_btn = QPushButton("全选")
        self.all_btn.setToolTip("全选/反选: 优先作用于当前所选 APP 组")
        self.all_btn.clicked.connect(self.on_toggle_all_cases)
        head.addWidget(self.all_btn)
        sort_btn = QPushButton("排序")
        sort_btn.setToolTip("按组名+用例名排序当前列表, 并写回 case_order")
        sort_btn.clicked.connect(self.on_sort_cases)
        head.addWidget(sort_btn)
        # ★ 列表头部的「删除」按钮已去掉(用户 2026-10-19): 删除是危险动作,
        #   统一收进右键菜单, 避免误点。on_delete_selected 仍由右键菜单调用。
        v.addLayout(head)

        # ★ self.case_list 必须指向真正的 QListWidget(曾被 panel 覆盖,
        #   导致勾选/运行时 AttributeError)
        self.case_list = CaseListWidget()
        self.case_list.setObjectName("caseList")
        self.case_list.set_owner(self)
        self.case_list.setIconSize(QSize(CASE_CHIP_W + _LAMP_SIZE + 8, _LAMP_SIZE + 6))
        self.case_list.setFixedWidth(170)    # 缩短一点(用户 2026-12-01);高度随步骤详情区填满右列
        self._case_states = {}               # path → 'running'/'passed'/'failed'(状态灯)
        #: 右键/快捷键"复制用例"的源文件(进程内剪贴板; 不走系统剪贴板, 避免路径泄露到别处)
        self._case_clipboard = None
        self._collapsed_groups = set()       # 折叠的组目录名
        #: 见过哪些组 —— 只对"第一次见到"的组做默认折叠, 用户手动展开过的不再动它
        self._known_groups = set()
        # ★ 折叠状态要**跨启动记住**(用户要求: 下次打开保持原状)。
        #   存"展开过的组"(而不是折叠的): 新出现的组天然不在里面 -> 默认折叠,
        #   正好也满足"默认收回 APP 组"。
        self._expanded_saved = self._load_expanded_groups()
        self._group_order = self._load_group_order()
        # ★ 勾选态的**模型层**表示(路径集合)。不能只依赖 QListWidget 的 checkState:
        #   折叠组的用例行根本不生成, 每次重建列表都会把它们的勾选丢掉(用户实测:
        #   勾好用例 → 收起该组整理视图 → 点运行, 那些用例不会跑, 而折叠态下连
        #   "没勾上"都看不见)。勾选是"将要执行什么"的唯一依据, 必须独立于视图。
        self._checked = set()
        self._all_case_paths = []            # 最近一次填充的用例顺序(含折叠组)
        self._fill_case_list()
        self.case_list.itemClicked.connect(self._on_case_item_clicked)
        self.case_list.itemChanged.connect(self._on_case_check_changed)
        self.case_list.moved.connect(self.on_case_rows_dropped)
        v.addWidget(self.case_list)
        return panel

    # ── 用例排序(case_order 写入用例 YAML) ──

    @staticmethod
    def _read_case_order(path):
        """读用例 YAML 顶层 case_order;缺失/非法返回 None"""
        try:
            with open(path, encoding="utf-8") as f:
                data = yaml.safe_load(f) or {}
            v = data.get("case_order")
            return int(v) if isinstance(v, (int, float)) else None
        except Exception:
            return None

    @staticmethod
    def _write_case_order(path, n):
        """文本级写入顶层 case_order 行(不重排 YAML、不丢注释、不翻转换行符;
        update_config 的教训:newline='' 读写,原 CRLF/LF 原样保留)"""
        with open(path, encoding="utf-8", newline="") as f:
            text = f.read()
        new_text, cnt = re.subn(r"(?m)^case_order:.*$", f"case_order: {n}", text, count=1)
        if cnt == 0:
            # 无该行则插入:跳过文件头注释块,插到第一个实质行之前
            eol = "\r\n" if "\r\n" in text else "\n"
            lines = text.splitlines(keepends=True)
            idx = 0
            for ln in lines:
                s = ln.strip()
                if s and not s.startswith("#"):
                    break
                idx += 1
            lines.insert(idx, f"case_order: {n}{eol}")
            new_text = "".join(lines)
        with open(path, "w", encoding="utf-8", newline="") as f:
            f.write(new_text)

    def _load_battery_monitor_settings(self):
        """恢复上次的电量监测启用状态与参数(用户 2026-11-03)。"""
        try:
            st = QSettings("vacuum_test", "case_studio")
            self.batt_enabled = (
                str(st.value("batt_monitor/enabled", "false")).lower() == "true")
            self.batt_step = max(1, int(st.value("batt_monitor/step", 5)))
            self.batt_interval = max(5, int(st.value("batt_monitor/interval", 60)))
            sc = str(st.value("batt_monitor/start_case", "") or "").strip()
            sd = str(st.value("batt_monitor/start_desc", "") or "").strip()
            self.batt_start = {"case": sc, "desc": sd} if sc and sd else None
        except Exception:
            pass
        self._update_batt_btn_text()

    def _save_battery_monitor_settings(self):
        try:
            st = QSettings("vacuum_test", "case_studio")
            st.setValue("batt_monitor/enabled",
                        "true" if self.batt_enabled else "false")
            st.setValue("batt_monitor/step", self.batt_step)
            st.setValue("batt_monitor/interval", self.batt_interval)
            start = self.batt_start or {}
            st.setValue("batt_monitor/start_case", start.get("case", ""))
            st.setValue("batt_monitor/start_desc", start.get("desc", ""))
        except Exception:
            pass

    def _update_batt_btn_text(self):
        self.batt_btn.setText("电量监测：启用" if self.batt_enabled
                              else "电量监测：关闭")

    def on_battery_settings(self):
        """弹窗配置电量监测; 确定才写回, 取消不动。"""
        dlg = BatteryMonitorDialog(
            self.batt_enabled, self.batt_step, self.batt_interval, parent=self,
            case_steps=battery_start_options(self._checked_case_paths()),
            start=self.batt_start)
        if dlg.exec() != QDialog.Accepted:
            return
        (self.batt_enabled, self.batt_step, self.batt_interval,
         self.batt_start) = dlg.values()
        self._update_batt_btn_text()
        self._save_battery_monitor_settings()
        self._set_status("已启用电量监测(本轮运行时采样)"
                         if self.batt_enabled else "已关闭电量监测")

    def _battery_monitor_config(self):
        """传给 RunWorker 的电量监测配置; 未启用返回 None。"""
        if not self.batt_enabled:
            return None
        cfg = {"enabled": True, "step_pct": self.batt_step,
               "interval": self.batt_interval}
        if self.batt_start:
            cfg["start"] = dict(self.batt_start)
        return cfg

    def _load_expanded_groups(self):
        """读回上次**展开**过的组名(用户要求: 折叠状态跨启动保持原状)。

        存"展开的"而不是"折叠的": 新出现的组天然不在里面 -> 默认折叠, 正好满足
        "APP 组默认收回"。读失败/没记录过都返回空集(即全部按默认折叠)。
        """
        try:
            v = QSettings("vacuum_test", "case_studio").value("ui/expanded_groups")
            return set(v) if isinstance(v, (list, tuple)) else set()
        except Exception:
            return set()

    def _save_expanded_groups(self):
        """把"已展开的组"写回 QSettings(关窗口/切组时都调, 保证下次还原)。

        ★ 列表**读不到就一个字都不写**(F11): 原来无条件覆盖, 而 CASES_DIR 读不到
          (目录被挪走/临时不可访问)时 _list_group_dirs() 返回空 → 写进去一个空集合,
          用户攒下来的展开状态被一次静默清空。空集合也一律不写 —— 那同样是
          "这次没读到组", 而不是"用户把组都删了"。残留的旧组名无害: 还原时只对
          当前存在的组查表。
        """
        try:
            groups = set(self._list_group_dirs())
            if not groups:
                return
            QSettings("vacuum_test", "case_studio").setValue(
                "ui/expanded_groups", sorted(groups - self._collapsed_groups))
        except Exception as e:
            log.debug(f"[ui] 保存组展开状态失败(忽略): {e}")

    def _list_group_dirs(self):
        """Test_cases/ 下的组目录(APP 分组)列表,按名称排序"""
        if not os.path.isdir(CASES_DIR):
            return []
        return sorted(d for d in os.listdir(CASES_DIR)
                      if os.path.isdir(os.path.join(CASES_DIR, d))
                      and not d.startswith((".", "_")))

    def _fill_case_list(self, order_paths=None):
        """(重)填充用例列表:**按组目录分节显示**(Test_cases/<APP名>/ = 一组),
        组内按 case_order 升序(缺失排末尾)。组头行不可选/不可勾/不可拖,
        点击组头可折叠/展开该组。order_paths 给定时按它排;
        Test_cases/ 外的当前打开文件也追加显示。"""
        import glob
        # ★ 新出现的组**默认收起**(用户要求: 用例列表默认收回 APP 组, 不要展开)。
        #   只对"第一次见到的组"这样做: 用户手动展开过的组记在 _known_groups 里,
        #   之后重建列表不会又把它收回去(否则每次刷新都白展开一次)。
        for g in self._list_group_dirs():
            if g not in self._known_groups:
                self._known_groups.add(g)
                # 上次展开过的组保持展开; 其余(含新出现的组)默认收起
                if g not in self._expanded_saved:
                    self._collapsed_groups.add(g)
        if order_paths is None:
            infos = []
            for g in self._list_group_dirs():
                gdir = os.path.join(CASES_DIR, g)
                # ★ .yml 也是合法用例(is_case_file 认), 列表不能只扫 .yaml ——
                #   否则从外部打开/重命名保留的 .yml 在列表里"消失"
                files = (glob.glob(os.path.join(gdir, "*.yaml"))
                         + glob.glob(os.path.join(gdir, "*.yml")))
                for p in sorted(files):
                    if not is_case_file(p):
                        continue        # 前置条件等非用例文件不进列表
                    infos.append((p, g, self._read_case_order(p)))
            extra = self.case_path
            if (extra and os.path.isfile(extra)
                    and all(os.path.abspath(extra) != os.path.abspath(p) for p, *_ in infos)
                    and extra.lower().endswith((".yaml", ".yml"))
                    and CASES_DIR.lower() not in os.path.abspath(extra).lower()):
                infos.append((extra, "未分组", self._read_case_order(extra)))
            # 组顺序: 手动排序过的优先(组头 ↑↓ 保存), 其余按组名
            rank = {str(g).lower(): i
                    for i, g in enumerate(self._group_order or [])}
            infos.sort(key=lambda it: (
                rank.get(it[1].lower(), len(rank) + 1),
                it[1].lower(), it[2] is None, it[2] or 0,
                os.path.basename(it[0])))
            paths = [p for p, *_ in infos]
            groups = {p: g for p, g, _ in infos}
        else:
            paths = list(order_paths)
            # ★ 折叠组的用例行不在可见列表中, 数据必须补全 ——
            #   否则折叠组会被误判为空组, 错插「暂无用例」占位(用户实测)
            import glob as _glob
            for g in self._list_group_dirs():
                if g in self._collapsed_groups:
                    files = (_glob.glob(os.path.join(CASES_DIR, g, '*.yaml'))
                             + _glob.glob(os.path.join(CASES_DIR, g, '*.yml')))
                    for p in files:
                        if not is_case_file(p):
                            continue
                        if p not in paths:
                            paths.append(p)
            groups = {p: os.path.basename(os.path.dirname(p)) for p in paths}
        # ★ 勾选态从**模型层**取, 不是从可见行采集 —— 折叠组的用例行不存在,
        #   从行采集会把它们的勾选丢掉(见 __init__ 里 self._checked 的说明)。
        checked = set(self._checked)
        self._all_case_paths = list(paths)   # 供 _checked_case_paths 使用(含折叠组)
        cur_item = self.case_list.currentItem()
        cur = cur_item.data(Qt.UserRole) if cur_item else None
        self.case_list.clear()
        last_group = object()
        for path in paths:
            group = groups.get(path) or "未分组"
            collapsed = group in self._collapsed_groups
            # ── 组头行(组变化时插入;不可选/不可勾/不可拖;点击折叠/展开) ──
            if group != last_group:
                head = QListWidgetItem(("▸ " if collapsed else "▾ ") + group)
                head.setFlags(Qt.ItemIsEnabled | Qt.ItemIsSelectable)
                hf = head.font()
                hf.setBold(True)
                head.setFont(hf)
                head.setForeground(QColor("#0284c7"))
                head.setData(Qt.UserRole, None)          # 标记: 非用例行(组头)
                head.setData(CASE_STATE_ROLE, group)     # 组名存此供折叠切换
                head.setToolTip(f"{group} 的用例组,点击折叠/展开")
                self.case_list.addItem(head)
                last_group = group
            if collapsed:
                continue               # ★ 折叠组: 该组所有用例行都不填充
            name = os.path.splitext(os.path.basename(path))[0]
            # ★ item 完全原生:checkState 勾选 + text(拖拽快照的名称来源)。
            #   不要用 setItemWidget 做行内控件 —— 会盖 indicator/拦事件/断拖拽
            item = QListWidgetItem(name)
            item.setFlags(item.flags() | Qt.ItemIsUserCheckable)
            # ★ 先设路径再设勾选: setCheckState 会触发 itemChanged, 槽要靠 UserRole
            #   认出这是哪条用例(置反了槽就只能忽略)
            item.setData(Qt.UserRole, path)
            item.setCheckState(Qt.Checked if path in checked else Qt.Unchecked)
            item.setToolTip(f"{path} | 勾选参与批量执行;点右侧箭头或拖拽调整执行顺序")
            item.setSizeHint(QSize(0, 26))   # 略高于文字行,箭头绘制/命中更从容
            state = self._case_states.get(path, "idle")
            item.setData(CASE_STATE_ROLE, state)
            # icon 位 = [启用/不启用] 状态块 + 状态灯(原生布局,不挡拖拽/选中)
            item.setIcon(case_row_icon(path in checked, state))
            self.case_list.addItem(item)
        # ★ 空组目录(还没建任何用例)也显示组头,提示"暂无用例"(用户要求可见所有 APP 组)
        rendered = {g for g in groups.values()}
        for g in self._list_group_dirs():
            if g in rendered:
                continue
            collapsed_g = g in self._collapsed_groups
            head = QListWidgetItem(("▸ " if collapsed_g else "▾ ") + g)
            head.setFlags(Qt.ItemIsEnabled | Qt.ItemIsSelectable)
            hf = head.font()
            hf.setBold(True)
            head.setFont(hf)
            head.setForeground(QColor("#0284c7"))
            head.setData(Qt.UserRole, None)
            head.setData(CASE_STATE_ROLE, g)
            head.setToolTip(f"{g} 的用例组,点击折叠/展开")
            self.case_list.addItem(head)
            if not collapsed_g:      # ★ 折叠的空组只显示组头, 不显示占位(用户实测 bug)
                hint = QListWidgetItem("　　(暂无用例)")   # 全角缩进: 显示在组头内部层级
                hint.setFlags(Qt.ItemIsEnabled)
                hint.setForeground(QColor("#94a3b8"))
                hint.setData(Qt.UserRole, None)
                self.case_list.addItem(hint)
        for i in range(self.case_list.count()):
            # cur=None(点击组头折叠)时不得匹配组头行(UserRole 同为 None),
            # 否则高亮跳到第一个组 —— 由调用方单独保持被点击组头的选中
            if cur is not None and self.case_list.item(i).data(Qt.UserRole) == cur:
                self.case_list.setCurrentRow(i)
                break
        self._update_all_btn()

    def on_precondition_failed(self, detail):
        """前置检查未通过(本轮已阻断):弹窗提醒 + 用例灯重置灰(未真正执行)"""
        if self.worker:
            for fp in self.worker.case_files:
                self.set_case_state(fp, "idle")
        QMessageBox.warning(self, "前置检查未通过",
                            f"已阻断本轮执行,后续用例不再运行:\n{detail}\n\n"
                            "请处理设备状态(充电/网络/APP)后重新运行。")

    def _reset_case_lamps_to_running(self, paths):
        """点运行的瞬间:全部勾选用例灯变黄(重新执行时先覆盖上次的绿/红)"""
        for p in paths:
            self.set_case_state(p, "running")

    def on_delete_selected(self):
        """删除当前选中的行: 用例行 = 删除该用例文件;组头行 = 删除整组目录。
        均需确认;当前正在编辑的用例被删时同步清空编辑区"""
        item = self.case_list.currentItem()
        if item is None or self.worker:
            return
        path = item.data(Qt.UserRole)
        if not path:
            # ── 删除整组 ──
            group = item.data(CASE_STATE_ROLE)
            if not group:
                return
            gdir = os.path.join(CASES_DIR, group)
            if not os.path.isdir(gdir):
                return
            n = len([f for f in os.listdir(gdir)
                     if is_case_file(os.path.join(gdir, f))])
            if QMessageBox.question(
                    self, "删除 APP 组",
                    f"确定删除组「{group}」及其全部 {n} 条用例文件?\n此操作不可恢复!"
            ) != QMessageBox.Yes:
                return
            shutil.rmtree(gdir)
            self._collapsed_groups.discard(group)
            self._known_groups.discard(group)
            # ★ 勾选态/状态灯/剪贴板都必须一起清: _checked 是"将要执行什么"的唯一
            #   真源, 留着已删路径会让运行阶段拿到不存在的文件; 复制源被删后
            #   再粘贴也只会静默失败。
            self._case_states = {
                p: s for p, s in self._case_states.items()
                if self._group_of(p) != group}
            self._checked = {p for p in self._checked
                             if self._group_of(p) != group}
            if (self._case_clipboard
                    and self._group_of(self._case_clipboard) == group):
                self._case_clipboard = None
            if self.case_path and self._group_of(self.case_path) == group:
                self._unload_case(save_pending=False)
            self._fill_case_list()
            self._set_status(f"已删除组: {group}")
            return
        # ── 删除单个用例 ──
        if not os.path.isfile(path):
            return
        name = os.path.splitext(os.path.basename(path))[0]
        if QMessageBox.question(
                self, "删除用例", f"确定删除用例「{name}」?\n此操作不可恢复!"
        ) != QMessageBox.Yes:
            return
        os.remove(path)
        self._case_states = {
            p: s for p, s in self._case_states.items()
            if not self._same_path(p, path)}
        self._checked = {p for p in self._checked
                         if not self._same_path(p, path)}
        if (self._case_clipboard
                and self._same_path(self._case_clipboard, path)):
            self._case_clipboard = None
        if self.case_path and self._same_path(self.case_path, path):
            self._unload_case(save_pending=False)
        self._fill_case_list()
        self._set_status(f"已删除用例: {name}")

    # ── 用例右键: 复制 / 粘贴(2026-10-19 用户要求) ─────────────────────────
    def _show_case_context_menu(self, pos):
        """在用例列表的 pos(视口坐标) 处弹菜单; 右键会先选中该行。"""
        item = self.case_list.itemAt(pos)
        if item is not None:
            self.case_list.setCurrentItem(item)
        menu = self._case_context_menu(item)
        if menu.actions():
            menu.exec(self.case_list.viewport().mapToGlobal(pos))

    def _case_context_menu(self, item):
        """构建右键菜单(单独抽出来便于离屏测试, 不弹窗)。"""
        menu = QMenu(self.case_list)
        if item is None:
            return menu
        path = item.data(Qt.UserRole)
        group = item.data(CASE_STATE_ROLE)
        if path:
            # ── 用例行 ──
            act_copy = menu.addAction("复制用例")
            act_copy.triggered.connect(lambda _=False, p=path: self._copy_case(p))
            target_group = os.path.basename(os.path.dirname(path))
            act_paste = menu.addAction("粘贴用例")
            act_paste.setEnabled(not self.worker and bool(self._case_clipboard)
                                 and os.path.isdir(os.path.join(CASES_DIR, target_group)))
            act_paste.triggered.connect(
                lambda _=False, g=target_group: self._paste_case_to_group(g))
            act_rename = menu.addAction("重命名用例…")
            act_rename.setEnabled(not self.worker)
            act_rename.triggered.connect(
                lambda _=False, p=path: self._rename_case_dialog(p))
            menu.addSeparator()
            act_del = menu.addAction("删除用例")
            act_del.setEnabled(not self.worker)
            act_del.triggered.connect(self.on_delete_selected)
        elif group:
            # ── 组头行 ──
            act_paste = menu.addAction(f"粘贴到「{group}」")
            act_paste.setEnabled(not self.worker and bool(self._case_clipboard)
                                 and os.path.isdir(os.path.join(CASES_DIR, group)))
            act_paste.triggered.connect(
                lambda _=False, g=group: self._paste_case_to_group(g))
            menu.addSeparator()
            act_del = menu.addAction("删除整组")
            act_del.setEnabled(not self.worker)
            act_del.triggered.connect(self.on_delete_selected)
        return menu

    def _copy_case(self, path):
        if not path or not os.path.isfile(path):
            return
        self._case_clipboard = path
        name = os.path.splitext(os.path.basename(path))[0]
        self._set_status(f"已复制用例: {name}")

    def _copy_current_case(self):
        item = self.case_list.currentItem()
        if item is not None:
            self._copy_case(item.data(Qt.UserRole))

    def _paste_current(self):
        item = self.case_list.currentItem()
        if item is None:
            return
        path = item.data(Qt.UserRole)
        group = item.data(CASE_STATE_ROLE) if not path else \
            os.path.basename(os.path.dirname(path))
        if group:
            self._paste_case_to_group(group)

    def _paste_case_to_group(self, group):
        """把剪贴板里的用例复制到 group 目录; 重名自动加 _副本/_副本2。"""
        if self.worker:
            self._set_status("用例执行中, 结束后再粘贴")
            return
        src = self._case_clipboard
        if not src or not os.path.isfile(src):
            return
        gdir = os.path.join(CASES_DIR, group)
        if not os.path.isdir(gdir):
            return
        base, ext = os.path.splitext(os.path.basename(src))
        ext = ext or ".yaml"
        dst = self._unique_case_path(gdir, base, ext)
        try:
            shutil.copy2(src, dst)       # 字节级复制: 注释/格式/编码原样保留
        except OSError as e:
            QMessageBox.warning(self, "粘贴失败", f"无法复制用例文件:\n{e}")
            return
        # ★ 粘贴出的新文件要让"用例"名也跟上文件名(否则界面上仍显示源用例名,
        #   用户会以为改不了名字)。只替换与源文件名相同的 name, 多 case 文件里
        #   自定义的用例名保持原样。
        try:
            self._rename_case_name_in_yaml(
                dst, base, os.path.splitext(os.path.basename(dst))[0])
        except OSError:
            pass                         # 名字没改成不影响文件已复制
        # 折叠组里粘贴后要让新用例可见(否则用户以为没生效)
        self._collapsed_groups.discard(group)
        self._known_groups.add(group)
        self._fill_case_list()
        target = os.path.abspath(dst)
        item = None
        for i in range(self.case_list.count()):
            p = self.case_list.item(i).data(Qt.UserRole)
            if p and os.path.abspath(p) == target:
                item = self.case_list.item(i)
                self.case_list.setCurrentRow(i)
                break
        # ★ 只选中行不够(用户 2026-10-19 复现): setCurrentRow 不发 itemClicked,
        #   右侧编辑器仍停在**原来打开的那条用例** —— 此时改「用例」名会改到旧用例,
        #   看起来就是"粘贴出来的名字改不了"。这里显式把它加载进编辑器。
        if item is not None:
            self._on_case_item_clicked(item)
        self._set_status(f"已粘贴用例: {os.path.basename(dst)}")

    @staticmethod
    def _unique_case_path(gdir, base, ext):
        """base.ext 存在时依次尝试 base_副本.ext、base_副本2.ext…"""
        cand = os.path.join(gdir, base + ext)
        if not os.path.exists(cand):
            return cand
        n = 1
        while True:
            suffix = "_副本" if n == 1 else f"_副本{n}"
            cand = os.path.join(gdir, base + suffix + ext)
            if not os.path.exists(cand):
                return cand
            n += 1

    # ── 重命名 / 名字绑定已拆到 gui/case_files.py(CaseFileMixin) ──────────

    def set_case_state(self, path, state):
        """设置用例执行状态灯:未执行置灰,执行中黄,通过绿,失败红。
        状态存在 item 的 CASE_STATE_ROLE 上,灯用 icon 位(勾选框后、名字前)"""
        self._case_states[path] = state or "idle"
        for i in range(self.case_list.count()):
            item = self.case_list.item(i)
            if item.data(Qt.UserRole) == path:
                state = self._case_states[path]
                item.setData(CASE_STATE_ROLE, state)
                apply_case_icon(self.case_list, item, state)
                break

    def _move_case(self, path, delta):
        """用例行上移/下移一行,并把新顺序 1..N 写回各用例 YAML 的 case_order"""
        if self.worker:
            return      # 运行中禁止排序: 它会把 case_order 重写进每个用例 YAML,
                        # 而 worker 是逐条 open() 读盘的 —— 时间窗内有概率读到半截文件
        paths = [self.case_list.item(i).data(Qt.UserRole)
                 for i in range(self.case_list.count())
                 if self.case_list.item(i).data(Qt.UserRole)]
        if path not in paths:
            return
        i = paths.index(path)
        j = i + delta
        if not (0 <= j < len(paths)):
            return
        paths[i], paths[j] = paths[j], paths[i]
        self._fill_case_list(order_paths=paths)
        self.case_list.setCurrentRow(j)
        self._persist_case_order(paths)

    def on_case_rows_dropped(self):
        """拖拽排序松手后:行控件已被 InternalMove 甩掉,重建并写回顺序"""
        if self.worker:
            self._fill_case_list()   # 运行中不允许改顺序: 把列表重建回原样
            return
        paths = [self.case_list.item(i).data(Qt.UserRole)
                 for i in range(self.case_list.count())
                 if self.case_list.item(i).data(Qt.UserRole)]
        if len(paths) < 2:
            return
        self._fill_case_list(order_paths=paths)
        self._persist_case_order(paths)

    def _persist_case_order(self, paths):
        """按给定顺序把 case_order=1..N 写回各用例 YAML"""
        try:
            for n, p in enumerate(paths, 1):
                self._write_case_order(p, n)
            self._set_status("已保存执行顺序到用例文件(case_order)")
            self.log_view.appendPlainText(
                "[排序] " + " → ".join(os.path.splitext(os.path.basename(p))[0]
                                       for p in paths))
        except Exception as e:
            QMessageBox.warning(self, "保存顺序失败", str(e))


    def _on_case_item_clicked(self, item):
        """单击用例行 → 右侧加载该用例编辑;单击组头行 → 折叠/展开该组(用户要求)"""
        if self.worker:
            return
        # ★ 先取行数据: 下面的 _sync_header 可能改名并重建列表, item 会失效
        path = item.data(Qt.UserRole)
        group = item.data(CASE_STATE_ROLE)
        # ★ 点击其它用例前, 把「用例」框里尚未提交的文本先落盘 —— 焦点丢失时
        #   editingFinished 不一定先于点击信号到达; 不主动提交会丢掉最后输入的名字。
        if self.case_path and not getattr(self, "_loading", False):
            self._sync_header()
        if not path:
            if group:
                if group in self._collapsed_groups:
                    self._collapsed_groups.discard(group)
                else:
                    self._collapsed_groups.add(group)
                    # ★ 收起组时,若当前编辑的用例属于该组 → 详情恢复未选中
                    #   (用例行已隐藏,继续显示其步骤会误导)
                    if (self.case_path and
                            os.path.basename(os.path.dirname(os.path.abspath(self.case_path))) == group):
                        self._unload_case()
                self._save_expanded_groups()   # 记住展开/收起(下次打开保持原状)
                self._fill_case_list()
                # ★ 选中框保持在被点击的组头上(否则重建后 cur=None 会错误
                #   匹配到第一个组头, 高亮跳到别的 APP 组 —— 用户实测)
                for i in range(self.case_list.count()):
                    it = self.case_list.item(i)
                    if (it.data(Qt.UserRole) is None
                            and it.data(CASE_STATE_ROLE) == group):
                        self.case_list.setCurrentRow(i)
                        break
            return
        if not os.path.isfile(path) or path == self.case_path:
            return
        self._flush_pending_edit()      # 切换前先落盘当前编辑(见 _flush_pending_edit)
        try:
            with open(path, encoding="utf-8") as f:
                data = yaml.safe_load(f) or {}
        except Exception as e:
            QMessageBox.critical(self, "打开失败", f"YAML 解析失败:\n{e}")
            return
        if not isinstance(data, dict) or not data.get("cases"):
            QMessageBox.warning(self, "格式不符", "文件需包含 module 与 cases 字段")
            return
        self.case_path = path
        self.data = data
        self.case_idx = 0
        self.expanded_key = None
        self.file_label.setText(_safe_relpath(path))
        self._load_case_into_ui()
        self.render_cards()
        self._refresh_case_selector()
        self._fill_case_list()   # 打开的用例必须在左侧列表可见

    def _target_group_for_bulk_check(self):
        """批量勾选(全选)的作用组: 优先"当前所选", 判不出来返回 None(=全部)。

        优先级(用户要求: **优先服务于所选的 APP 组**, 不要一次把各组全勾上):
          1. 列表里当前选中的行 —— 选中组头 → 该组; 选中用例行 → 它所在组
          2. 否则看正在编辑的用例属于哪组
          3. 都没有(空列表/未选用例) → None, 退回"全部"
        """
        cur = self.case_list.currentItem()
        if cur is not None:
            path = cur.data(Qt.UserRole)
            if path:
                return os.path.basename(os.path.dirname(os.path.abspath(path)))
            group = cur.data(CASE_STATE_ROLE)     # 组头行: 组名存在这里
            if group:
                return group
        return self._current_app_group() or None

    def _set_cases_checked(self, state, scope_group=None):
        """勾选/取消勾选用例行。

        scope_group: 只作用于该 APP 组(None=全部)。全选按钮传当前所选组 ——
        用户要求"优先服务于所选的 APP 组, 不要全部生效"。
        """
        def _group_of(p):
            return os.path.basename(os.path.dirname(os.path.abspath(p)))

        # ★ 以模型层为准更新 —— 必须覆盖**折叠组**的用例(它们的行根本不存在,
        #   只存在 self._checked 里)。原先只遍历可见行, 于是折叠的组既全选不上、
        #   也清空不掉。
        hit = 0
        for path in self._all_case_paths or []:
            if scope_group and _group_of(path) != scope_group:
                continue
            if state == Qt.Checked:
                self._checked.add(path)
            else:
                self._checked.discard(path)
            hit += 1
        # 反射到可见行(折叠组的行不存在, 靠 self._checked 在下次填充列表时恢复)
        for i in range(self.case_list.count()):
            item = self.case_list.item(i)
            p = item.data(Qt.UserRole)
            if p:
                item.setCheckState(
                    Qt.Checked if p in self._checked else Qt.Unchecked)
                apply_case_icon(self.case_list, item,
                                self._case_states.get(p, "idle"))
        self._update_all_btn()
        return hit

    def _checked_case_paths(self):
        """勾选的用例文件路径列表(勾选才参与批量执行;按列表顺序=执行顺序)

        ★ 以模型层 `self._checked` 为准, 并**包含折叠组**里已勾选的用例 ——
          折叠只是视图整理, 不该改变"将要执行什么"。原先遍历可见行, 折叠组的勾选
          既看不见也不执行(用户实测: 收起组后点运行, 那些用例被静默跳过)。
        """
        out, seen = [], set()
        for path in self._all_case_paths:          # 顺序 = 列表顺序(含折叠组在组内位置)
            if path in self._checked and path not in seen:
                out.append(path)
                seen.add(path)
        return out

    def _on_case_check_changed(self, item):
        """用户勾选/取消 → 同步到模型层(唯一真源)"""
        path = item.data(Qt.UserRole)
        if not path:                    # 组头行/占位行
            return
        if item.checkState() == Qt.Checked:
            self._checked.add(path)
        else:
            self._checked.discard(path)
        apply_case_icon(self.case_list, item,
                        self._case_states.get(path, "idle"))
        self._update_all_btn()

    def _current_device_id(self):
        return self.device_combo.currentData()

    # ── APP/设备配置 ──
    def _save_env_field(self):
        """测试APP/包名/启动页/设备名称 编辑 → 写回 config.yaml"""
        self._save_cfg_field(self.sender())

    def _save_cfg_field(self, w):
        if w is None:
            return
        key = w.property("cfg_key")
        value = w.text().strip()
        if not key or not value:
            return
        try:
            update_config({key: value})
            self._set_status(f"配置已保存: {key} = {value}")
        except Exception as e:
            QMessageBox.critical(self, "保存配置失败", str(e))

    def on_detect_app(self):
        """按 APP 名称在设备已装应用中匹配包名,并解析启动页"""
        app_name = self.app_name_edit.currentText().strip()
        if not app_name:
            QMessageBox.warning(self, "提示", "请先填写被测APP名称")
            return
        device_id = self._current_device_id()
        if not device_id:
            QMessageBox.warning(self, "提示", "未检测到在线设备,无法检测包名")
            return
        # ★ 不用全局转圈光标: 模态弹窗(选择/告警)叠加 override 栈不平衡时
        #   会残留转圈(用户实测: APP 未安装时鼠标一直转); 改为按钮禁用+状态提示
        self._set_status("检测中...")
        self.detect_btn.setEnabled(False)
        self.detect_btn.setText("检测中…")
        try:
            # ★ adb 查询放后台线程(嵌套事件循环): 设备慢时窗口不会"未响应"
            packages = run_in_background(
                lambda: app_detect.list_packages(device_id), 30000)
            matched = app_detect.match_packages(app_name, packages)
            if matched and (len(matched) == 1 or matched[0][1] > matched[1][1]):
                package = matched[0][0]
            elif matched:
                package = self._pick_app(
                    "匹配到多个应用,请选择:", [p for p, _ in matched[:8]])
            else:
                # 名称与包名对不上(如 SmartThings → com.samsung.android.oneconnect):
                # 列出已装应用让人直接选,别把路堵死
                package = self._pick_app(
                    f"按名称「{app_name}」未匹配到已装应用。\n"
                    "请从设备已装应用中选择(或在 common/app_detect.py 的 "
                    "_APP_ALIASES 里登记别名):",
                    packages)
            if package is None:
                self.env_status.setText("")
                self._purge_name_history("hist/app_name", app_name)   # 未检测到 → 不记历史
                return
            activity = run_in_background(
                lambda: app_detect.detect_main_activity(device_id, package) or "",
                30000)
            update_config({"app.package": package, "app.main_activity": activity})
            # ★ 检测成功才记历史(用户要求), 并刷新下拉
            self._push_name_history("hist/app_name", app_name)
            self._reload_name_combo(self.app_name_edit)
            self._set_status(
                f"检测结果: {package} → {activity or '启动页未识别'}(已写入配置)")
        except Exception as e:
            QMessageBox.critical(self, "检测失败", f"{type(e).__name__}: {e}")
            self.env_status.setText("")
            self._purge_name_history("hist/app_name", app_name)       # 检测失败 → 不记历史
        finally:
            self.detect_btn.setEnabled(True)
            self.detect_btn.setText("🔍 检测")
            # 兜底: 清空可能残留的全局光标覆盖栈(任何路径都不留转圈)
            while QApplication.overrideCursor() is not None:
                QApplication.restoreOverrideCursor()

    def _pick_app(self, prompt, options):
        """弹选择框,返回选中的包名;取消或无候选返回 None"""
        if not options:
            QMessageBox.warning(self, "未找到应用", "设备上没有可选的第三方应用。")
            return None
        from PySide6.QtWidgets import QInputDialog
        sel, ok = QInputDialog.getItem(self, "选择APP", prompt, options, 0, False)
        return sel if ok else None

    # ── 前置条件(可编辑/可新增) ──

    def _load_preconditions(self, app_group=None):
        """当前 APP 组的前置项; 同时记下来源(供菜单显示)。

        ★ 用户要求(2026-09-24): 前置条件与 APP 组绑定 —— 切到某组用例就用那组的。
          优先级(见 core.session.preconditions_for_group):
            组目录 preconditions.yaml → config.yaml 全局 → 内置默认
        """
        from core.session import preconditions_for_group
        group = self._current_app_group() if app_group is None else app_group
        items, source = preconditions_for_group(group)
        if source == "default":
            # 全新环境: 把默认项落到 config(保持旧版行为, 用户能直接编辑)
            try:
                from core.driver import save_preconditions
                save_preconditions(items)
            except Exception:
                pass
        self._pre_source, self._pre_group = source, group
        return items

    def _refresh_preconditions_for_case(self):
        """切换用例后让前置条件跟随该用例的 APP 组(用户要求)"""
        if not hasattr(self, "pre_menu"):
            return
        group = self._current_app_group()
        if group == getattr(self, "_pre_group", None):
            return                      # 同组不重载, 免得覆盖还没保存的勾选改动
        self.preconditions = self._load_preconditions(group)
        self._build_pre_menu()

    def _save_preconditions(self):
        """保存前置条件: 有当前组 → 写组目录; 没选用例 → 写 config.yaml"""
        group = self._current_app_group()
        try:
            if group:
                from core.driver import save_group_preconditions
                save_group_preconditions(group, self.preconditions)
            else:
                from core.driver import save_preconditions
                save_preconditions(self.preconditions)
            return True
        except Exception as e:
            QMessageBox.critical(self, "保存失败", str(e))
            return False

    def _current_app_group(self):
        """当前 APP 组 = 正在编辑的用例所在目录名(供模板下拉用)"""
        if not self.case_path:
            return ""
        return os.path.basename(os.path.dirname(os.path.abspath(self.case_path)))

    def _pre_label(self, item):
        from core.session import item_label
        return item_label(item)

    def _build_pre_menu(self):
        """按当前前置项列表重建菜单(勾选=启用; 底部「设置…」增删改)

        ★ 菜单顶部显示"这些前置条件属于哪个 APP 组 / 来源", 避免误以为全局共用。
        """
        self.pre_menu.clear()
        src = {"group": "本组配置", "global": "全局兜底(config.yaml)",
               "default": "默认项"}.get(getattr(self, "_pre_source", ""), "")
        group = self._current_app_group() or "(未选用例)"
        head = self.pre_menu.addAction(f"当前组: {group} · {src}")
        head.setEnabled(False)
        self.pre_menu.addSeparator()
        self.pre_actions = {}
        for i, item in enumerate(self.preconditions):
            on = bool(item.get("enabled", True))
            # Win11 原生勾选标记不可见: 文字前缀 + 绿/灰圆点图标表明状态
            a = QAction(("启用 · " if on else "不启用 · ")
                        + self._pre_label(item), self.pre_menu)
            a.setCheckable(True)
            a.setChecked(on)
            a.setIcon(state_dot_icon(on))
            a.setToolTip("点击切换启用/不启用; 需要改参数或增删请点下方「设置前置条件…」")
            a.toggled.connect(lambda on, k=i: self._toggle_precondition(k, on))
            self.pre_menu.addAction(a)
            self.pre_actions[i] = a
        self.pre_menu.addSeparator()
        self.pre_menu.addAction("设置前置条件…", self.on_edit_preconditions)

    def _toggle_precondition(self, idx, on):
        """勾选=启用; 立即落盘(按组存), 免得切组/重启后勾选状态丢失"""
        if self.worker:
            return      # 运行中不让改前置: 本轮用的是启动时导出的那份, 改了只会让
                        # 界面显示与实际执行对不上
        if 0 <= idx < len(self.preconditions):
            self.preconditions[idx]["enabled"] = bool(on)
            act = self.pre_actions.get(idx)
            if act is not None:
                item = self.preconditions[idx]
                act.setText(("启用 · " if on else "不启用 · ")
                            + self._pre_label(item))
                act.setIcon(state_dot_icon(bool(on)))
            self._save_preconditions()

    def on_precondition_retry(self, detail):
        """前置检测失败 → 暂停等待用户处理(用户 2026-10-15): 在设备上排除故障后
        点「重试前置」从失败项继续; 点「取消运行」结束本次执行。
        ★ 弹窗期间执行线程阻塞在应答事件上(设备保持现状, 即"暂停排除故障")。"""
        box = QMessageBox(self)
        box.setIcon(QMessageBox.Warning)
        box.setWindowTitle("前置检测未通过")
        box.setText("前置检测有失败项, 执行已暂停")
        box.setInformativeText(
            f"{detail}\n\n"
            "请先在设备/APP 上排除故障(保持当前界面), 然后选择:")
        retry = box.addButton("重试前置", QMessageBox.AcceptRole)
        box.addButton("取消运行", QMessageBox.RejectRole)
        box.setDefaultButton(retry)
        box.exec()                     # 模态: 居中于主窗口并置顶
        if self.worker:
            self.worker.resolve_precondition_retry(box.clickedButton() is retry)

    def crop_template_for_step(self, current_name="", on_saved=None):
        """**裁剪模板**(用户 2026-10-16): 连当前设备截屏 → 在截图上点选位置自动裁切 →
        命名 → 保存到本 APP 组的 `templates/` → 回填到步骤的模板框。

        为什么要做进界面: 模板与真机界面尺度/内容对不上, 匹配就会"同形按钮互相误匹配"
        —— 实测三星三个圆按钮的旧模板都要放大 1.5~2 倍才命中, 于是互相串位(点错按钮)。
        在**该设备上、看着当前画面**裁, 是唯一能根治的办法; 弹窗里还会**当场给匹配百分比**
        (含"屏上还有几处也像它"), 不合格的模板在保存前就能看出来。

        on_saved: 保存成功后的回调(fn(文件名)), 用于把新模板回填到模板下拉框。
        """
        try:
            import uiautomator2 as u2
            dev_id = self.device_combo.currentData()
            # ★ 截图/连接放后台线程: u2 在设备卡顿时要好几秒, 不能冻住界面
            frame = run_in_background(
                lambda: u2.connect(dev_id).screenshot(format="opencv"), 30000)
        except Exception as e:
            QMessageBox.warning(self, "裁剪模板",
                                f"连接设备失败: {type(e).__name__}: {e}\n"
                                "请确认设备已连接(工具栏左上角选对设备)")
            return
        from core import vision as _vision
        # TemplateCropDialog 从本模块**模块级**的名字取(见文件末尾的 re-export)
        group = _vision.current_app_group() or "未分组"
        tdir = _vision.group_templates_dir(group)
        # 默认名: 用现值的名字(改一版就覆盖)/ 或按时间戳
        default = current_name or time.strftime("模板_%m%d_%H%M%S")
        dlg = TemplateCropDialog(frame, tdir, default_name=default, parent=self)
        if dlg.exec() != QDialog.Accepted or not dlg.saved_name:
            return
        self.status_label.setText(f"模板已保存: {dlg.saved_name}({group}/templates)")
        if on_saved:
            try:
                on_saved(dlg.saved_name)
            except Exception as e:
                log.debug(f"[裁剪模板] 回填失败: {e}")

    def preview_compare_area(self, region_text):
        """预览对比范围(用户 2026-10-14): 连当前设备截屏 → 按范围画标注图 → 弹窗。
        范围非法/设备未连接都转警告框, 不打断编辑。"""
        from core.actions.asserts import preview_region
        try:
            if not str(region_text or "").strip():
                QMessageBox.warning(
                    self, "预览对比范围",
                    "对比范围是空的 —— 会用默认中部区域\n"
                    "(10%,30%-90%,80%); 填上后可预览自定义范围")
                region_text = ""
            import uiautomator2 as u2
            dev_id = self.device_combo.currentData()
            # ★ 截图放后台线程: 设备慢时不让界面"未响应"
            frame = run_in_background(
                lambda: u2.connect(dev_id).screenshot(format="opencv"), 30000)
            path, desc = preview_region(frame, region_text)
        except ValueError as e:
            QMessageBox.warning(self, "对比范围有误", str(e))
            return
        except Exception as e:
            QMessageBox.warning(self, "预览失败",
                                f"{type(e).__name__}: {e}\n请确认设备已连接")
            return
        dlg = ImageViewDialog(path, parent=self)
        dlg.setWindowTitle(f"对比范围预览 - {desc}")
        dlg.exec()

    def on_edit_status_words(self):
        """故障/空闲词配置弹窗(用户 2026-10-13): 写 config.yaml + 同步全局词表,
        当轮后续步骤立即用上新词表(不重启)。"""
        fault, idle, fault_n, idle_n = self._load_status_words_from_config()
        dlg = StatusWordsDialog(fault, idle,
                                fault_streak=fault_n, idle_streak=idle_n,
                                parent=self)
        if dlg.exec():
            log.info(f"[故障检测] 已更新(运行时即时生效): "
                     f"故障={dlg.fault_texts!r}(连续{dlg.fault_streak_value}次), "
                     f"空闲={dlg.idle_texts!r}(连续{dlg.idle_streak_value}次)")

    def _load_status_words_from_config(self):
        """从 config.yaml 读 runner.fault_texts / runner.idle_texts / *streak, 同步到全局。
        返回当前值便于弹窗预填。无 config/无键 → 用内置默认。"""
        from core import driver, session
        try:
            cfg = driver.load_config() or {}
        except Exception:
            cfg = {}
        r = cfg.get("runner", {}) if isinstance(cfg, dict) else {}
        fault = str(r.get("fault_texts") or "")
        idle = str(r.get("idle_texts") or "")
        # 读 streak: 非法值/_clamp_streak 兜底(空字符串/字母/0/-1 都会回默认 3)
        fault_n = session._clamp_streak(r.get("fault_streak"))
        idle_n = session._clamp_streak(r.get("idle_streak"))
        try:
            session.set_status_words(fault, idle,
                                     fault_streak=fault_n, idle_streak=idle_n)
        except Exception:
            pass
        return fault, idle, fault_n, idle_n
        return fault, idle

    def on_edit_preconditions(self):
        """打开设置对话框: 增删改/排序前置条件, 保存到当前 APP 组"""
        if self.worker:
            return      # 运行中不让改前置(本轮已用启动时导出的那份)。另外对话框里的
                        # 步骤编辑器会改 vision 的模块级模板上下文, 运行中打开会把
                        # 正在跑的用例的模板解析指向别的 APP 组。
        dlg = PreconditionsDialog(self.preconditions, self,
                                  app_group=self._current_app_group())
        if dlg.exec() != QDialog.Accepted:
            return
        self.preconditions = dlg.values()
        if self._save_preconditions():
            group = self._current_app_group()
            self._pre_source = "group" if group else "global"
            self._set_status(f"前置条件已保存({group or '全局'})", self.status_label)
        self._build_pre_menu()

    def _selected_preconditions(self):
        """当前启用中的前置项(执行时传给 RunWorker)"""
        return [dict(x) for x in self.preconditions if x.get("enabled", True)]

    def _pre_items_by_group(self, case_files):
        """执行前: 按要跑的用例收集每个 APP 组的前置项(用户要求: 前置随组)。

        当前编辑的组直接用界面上这份(可能刚勾/去勾过); 其它组从磁盘读该组配置。
        """
        from core.session import preconditions_for_group
        cur = self._current_app_group()
        out = {}
        for fp in case_files:
            group = os.path.basename(os.path.dirname(os.path.abspath(fp)))
            if group in out:
                continue
            items = self.preconditions if group == cur else preconditions_for_group(group)[0]
            out[group] = [dict(x) for x in items if x.get("enabled", True)]
        return out

    def _build_chip_strip(self):
        """测试步骤详情区标题 + 用例组/用例/优先级/步骤间隔/添加步骤(流式布局)"""
        strip = QFrame()
        strip.setObjectName("chipStrip")
        lay = FlowLayout(strip, margin=5, spacing=6)

        # ★ 区块标题: 测试步骤详情(用户要求;之后依次是 用例组/用例/优先级/间隔/添加步骤)
        title = QLabel("测试步骤详情")
        title.setStyleSheet("color:#2563eb; font-weight:bold; font-size:13px;")
        lay.addWidget(title)
        # ★ 「用例组」输入框已去掉(用户 2026-10-19): 左侧列表已经按 APP 组分组,
        #   这个字段只是 YAML 里的 module, 报告实际按**用例名**分表, 它早就不再
        #   影响任何结果 —— 留着只会让人以为它要和 APP 组一致。YAML 里原有
        #   module 值保持不动(兼容旧文件/外部脚本)。
        lay.addWidget(QLabel("用例"))
        self.case_name_edit = QLineEdit()
        self.case_name_edit.setObjectName("caseName")
        self.case_name_edit.setFixedWidth(120)
        self.case_name_edit.setToolTip(
            "用例名, 写入 YAML 的 cases[].name; 左侧列表显示的是文件名, 右键可重命名")
        self.case_name_edit.editingFinished.connect(self._sync_header)
        lay.addWidget(self.case_name_edit)

        # 多 case 文件的用例切换器(单 case 文件自动隐藏)
        self.case_combo = NoWheelComboBox()
        self.case_combo.setToolTip("该文件包含多个用例,选择当前编辑的用例")
        self.case_combo.currentIndexChanged.connect(self._on_case_switched)
        self.case_combo.setVisible(False)
        lay.addWidget(self.case_combo)
        lay.addWidget(QLabel("优先级"))
        self.priority_combo = NoWheelComboBox()
        self.priority_combo.addItems(["P0", "P1", "P2"])
        self.priority_combo.setFixedWidth(64)
        self.priority_combo.currentTextChanged.connect(self._sync_header)
        lay.addWidget(self.priority_combo)
        lay.addWidget(QLabel("间隔s"))
        self.case_wait_edit = QLineEdit()
        self.case_wait_edit.setFixedWidth(46)
        self.case_wait_edit.setValidator(QIntValidator(0, 9999))
        self.case_wait_edit.editingFinished.connect(self._sync_header)
        lay.addWidget(self.case_wait_edit)
        # ★ 「＋添加步骤」排在间隔之后(用户要求的字段顺序)
        self.add_btn = QPushButton("＋ 添加步骤")
        self.add_btn.setObjectName("chipBtn")
        self.add_btn.setToolTip("向当前用例添加步骤")
        self.add_btn.setMenu(make_action_menu(self.add_btn, self.add_step))
        lay.addWidget(self.add_btn)

        line = QLabel("|")
        line.setStyleSheet("color:#e2e8f0;")
        lay.addWidget(line)

        self._quick_btns = []
        for key in QUICK_ACTIONS:
            if key == "sleep":
                label, cat = "延时", "时间"     # 快捷条上用短名
            else:
                a = schema.ACTION_BY_KEY[key]
                label, cat = a["label"], a["category"]
            b = QPushButton(label)
            b.setObjectName("chipBtn")
            b.setToolTip(f"添加「{label}」步骤(分类: {cat})")
            b.clicked.connect(lambda _, k=key: self.add_step(k))
            lay.addWidget(b)
            self._quick_btns.append(b)
        self.step_count_label = QLabel("")
        self.step_count_label.setStyleSheet("color:#2563eb; font-weight:bold;")
        lay.addWidget(self.step_count_label)
        collapse_btn = QPushButton("收起全部")
        collapse_btn.setObjectName("chipBtn")
        collapse_btn.setToolTip("折叠全部展开中的步骤卡片")
        collapse_btn.clicked.connect(self._collapse_all)
        lay.addWidget(collapse_btn)
        return strip

    def _collapse_all(self):
        self.expanded_key = None
        self.render_cards()

    # ── 步骤卡片列表 ──
    def _make_cards_area(self):
        self.cards_scroll = QScrollArea()
        self.cards_scroll.setWidgetResizable(True)
        host = QWidget()
        self.cards_lay = QVBoxLayout(host)
        self.cards_lay.setContentsMargins(2, 2, 6, 2)
        self.cards_lay.setSpacing(6)
        self.cards_lay.addStretch()
        self.cards_scroll.setWidget(host)
        return self.cards_scroll

    def render_cards(self):
        while self.cards_lay.count() > 1:  # 末尾 stretch 保留
            item = self.cards_lay.takeAt(0)
            if item.widget():
                item.widget().hide()  # 先隐藏再延迟销毁,杜绝重渲染瞬间残留
                item.widget().deleteLater()
        for i in range(len(self.steps)):
            step = self.steps[i]
            self.cards_lay.insertWidget(self.cards_lay.count() - 1, StepCard(self, i))
            # 父卡片(或其子步骤)展开时, then/else/循环体 的子步骤都以缩进子卡片紧随其后
            ek = self.expanded_key
            if ek and ek[0] == i:
                for branch in ("then", "else", "do"):
                    subs = step.get(branch)
                    if not isinstance(subs, list):
                        continue
                    for j in range(len(subs)):
                        self.cards_lay.insertWidget(
                            self.cards_lay.count() - 1,
                            StepCard(self, i, parent_index=i, sub_index=j, branch=branch))
        self.step_count_label.setText(f"共 {len(self.steps)} 步")
        self._refresh_yaml_text()

    def expand_card(self, key):
        # 收起焦点控件,触发 editingFinished 把未提交的编辑写回步骤
        focused = self.focusWidget()
        if focused is not None:
            focused.clearFocus()
        self.expanded_key = key
        self.render_cards()

    def _auto_save(self):
        """编辑自动保存(防抖 300ms): 停止编辑后写盘一次,
        避免勾选切换时的连续写盘抖动;「保存」按钮为手动强制保存"""
        if self.worker or not self.case_path:
            return
        if getattr(self, "_autosave_timer", None) is None:
            from PySide6.QtCore import QTimer as _QTimer
            self._autosave_timer = _QTimer(self)
            self._autosave_timer.setSingleShot(True)
            self._autosave_timer.setInterval(300)
            self._autosave_timer.timeout.connect(self._do_auto_save)
        self._autosave_timer.start()

    def _flush_pending_edit(self):
        """把防抖中的编辑立刻落盘。

        ★ 切换用例(点击/打开/新建/重命名/粘贴)前必须调用: `_data` 与 `case_path`
          即将换成另一条用例, 300ms 后才触发的自动保存会写到**新路径**上 ——
          刚输入的改动就丢了(反过来还会把新用例覆盖)。这条是 2026-10-19 排查
          粘贴/重命名联动时一起发现的同类问题。
        """
        et = getattr(self, "_edit_timer", None)
        if et is not None and et.isActive():
            et.stop()
            self._refresh_yaml_text()
        t = getattr(self, "_autosave_timer", None)
        if t is not None and t.isActive():
            t.stop()
            self._do_auto_save()

    def _cancel_pending_edit(self):
        """丢弃防抖中的编辑(删除用例/组时用 —— 不能再去写已被删掉的文件)。"""
        for name in ("_edit_timer", "_autosave_timer"):
            t = getattr(self, name, None)
            if t is not None and t.isActive():
                t.stop()

    # `_same_path` / `_group_of` 在 gui/case_files.py 的 CaseFileMixin 里

    def _do_auto_save(self):
        if self.worker or not self.case_path:
            return
        t = getattr(self, "_autosave_timer", None)
        if t is not None and t.isActive():
            t.stop()                    # 立即保存后不要再被防抖定时器重复触发
        if getattr(self, "_edit_timer", None) is not None and self._edit_timer.isActive():
            self._edit_timer.stop()
            self._refresh_yaml_text()   # 写盘前保证 YAML 视图一致
        try:
            prev_order = self._read_case_order(self.case_path)
            with open(self.case_path, "w", encoding="utf-8") as f:
                yaml.safe_dump(self._dump_data(), f, allow_unicode=True, sort_keys=False)
            if prev_order is not None:
                self._write_case_order(self.case_path, prev_order)
            self._dirty = False
            self.status_label.setText(
                f"已自动保存 {os.path.basename(self.case_path)} "
                f"{time.strftime('%H:%M:%S')}")
        except Exception as e:
            self.log_view.appendPlainText(f"[自动保存失败] {e}")

    def on_card_edited(self):
        """卡片编辑 → 防抖刷新 YAML 文本 + 自动保存(勾选连续切换只触发一次,
        避免每次 toggle 都全量重绘导致勾选框闪动)"""
        if getattr(self, "_edit_timer", None) is None:
            self._edit_timer = QTimer(self)
            self._edit_timer.setSingleShot(True)
            self._edit_timer.setInterval(300)
            self._edit_timer.timeout.connect(self._flush_card_edit)
        self._edit_timer.start()

    def _flush_card_edit(self):
        self._refresh_yaml_text()
        self._auto_save()

    # ── 步骤操作 ──
    def add_step(self, key):
        if self.worker:
            return
        step = schema.new_step(key)
        self.steps.append(step)
        self.expanded_key = (len(self.steps) - 1,)
        self.render_cards()
        self._auto_save()
        self._scroll_to_end()

    def _scroll_to_end(self):
        bar = self.cards_scroll.verticalScrollBar()
        QTimer.singleShot(0, lambda: bar.setValue(bar.maximum()))

    def move_step(self, index, delta):
        if self.worker:
            return
        new = index + delta
        if not (0 <= new < len(self.steps)):
            return
        self.steps[index], self.steps[new] = self.steps[new], self.steps[index]
        if self.expanded_key == (index,):
            self.expanded_key = (new,)
        self.render_cards()
        self._auto_save()

    def dup_step(self, index):
        if self.worker:
            return
        self.steps.insert(index + 1, copy.deepcopy(self.steps[index]))
        self.expanded_key = (index + 1,)
        self.render_cards()
        self._auto_save()

    def del_step(self, index):
        if self.worker:
            return
        del self.steps[index]
        if self.expanded_key and self.expanded_key[0] >= len(self.steps):
            self.expanded_key = (len(self.steps) - 1,) if self.steps else None
        self.render_cards()
        self._auto_save()

    # ── then / else 子步骤操作(2026-10-11: then 原来没有子步骤, 只能靠"取反条件+else"绕) ──
    def _sub_list(self, parent_index, branch="else"):
        return self.steps[parent_index].setdefault(branch, [])

    def add_sub(self, parent_index, action_key, branch="else"):
        if self.worker:
            return
        step = schema.new_step(action_key)
        subs = self._sub_list(parent_index, branch)
        subs.append(step)
        self.expanded_key = (parent_index, branch, len(subs) - 1)
        self.render_cards()
        self._auto_save()
        self._scroll_to_end()

    def move_sub(self, parent_index, sub_index, delta, branch="else"):
        if self.worker:
            return
        subs = self.steps[parent_index].get(branch) or []
        new = sub_index + delta
        if not (0 <= new < len(subs)):
            return
        subs[sub_index], subs[new] = subs[new], subs[sub_index]
        if self.expanded_key == (parent_index, branch, sub_index):
            self.expanded_key = (parent_index, branch, new)
        self.render_cards()
        self._auto_save()

    def dup_sub(self, parent_index, sub_index, branch="else"):
        if self.worker:
            return
        subs = self._sub_list(parent_index, branch)
        subs.insert(sub_index + 1, copy.deepcopy(subs[sub_index]))
        self.expanded_key = (parent_index, branch, sub_index + 1)
        self.render_cards()
        self._auto_save()

    def del_sub(self, parent_index, sub_index, branch="else"):
        if self.worker:
            return
        subs = self.steps[parent_index].get(branch) or []
        if 0 <= sub_index < len(subs):
            del subs[sub_index]
        if self.expanded_key and len(self.expanded_key) >= 2 and self.expanded_key[0] == parent_index:
            self.expanded_key = (parent_index,)  # 收回到父卡片
        self.render_cards()
        self._auto_save()

    # ── 数据模型 ──
    def _empty_data(self):
        return {"module": "新用例组", "cases": [{"name": "新用例", "priority": "P1", "steps": []}]}

    @property
    def current_case(self):
        cases = self.data.setdefault("cases", [])
        if not cases:
            cases.append({"name": "新用例", "priority": "P1", "steps": []})
        self.case_idx = min(self.case_idx, len(cases) - 1)
        return cases[self.case_idx]

    @property
    def steps(self):
        return self.current_case.setdefault("steps", [])

    def _load_case_into_ui(self, normalize_name=True):
        # ★ 模板上下文跟随当前用例的 APP 组(点击模板下拉自动列出该组模板)
        if self.case_path:
            from core import vision as _vision
            _vision.set_template_app_group(
                os.path.basename(os.path.dirname(os.path.abspath(self.case_path))))
        # ★ 前置条件也跟随 APP 组(用户要求: 切到某组用例就用那组的前置条件)
        self._refresh_preconditions_for_case()
        c = self.current_case
        # ★ 装填期间必须屏蔽 _sync_header —— 它把控件的**当前值**回写进 self.data,
        #   而此刻控件里还是上一个用例的残留文本。四个控件里 module/用例名/间隔用
        #   setText(不发 editingFinished), 但 priority_combo.setCurrentIndex 在优先级
        #   不同时会**立刻发 currentTextChanged** → _sync_header 读到上一个用例的"间隔"
        #   文本, 把刚加载用例的 wait 覆盖掉。
        #   实测: 用例甲 P1/wait=5 → 切到用例乙 P0/wait=3, 乙的 wait 变成 5, 而且间隔框
        #   随后也显示 5(用户完全看不出异常); 300ms 后 _autosave_timer 直接写进磁盘。
        self._loading = True
        normalized_from = None
        try:
            name = str(c.get("name") or "")
            # ★ 单 case 文件: 文件名就是用例名(用户 2026-10-19 要求双向绑定)。
            #   打开旧文件时若 YAML 名字与文件名不一致, 以**文件名**为准归一。
            #   ★ 归一后**不走自动保存**(safe_dump 会重排整个文件、丢掉注释 ——
            #     2026-11-03 实测冒烟用例的 8 行设计注释被抹掉), 只做**文本级**
            #     的 name 替换(见 _rename_case_name_in_yaml), 其余字节原样。
            if (normalize_name and self.case_path
                    and len(self.data.get("cases") or []) == 1):
                stem = os.path.splitext(os.path.basename(self.case_path))[0]
                if name != stem:
                    normalized_from = name
                    name = stem
                    c["name"] = stem
            self.case_name_edit.setText(name)
            pri = str(c.get("priority") or "P1")
            self.priority_combo.setCurrentIndex(max(0, self.priority_combo.findText(pri)))
            # ★ 显示按人写的样子(用户 2026-10-16): 用例写 `wait: 5.0` 时框里显示 5,
            #   不显示 5.0(见 schema.fmt_num; 只改显示, 存回仍是数字)
            self.case_wait_edit.setText(
                "" if c.get("wait") is None else schema.fmt_num(c["wait"]))
        finally:
            self._loading = False
        if normalized_from is not None:
            try:
                self._rename_case_name_in_yaml(self.case_path, normalized_from,
                                               str(self.current_case.get("name")))
            except OSError as e:
                log.warning(f"[用例名归一] 写回失败(不影响加载): {e}")
        # 这两步原本是 _sync_header 的副作用, 屏蔽之后要显式补上, 否则切用例后
        # YAML 视图不刷新(回归)
        self._refresh_case_item_text()
        self._refresh_yaml_text()

    def _sync_header(self):
        if getattr(self, "_loading", False):
            # 正在把数据装填进控件, 此时控件里还是上一个用例的残留文本 ——
            # 回写会把刚加载的数据覆盖掉(见 _load_case_into_ui 的说明)
            return
        if not self.case_path or not self.data.get("cases"):
            return
        c = self.current_case
        old_name = str(c.get("name") or "")
        old_pri = str(c.get("priority") or "")
        old_wait = c.get("wait")
        new_name = self.case_name_edit.text().strip() or "未命名用例"
        new_pri = self.priority_combo.currentText()
        txt = self.case_wait_edit.text().strip()
        new_wait = int(txt) if txt.isdigit() else None
        self.data["module"] = str(self.data.get("module") or "")
        c["name"] = new_name
        c["priority"] = new_pri
        c["wait"] = new_wait
        # ★ 文件名 ↔ 用例名双向绑定(用户 2026-10-19): 单 case 文件的「用例」框改名
        #   必须同时改文件名; 非法/重名的名字直接拒绝并回退, 不允许两处不一致。
        if new_name != old_name and len(self.data["cases"]) == 1:
            try:
                self._bind_file_name_to_case_name(new_name)
            except (OSError, ValueError) as e:
                QMessageBox.warning(
                    self, "用例名不能作为文件名",
                    f"{e}\n\n文件名与用例名必须一致, 已恢复原名。")
                self.case_name_edit.setText(old_name)
                c["name"] = old_name
                self._refresh_case_item_text()
                self._refresh_yaml_text()
                self._auto_save()
                return
        self._refresh_case_item_text()
        self._refresh_yaml_text()
        # ★ 头字段(用例名/优先级/间隔)原来只改内存和 YAML 预览, 不触发自动保存 ——
        #   用户改完直接切走/关窗就丢了。改名是明确动作, 必须立即落盘; 其它字段走防抖。
        # ★ 没有实际变化时不要写盘: 单击用例行也会走到这里(提交未焦点化的输入),
        #   每次点击都 safe_dump 一遍会白白重排 YAML。
        if new_name != old_name:
            self._do_auto_save()
        elif new_pri != old_pri or new_wait != old_wait:
            self._auto_save()

    # `_validate_case_file_name` / `_bind_file_name_to_case_name` /
    # `_migrate_case_path` 在 gui/case_files.py 的 CaseFileMixin 里

    # ── 多 case 切换器 ──
    def _refresh_case_selector(self):
        cases = self.data.get("cases", [])
        self.case_combo.blockSignals(True)
        self.case_combo.clear()
        for i, c in enumerate(cases):
            self.case_combo.addItem(f"{i + 1}. {c.get('name', '未命名')}")
        self.case_combo.setCurrentIndex(self.case_idx)
        self.case_combo.blockSignals(False)
        self.case_combo.setVisible(len(cases) > 1)

    def _refresh_case_item_text(self):
        if self.case_combo.count() > self.case_idx:
            self.case_combo.blockSignals(True)
            self.case_combo.setItemText(
                self.case_idx, f"{self.case_idx + 1}. {self.current_case.get('name', '未命名')}")
            self.case_combo.blockSignals(False)

    def _on_case_switched(self, index):
        if index < 0 or index == self.case_idx:
            return
        self.case_idx = index
        self.expanded_key = None
        self._load_case_into_ui()
        self.render_cards()

    # ── 执行期间锁定编排区 ──
    def _set_locked(self, locked):
        self._locked = locked
        widgets = [self.new_btn, self.open_btn, self.save_btn, self.add_btn,
                   self.case_name_edit, self.priority_combo,
                   self.case_wait_edit, self.case_combo,
                   self.batt_btn,
                   self.yaml_refresh_btn, self.yaml_apply_btn]
        widgets += self._quick_btns
        for w in widgets:
            w.setEnabled(not locked)
        self.cards_scroll.widget().setEnabled(not locked)  # 卡片区只读(仍可滚动)

    def _find_action(self, step):
        # ★ 用 schema.display_action_key(先问引擎的判据, 再按 schema 兜底): 卡片显示的动作必须
        #   就是会被执行的那个 —— 原来按 dict 键序取, {assert, click} 会显示"断言"却
        #   执行"点击"(2026-10-11 实测)。
        key = schema.display_action_key(step)
        return schema.ACTION_BY_KEY.get(key) if key else None

    # ── 底部标签页 ──
    def _make_bottom(self):
        splitter = QSplitter(Qt.Vertical)
        self.tabs = QTabWidget()

        # 执行结果
        result_split = QSplitter(Qt.Horizontal)
        # ★ 列里要有"用例名(第几次执行)"(用户要求 2026-10-12): 同一个用例重复跑多轮时,
        #   以前结果表里看不出现在/这条属于第几轮。
        self.result_table = QTableWidget(0, 6)
        self.result_table.setHorizontalHeaderLabels(
            ["#", "用例(第几次)", "步骤", "结果", "耗时", "错误信息"])
        # ★ 步骤/错误信息两列拉伸占满;结果列随内容自适应(中文总结行放得下);
        #   此前 Stretch 挂在结果列上,列序调整后步骤/错误信息被挤窄显示不全
        self.result_table.horizontalHeader().setSectionResizeMode(2, QHeaderView.Stretch)
        self.result_table.horizontalHeader().setSectionResizeMode(5, QHeaderView.Stretch)
        self.result_table.horizontalHeader().setSectionResizeMode(3, QHeaderView.ResizeToContents)
        self.result_table.setColumnWidth(0, 40)
        self.result_table.setColumnWidth(1, 150)
        self.result_table.setColumnWidth(4, 64)
        self.result_table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.result_table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        # ★ 步骤/错误信息**自动换行**(用户 2026-10-15: "一行显示不全") —— 长步骤名
        #   与多行错误在列宽内折行, 行高随内容(resizeRowsToContents 在每次填行后调)
        self.result_table.setWordWrap(True)
        self.result_table.verticalHeader().setVisible(False)
        self.result_table.cellDoubleClicked.connect(self.on_result_row)
        self.result_table.itemSelectionChanged.connect(self._on_result_selection)
        result_split.addWidget(self.result_table)
        self.preview = ClickableLabel("单击结果行显示对应截图\n点击图片可放大查看")
        self.preview.setAlignment(Qt.AlignCenter)
        self.preview.setMinimumWidth(240)
        # ★ Ignored:pixmap 不参与 sizeHint —— 否则每次点击行,预览图按上次的
        #   放大尺寸再缩放一轮,splitter 越撑越大(正反馈,用户实测)
        self.preview.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Ignored)
        self.preview.clicked.connect(self._zoom_preview)
        self.preview.setCursor(Qt.PointingHandCursor)
        result_split.addWidget(self.preview)
        result_split.setSizes([620, 300])
        self.tabs.addTab(result_split, "执行结果")

        # YAML 源码
        src = QWidget()
        sv = QVBoxLayout(src)
        self.yaml_edit = QPlainTextEdit()
        sv.addWidget(self.yaml_edit)
        srow = QHBoxLayout()
        for text, fn, attr in [("← 从卡片刷新", self._refresh_yaml_text, "yaml_refresh_btn"),
                               ("应用到卡片 →", self._apply_yaml_text, "yaml_apply_btn")]:
            b = QPushButton(text)
            b.clicked.connect(fn)
            setattr(self, attr, b)
            srow.addWidget(b)
        srow.addStretch()
        sv.addLayout(srow)
        self.tabs.addTab(src, "YAML 源码")

        # 运行日志
        self.log_view = QPlainTextEdit()
        self.log_view.setReadOnly(True)
        # ★ 自动换行: 默认 NoWrap 会把长日志行在右侧截断(用户反馈"显示不完整")
        self.log_view.setLineWrapMode(QPlainTextEdit.WidgetWidth)
        self.log_view.setMaximumBlockCount(5000)   # 限制条数, 防止长时间运行涨爆内存
        self.tabs.addTab(self.log_view, "运行日志")

        # 测试报告(用户 2026-11-04): 列全部报告, 双击打开, 多选删除
        self.report_panel = ReportsPanel(os.path.join(BASE_DIR, "reports"))
        self.tabs.addTab(self.report_panel, "测试报告")
        self.tabs.currentChanged.connect(self._on_bottom_tab_changed)

        splitter.addWidget(self.tabs)
        splitter.setSizes([300])
        return splitter

    def _on_bottom_tab_changed(self, index):
        """切到「测试报告」时刷新列表 —— 跑完一轮回来就能看到新报告。"""
        if self.tabs.widget(index) is getattr(self, "report_panel", None):
            self.report_panel.refresh()

    # ── 文件操作 ──
    def on_new(self):
        """新建用例:弹名称输入框 → 在 Test_cases/ 创建空白用例文件 →
        列表刷新并选中新用例,右侧进入编辑(后续编辑自动保存)"""
        if self.worker:
            return
        groups = sorted(set(self._list_group_dirs()))
        # ★ 默认组 = 当前编辑用例所在的 APP 组(顺着当前 APP 新建);
        #   否则按名称取第一个组 —— 曾因此把新用例默认建进「测试」组(用户实测)
        default_group = None
        if self.case_path:
            g = os.path.basename(os.path.dirname(os.path.abspath(self.case_path)))
            default_group = g if g in groups else None
        if default_group is None:
            default_group = next((g for g in groups
                                  if g == (load_config().get("app") or {}).get("name")), None)
        if default_group is None and groups:
            default_group = groups[0]
        dlg = NewCaseDialog(groups, self, default_group=default_group)
        if dlg.exec() != QDialog.Accepted:
            return
        name, group = dlg.values()
        if not name:
            QMessageBox.warning(self, "新建用例", "用例名称不能为空")
            return
        self.create_case(name, group=group)

    def _unload_case(self, save_pending=True):
        """清空右侧编辑区,恢复未选中状态(收起包含当前用例的组时调用)

        save_pending=False: 删除用例/组时用 —— 文件马上/已经不存在, 不能再写盘。
        """
        if save_pending:
            self._flush_pending_edit()
        else:
            self._cancel_pending_edit()
        self.case_path = None
        self.data = self._empty_data()
        self.case_idx = 0
        self.expanded_key = None
        self.file_label.setText("未选中用例")
        self._load_case_into_ui()
        self.render_cards()
        self._refresh_case_selector()

    def create_case(self, name, group):
        """按名称在组目录 Test_cases/<group>/ 下创建空白用例文件
        (已存在则提示)并加载到编辑区/列表"""
        gdir = os.path.join(CASES_DIR, group)
        os.makedirs(gdir, exist_ok=True)
        path = os.path.join(gdir, f"{name}.yaml")
        if os.path.exists(path):
            QMessageBox.warning(self, "新建用例", f"用例已存在: {group}/{name}.yaml")
            return
        self._flush_pending_edit()      # 切到新用例前先落盘当前编辑
        self.case_path = path
        self.data = self._empty_data()
        self.data["module"] = name
        with open(path, "w", encoding="utf-8") as f:
            yaml.safe_dump(self._dump_data(), f, allow_unicode=True, sort_keys=False)
        self.case_idx = 0
        self.expanded_key = None
        self.file_label.setText(_safe_relpath(path))
        self._load_case_into_ui()
        self.render_cards()
        self._refresh_case_selector()
        self._fill_case_list()      # 新用例出现在列表
        for i in range(self.case_list.count()):
            if self.case_list.item(i).data(Qt.UserRole) == path:
                self.case_list.setCurrentRow(i)   # 选中新用例
                break
        self.status_label.setText(f"已新建用例: {group}/{name}.yaml(编辑自动保存)")
        self.log_view.appendPlainText(f"[新建] {path}")

    def on_open(self):
        if self.worker:
            return
        path, _ = QFileDialog.getOpenFileName(
            self, "打开用例", CASES_DIR, "YAML 用例 (*.yaml *.yml)")
        if not path:
            return
        self._flush_pending_edit()      # 切到新用例前先落盘当前编辑
        try:
            with open(path, encoding="utf-8") as f:
                data = yaml.safe_load(f) or {}
        except Exception as e:
            QMessageBox.critical(self, "打开失败", f"YAML 解析失败:\n{e}")
            return
        if not isinstance(data, dict) or not data.get("cases"):
            QMessageBox.warning(self, "格式不符", "文件需包含 module 与 cases 字段")
            return
        self.case_path = path
        self.data = data
        self.case_idx = 0
        self.expanded_key = None
        self.file_label.setText(_safe_relpath(path))
        self._load_case_into_ui()
        self.render_cards()
        self._refresh_case_selector()
        self._fill_case_list()   # ★ 打开的用例必须在左侧列表可见(Test_cases/ 外的也追加)

    def _dump_data(self):
        return {"module": self.data.get("module", "未命名"),
                "cases": [dict(c, steps=[schema.serialize_step(s) for s in c.get("steps", [])])
                          for c in self.data.get("cases", [])]}

    def on_save(self):
        if self.worker:
            return
        if not self.case_path:
            os.makedirs(CASES_DIR, exist_ok=True)
            path, _ = QFileDialog.getSaveFileName(
                self, "保存用例", os.path.join(CASES_DIR, "新用例.yaml"), "YAML 用例 (*.yaml)")
            if not path:
                return
            self.case_path = path
        self._sync_header()
        # 校验全部用例(多 case 文件逐一检查)
        problems = []
        for ci, case in enumerate(self.data.get("cases", [])):
            label = case.get("name") or f"第{ci + 1}个用例"
            for i, s in enumerate(case.get("steps", [])):
                for err in schema.validate_step(s):
                    problems.append(f"用例[{label}] 步骤{i + 1}: {err}")
        if problems and QMessageBox.question(
                self, "存在参数问题,仍要保存?", "\n".join(problems[:10])) != QMessageBox.Yes:
            return
        # 保存重写整个文件会丢掉顶层 case_order(执行顺序)—— 先记后补
        prev_order = (self._read_case_order(self.case_path)
                      if os.path.isfile(self.case_path) else None)
        with open(self.case_path, "w", encoding="utf-8") as f:
            yaml.safe_dump(self._dump_data(), f, allow_unicode=True, sort_keys=False)
        if prev_order is not None:
            self._write_case_order(self.case_path, prev_order)
        self._fill_case_list()   # 新保存的用例进入列表(勾选/选中状态保留)
        self.file_label.setText(_safe_relpath(self.case_path))
        self.status_label.setText(f"已保存: {os.path.basename(self.case_path)}")
        self.log_view.appendPlainText(f"[保存] {self.case_path}")

    # ── YAML 源码同步 ──
    def _refresh_yaml_text(self):
        if not hasattr(self, "yaml_edit"):
            return
        self.yaml_edit.setPlainText(
            yaml.safe_dump(self._dump_data(), allow_unicode=True, sort_keys=False))

    def _apply_yaml_text(self):
        if self.worker:
            return
        try:
            data = yaml.safe_load(self.yaml_edit.toPlainText()) or {}
            if not isinstance(data, dict):
                raise ValueError("顶层必须是键值结构")
            if not isinstance(data.get("cases"), list) or not data["cases"]:
                raise ValueError("cases 必须是非空列表")
        except Exception as e:
            QMessageBox.critical(self, "解析失败", f"YAML 有误:\n{e}")
            return
        self.data = data
        self.case_idx = 0
        self.expanded_key = None
        self._load_case_into_ui(normalize_name=False)
        self.render_cards()
        # ★ YAML 里显式改了单 case 的用例名 → 文件名跟着改(双向绑定); 非法名回退
        if self.case_path and len(self.data.get("cases") or []) == 1:
            name = str(self.current_case.get("name") or "").strip() or "未命名用例"
            try:
                self._bind_file_name_to_case_name(name)
            except ValueError as e:
                stem = os.path.splitext(os.path.basename(self.case_path))[0]
                self.current_case["name"] = stem
                self._loading = True
                try:
                    self.case_name_edit.setText(stem)
                finally:
                    self._loading = False
                self._refresh_case_item_text()
                self._refresh_yaml_text()
                QMessageBox.warning(
                    self, "用例名不能作为文件名",
                    f"{e}\n\n文件名与用例名必须一致, 已恢复为文件名。")
        self._do_auto_save()
        self._refresh_case_selector()

    # ── 执行 ──
    def _check_battery_device(self):
        """开跑前选择/切换本轮对应的扫地机：参数电量优先，APP 电量兜底。"""
        self._battery_use_param = True
        if not self.batt_enabled:
            return True
        if os.environ.get("AUTOTEST_SKIP_IP_PROMPT") or os.environ.get("PYTEST_CURRENT_TEST"):
            return True
        from gui.robot_connect_dialog import RobotConnectDialog
        dlg = RobotConnectDialog(self.device_page, self)
        if dlg.exec() != QDialog.Accepted:
            return False
        self._battery_use_param = bool(dlg.use_param)
        if self._battery_use_param:
            self._set_status(f"电量监测：使用 {self.device_page.connected_ip} 的参数")
        else:
            self._set_status("电量监测：使用 APP 电量兜底")
        return True

    def on_run(self):
        if self.worker:
            return
        case_files = self._checked_case_paths()
        if not case_files:
            QMessageBox.warning(self, "提示", "请先在左侧勾选要执行的用例")
            return
        if not self._check_battery_device():
            return
        pause_for_test(self); self.on_save()   # 收起 OTA 进度卡片, 本轮测试优先
        device_id = self.device_combo.currentData()
        pre_items = self._selected_preconditions()   # 当前组的前置(兜底用)
        pre_by_group = self._pre_items_by_group(case_files)   # ★ 每个 APP 组各自的前置
        repeat = self.repeat_spin.value()
        self.result_table.setRowCount(0)
        self._running_row = None
        self._sub_rows = {}          # 子步骤行索引(sub_id → 行号), 开跑时清空
        self._set_preview_placeholder("单击结果行显示对应截图\n点击图片可放大查看")

        # ★ Qt 标准所有权(审查 2026-10-12 #23): worker 挂到窗口下 + run() 返回后
        #   deleteLater。这样 on_run_finished 里的 self.worker=None 只是丢一个无害的
        #   Python 包装 —— C++ 对象归窗口所有, 析构永远在 run() 返回之后, "线程还
        #   活着就被析构"的 qFatal 闪退从根上不再可能(退休机制因此整体删除)。
        self.worker = RunWorker(device_id, case_files, pre_items, repeat,
                                parent=self, pre_by_group=pre_by_group,
                                battery_cfg=self._battery_monitor_config(),
                                param_reader=(self.device_page.battery_reader
                                              if getattr(self, "_battery_use_param", True)
                                              else None),
                                snapshot_provider=self.device_page.snapshot_provider,
                                robot_info_reader=self.device_page.robot_info)
        self._save_battery_monitor_settings()   # 记住这次的勾选与参数
        self.worker.finished.connect(self.worker.deleteLater)
        self.worker.step_done.connect(self.on_step_done)
        # ★ 步骤开始就插一行「执行中」, 跑完再就地改成通过/失败(用户要求 2026-10-12)
        self.worker.step_started.connect(self.on_step_started)
        # 注: 不再连接 log_line → 运行日志(执行期间的 core 日志已由全局
        #     handler 转发, 再连一次会每条显示两遍)
        self.worker.status.connect(self.on_worker_status)
        self.worker.finished_run.connect(self.on_run_finished)
        # 状态灯:执行中黄 / 通过绿 / 失败红(画在用例名后面)
        self.worker.case_started.connect(
            lambda fp, name: self.set_case_state(fp, "running"))
        self.worker.case_finished.connect(
            lambda fp, name, ok: self.set_case_state(fp, "passed" if ok else "failed"))
        self.worker.precondition_failed.connect(self.on_precondition_failed)
        # ★ 前置失败弹窗(用户 2026-10-15): 重试/取消 —— 用户在设备上排除故障后选择
        self.worker.precondition_retry.connect(self.on_precondition_retry)
        # ★ 暂停 → 当前步骤行显示「⏸ 暂停中」(用户 2026-10-15)
        self.worker.step_paused.connect(self.on_step_paused)
        # ★ 开始执行即在结果表里留痕(浅蓝开始行)—— 以前第一条步骤完成前
        #   表格一片空白,用户不知道跑没跑起来(用户反馈)
        self._append_result_row(
            "—", "▶ 开始执行",
            f"{len(case_files)} 个用例 × {repeat} 轮 · 设备 {device_id or '未选'}", "#e8f0fe")
        # ★ 点运行的瞬间全部勾选用例灯变黄(含上次跑过的,重新执行先重置)
        self._reset_case_lamps_to_running(case_files)
        self.worker.start()
        self.page_nav.set_running(True)
        self.runningChanged.emit(True)
        self._set_locked(True)  # 执行期间锁定编排区
        self.run_btn.setEnabled(False)
        self.stop_btn.setEnabled(True)
        self.pause_btn.setEnabled(True)
        self.pause_btn.setText("⏸ 暂停")
        self.tabs.setCurrentIndex(0)
        self.log_view.appendPlainText(
            f"[运行] {len(case_files)} 个文件 × {repeat} 轮 设备={device_id}")

    def on_pause(self):
        """暂停/继续切换(用户 2026-10-13): 同一个按钮, 按当前状态翻转。
        暂停语义见 gui.runner_thread.RunWorker.request_pause —— 步骤间挂起,
        超时顺延, 设备保持现状; 挂起中「停止」随时可用。"""
        w = self.worker
        if not w:
            return
        if w._pause_requested:
            w.request_resume()
            self.pause_btn.setText("⏸ 暂停")
        else:
            w.request_pause()
            self.pause_btn.setText("▶ 继续")

    def on_stop(self):
        w = self.worker
        if w:
            # ★ 防误点: 停止前先确认(用户要求 2026-10-12)。与"关窗"那条确认同一套写法,
            #   说明里写清楚会发生什么 —— 停止不是失败, 已跑出的结果都会保留。
            if QMessageBox.question(
                    self, "停止执行",
                    "确定停止本次执行吗?\n\n当前步骤跑完就停下, 已经跑出的结果会保留。",
                    QMessageBox.Yes | QMessageBox.No, QMessageBox.No) != QMessageBox.Yes:
                return
            self._set_status("停止中(当前步骤结束后退出)...", self.status_label)
            try:
                # ★ 用 w 而非 self.worker(审查 2026-10-12): 确认框的模态循环会泵事件,
                #   队列里的 finished_run 可能恰好在框内被分发 → on_run_finished 已把
                #   self.worker 清掉; 对 None 调 request_stop 是 AttributeError。
                w.request_stop()
            except RuntimeError:
                pass            # C++ 对象已删(执行恰已结束): 无需再停

    def on_step_started(self, result):
        """步骤开始 → 先插一行「执行中」, 跑完由 on_step_done 就地改成通过/失败。

        用户要求(2026-10-12): "要把当前执行的步骤也写出来, 执行时显示为执行中, 执行结束
        再显示通过还是失败" —— 以前整步跑完才出现一行, 长步骤(几十秒的断言)期间界面
        像卡住, 不知道在跑什么。
        """
        prev = getattr(self, "_running_row", None)
        same = (prev is not None and prev < self.result_table.rowCount()
                and self.result_table.item(prev, 2) is not None
                and self.result_table.item(prev, 2).text() == result.get("desc", ""))
        if same:
            row = prev                     # ★ 重试: 复用同一行(显示"执行中(第N次)")
        else:
            row = self.result_table.rowCount()
            self.result_table.insertRow(row)
        self._fill_result_row(row, result, running=True)
        self._running_row = row
        self.result_table.resizeRowsToContents()
        self.result_table.scrollToBottom()
        self.tabs.setCurrentIndex(0)

    def on_step_paused(self, paused):
        """暂停/恢复 → 结果表把**当前步骤行**标「⏸ 暂停中」(用户 2026-10-15)。

        · 步骤执行中暂停: 就地改「执行中」那一行(记下原文, 恢复时还原);
        · 步骤**之间**暂停(上一行已完成, 没有"执行中"行): 追加一条中性「已暂停」行,
          恢复时删掉 —— 删行后若下方已有新行(_running_row 指向它), 行号要跟着上移。
        """
        row = getattr(self, "_running_row", None)
        if paused:
            if row is not None and row < self.result_table.rowCount():
                it = self.result_table.item(row, 3)
                if it is not None:
                    self._pause_prev = (row, it.text(),
                                        it.foreground().color().name())
                    it.setText("⏸ 暂停中")
                    it.setForeground(QColor("#64748b"))
                    return
            r = self.result_table.rowCount()
            self.result_table.insertRow(r)
            for col, text in enumerate(("—", "", "（步骤间暂停）", "⏸ 暂停中", "", "")):
                it = QTableWidgetItem(text)
                it.setBackground(QColor("#eef2f7"))
                if col in (0, 3, 4):
                    it.setTextAlignment(Qt.AlignCenter)
                self.result_table.setItem(r, col, it)
            self._running_row = None
            self._pause_row = r
            self.result_table.resizeRowsToContents()
            self.result_table.scrollToBottom()
            return
        # 恢复
        prev = getattr(self, "_pause_prev", None)
        if prev:
            r, text, color = prev
            if r < self.result_table.rowCount():
                it = self.result_table.item(r, 3)
                if it is not None and it.text() == "⏸ 暂停中":
                    it.setText(text)
                    it.setForeground(QColor(color))
            self._pause_prev = None
        r = getattr(self, "_pause_row", None)
        if r is not None:
            self.result_table.removeRow(r)
            self._pause_row = None
            # ★ 删行后下方的行号上移: _running_row 若指向它, 必须跟着减一 ——
            #   否则后续 step_done 会写错行(暂停期间恰好跨到下一步时会踩到)
            if self._running_row is not None and self._running_row > r:
                self._running_row -= 1

    def on_step_done(self, result):
        # ★ if 子步骤(sub=True)一律**追加新行**, 不占用父 if 的"执行中"占位 ——
        #   否则父行会被第一个子步骤顶掉、最后追加到子步骤后面(用户 2026-10-15)
        if result.get("sub"):
            # ★ 按 sub_id 就地更新(用户 2026-10-15): 嵌套 if 这类**容器型子步骤**会先
            #   推一行「执行中」(保证它的子步骤排在它后面), 跑完再推一次 —— 必须原地
            #   改写而不是再插一行。没有 sub_id 的(旧路径)照旧追加。
            sid = result.get("sub_id")
            rows = getattr(self, "_sub_rows", None)
            if rows is None:
                rows = self._sub_rows = {}
            row = rows.get(sid) if sid is not None else None
            if row is None or row >= self.result_table.rowCount():
                row = self.result_table.rowCount()
                self.result_table.insertRow(row)
                if sid is not None:
                    rows[sid] = row
            self._fill_result_row(row, result, running=bool(result.get("running")))
            self.result_table.resizeRowsToContents()
            self.result_table.scrollToBottom()
            return
        row = getattr(self, "_running_row", None)
        if row is None or row >= self.result_table.rowCount():
            row = self.result_table.rowCount()   # 没有对应的"开始"事件(如前置项) → 直接追加
            self.result_table.insertRow(row)
        self._fill_result_row(row, result)       # ★ 有"执行中"行时就地改成 PASS/FAIL
        self._running_row = None
        self.result_table.resizeRowsToContents()
        self.result_table.scrollToBottom()

    def _fill_result_row(self, row, result, running=False):
        """写一行结果(执行中 / PASS / FAIL 共用)"""
        passed = result.get("passed")
        elapsed = result.get("elapsed")
        attempt = result.get("attempt", 1) or 1
        if running:
            state = "执行中" if attempt <= 1 else f"执行中(第{attempt}次)"
            color = QColor("#d97706")            # 执行中: 橙色
        elif result.get("stopped"):
            # ★ 用户停止打断的步骤显示中性「⏹ 已停止」(用户 2026-10-15: 停止不是失败,
            #   红色 FAIL 会让人以为这一步跑砸了)
            state = "⏹ 已停止"
            color = QColor("#64748b")
        elif passed is None:
            # ★ 中性态(用户 2026-10-15): 用户停止时"还没轮到的前置项"没执行过,
            #   显示成 FAIL 会让人以为它们失败了
            state = "⏹ 未执行"
            color = QColor("#64748b")
        else:
            state = "PASS" if passed else "FAIL"
            color = QColor("#16a34a") if passed else QColor("#dc2626")
        values = [str(row + 1), result.get("case", ""), result.get("desc", ""), state,
                  f"{elapsed:.1f}s" if isinstance(elapsed, (int, float)) else "",
                  result.get("error", "")]
        for col, val in enumerate(values):
            item = QTableWidgetItem(val)
            if col == 3:
                item.setForeground(color)
            if col in (3, 4):        # ★ 结果 / 耗时 居中显示(用户要求 2026-10-12)
                item.setTextAlignment(Qt.AlignCenter)
            if col in (2, 5):        # 步骤/错误信息允许自动换行, 长报错也显示全
                item.setTextAlignment(Qt.AlignLeft | Qt.AlignTop | Qt.TextWordWrap)
            item.setData(Qt.UserRole, result.get("screenshot", ""))
            if val:
                item.setToolTip(val)  # 长文本(步骤/错误信息)悬停看全文
            self.result_table.setItem(row, col, item)
        shot = result.get("screenshot", "")
        if shot and os.path.exists(shot):
            self._show_screenshot(shot)

    def _on_result_selection(self):
        """单击/键盘选中结果行 → 预览该步骤截图(无截图显示占位)"""
        row = self.result_table.currentRow()
        if row < 0:
            return
        item = self.result_table.item(row, 0)
        shot = item.data(Qt.UserRole) if item else ""
        if shot and os.path.exists(shot):
            self._show_screenshot(shot)
        else:
            self._set_preview_placeholder("该步骤无截图")

    def on_result_row(self, row, _col):
        shot = self.result_table.item(row, 0).data(Qt.UserRole)
        if shot and os.path.exists(shot):
            self._show_screenshot(shot)
        else:
            self._set_preview_placeholder("该步骤无截图")

    def _set_preview_placeholder(self, text):
        self._preview_path = None
        self.preview.setPixmap(QPixmap())
        self.preview.setText(text)

    def _show_screenshot(self, path):
        self._preview_path = path
        pix = QPixmap(path)
        if not pix.isNull():
            self.preview.setPixmap(
                pix.scaled(self.preview.width(), self.preview.height(),
                           Qt.KeepAspectRatio, Qt.SmoothTransformation))

    def _zoom_preview(self):
        """点击预览图 → 独立窗口放大查看"""
        if self._preview_path and os.path.exists(self._preview_path):
            dlg = ImageViewDialog(self._preview_path, self)
            dlg.exec()

    def on_worker_status(self, message):
        """阶段状态 → 状态栏;用例开始时在执行结果表插分隔行,让用户看到在跑"""
        self.status_label.setText(message)
        if message.startswith("执行用例"):
            # 分隔行文字放「步骤」列(结果列留给 PASS/FAIL 这类判定)
            self._append_result_row("—", "", "▶ " + message, "#f0f4fa")

    def _append_result_row(self, num, result, desc, bg):
        """向执行结果表追加一行彩色标记行(开始行/用例分隔行/总结行)。
        列序与表格一致:#、用例(第几次)、步骤(desc)、结果(result)、耗时、错误信息"""
        row = self.result_table.rowCount()
        self.result_table.insertRow(row)
        for col, text in enumerate((num, "", desc, result, "", "")):
            it = QTableWidgetItem(text)
            f = it.font()
            f.setBold(True)
            it.setFont(f)
            it.setBackground(QColor(bg))
            if col in (0, 3, 4):        # 序号/结果/耗时居中(与数据行对齐)
                it.setTextAlignment(Qt.AlignCenter)
            elif col == 2:              # 总结/异常消息允许换行, 不截断
                it.setTextAlignment(Qt.AlignLeft | Qt.AlignTop | Qt.TextWordWrap)
            self.result_table.setItem(row, col, it)
        self._running_row = None        # 分隔/总结行之后不该再往旧行里写
        self._pause_row = None           # 步骤间暂停时追加的中性行(2026-10-15)
        self._pause_prev = None          # 暂停时被改写的「执行中」行原文, 恢复时还原
        self.result_table.resizeRowsToContents()
        self.result_table.scrollToBottom()
        self.tabs.setCurrentIndex(0)

    def on_run_finished(self, passed, message):
        """执行结束。★ 解锁与 worker 清理必须无条件执行(try/finally)——
        显示逻辑一旦抛异常,界面会永久锁死、所有编辑入口被 worker 守卫拦住
        (用户实测:执行后无法编辑/展开步骤)"""
        try:
            # ★ 手动停止**不是失败**(用户要求 2026-10-12: "同时按你的建议修改手动停止的显示"):
            #   以前停止也走 passed=False 这条路 → 状态栏与总结行都渲染成红色"未通过",
            #   容易让人以为这轮跑砸了。停止是中性结果, 单独给个"⏹ 已停止"(灰蓝底)。
            #   ★ 精确匹配而不是子串(审查 2026-10-12): 前置等待的失败消息里带着用户文案
            #     (如「设备已停止充电」), 子串命中会把真失败渲染成中性"已停止"
            stopped = message == "已手动停止"
            if stopped:
                self.status_label.setText("⏹ " + message)
                self._append_result_row("—", "⏹ 已停止", message, "#eef2f7")
            else:
                self.status_label.setText(("✔ " if passed else "✘ ") + message)
                # ★ 最终结果写入执行结果表格(总结行,绿/红底粗体)——
                #   只显示在右上角状态栏太不明显(用户反馈)
                self._append_result_row(
                    "—", "✔ 全部通过" if passed else "✘ 未通过", message,
                    "#e6f7e9" if passed else "#fdeaea")
            self.log_view.appendPlainText(f"[结束] {message}")
        except Exception as e:
            self.log_view.appendPlainText(f"[内部] 结束处理异常: {e}")
        finally:
            self.run_btn.setEnabled(True)
            self.stop_btn.setEnabled(False)
            self.pause_btn.setEnabled(False)
            self.pause_btn.setText("⏸ 暂停")
            self._set_locked(False)
            self.page_nav.set_running(False)
            self.runningChanged.emit(False)
            # ★ 跑完刷新报告列表(用户 2026-11-04): 切到「测试报告」就能看到这一轮
            try:
                self.report_panel.refresh()
            except Exception:
                pass
            # ★ parent 所有权下(见 on_run)这里丢的只是 Python 包装, 线程还活着也安全;
            #   C++ 对象由 finished→deleteLater 在 run() 返回后销毁
            self.worker = None

    def closeEvent(self, event):
        # ★ 留痕: 日志里出现这行 = **用户正常关窗**(不是崩溃/被杀)。下次排查"闪退"时,
        #   没有这行又有其它退出迹象, 就说明进程是被硬结束的(见 core/crashlog.py)。
        self._closing = True; self._first_check_timer.stop()
        log.info("[退出] 收到关窗请求")
        # 释放按机器人 IP 的连接锁(多开时另一实例才能连这台设备)
        try:
            from gui.device_lock import release_all
            release_all()
        except Exception:
            pass
        # ★ 防抖中的编辑必须先落盘: 用户改完名字/步骤立刻关窗, 不能丢
        self._flush_pending_edit()
        save_geometry(self)               # 下次打开沿用这次的大小/位置(用户要求)
        self._save_expanded_groups()      # 关窗前记住组展开状态(下次打开还原)
        # ★ 先问"正在执行"再停页/清理: 用户点"否"时不能把页面停掉(原顺序反了)。
        #   同意后先藏窗口再做重清理 —— 关窗要同步等 SSH/后台线程收尾, 这段时间事件
        #   循环不转, 可见窗口会被 Windows 标成"无响应"(用户 2026-12-10 实测 2.0.58)。
        if self.worker:
            if QMessageBox.question(self, "正在执行",
                                    "用例正在执行,停止并退出?") != QMessageBox.Yes:
                self._closing = False
                event.ignore()
                return
            hide_for_close(self)
            try:
                from gui.qthread_safe import stop_worker_for_close
                # 3 秒收尾不成就脱管: 执行线程可能卡在 adb/截图/网络
                stop_worker_for_close(self.worker)
            except RuntimeError:
                pass                       # 包装可能已被 GC(执行刚结束): 无需再停
        else:
            hide_for_close(self)
        self._cleanup_update_backups()    # 正常关窗 = 本次更新确实可用, 可以扔掉旧版本
        try:
            self.real_fault_page.shutdown()   # 正在模拟真实故障: 停止并恢复
        except Exception:
            pass
        self.device_page.shutdown()
        for page in (getattr(self, "recharge_page", None),
                     getattr(self, "reloc_page", None),
                     getattr(self, "endurance_page", None),
                     getattr(self, "loop_page", None),
                     getattr(self, "ai_page", None)):
            if page is not None and hasattr(page, "shutdown"):
                try:
                    page.shutdown()
                except Exception:
                    pass
        self._detach_log_handler()         # 关窗后不再往界面发日志(防闪退)
        event.accept()

# ── 从拆分出去的模块 re-export(结构整理 2026-10-15) ──
# 这些类/常量原先就在本模块, 现在按职责搬到了 gui/style|widgets|dialogs|step_card|threads。
# 这里显式 re-export, 好让界面/测试/工具里的 `main_window.X` 用法保持不变。
from gui.style import (
    CASE_STATE_COLORS, CASE_STATE_ROLE, _LAMP_SIZE, _ARROW_W, _FIELD_LABEL_W,
    _CHECK_MIN_H, make_lamp_pixmap, _LAMP_PIX, lamp_pixmap, lamp_icon,
    CASE_CHIP_W, case_row_icon, state_dot_icon, _STATE_DOT,
    _safe_relpath, CATEGORY_COLORS, QUICK_ACTIONS, STYLESHEET, _ASSETS,
)
from gui.widgets import (
    ClickableLabel, ClickableFrame, FlowLayout, make_action_menu, NoWheelComboBox, WrappedCombo, WrappedLineEdit,
    _HistComboDelegate, _FitCombo, _FitListView, _HistCombo, CaseListWidget,
    CaseItemDelegate, mouse_xy, StaticCheckBox, CompactSpin, build_hint_row,
    make_hint_label, EnableButton, apply_case_icon, hide_for_close,
    RobotIpCombo, _LogHintLabel)
from gui.dialogs import (
    ImageViewDialog, StatusWordsDialog, PreconditionEditDialog,
    PreconditionsDialog, NewCaseDialog, TemplateCropDialog, _CropView, _to_qimage,
    validate_template, BatteryMonitorDialog, CaseOrderDialog,
    apply_update_and_restart, prompt_ready_update, prompt_update,
    prompt_local_update, _start_local_update,
    dismissed_update_version, remember_update_dismissed,
    dismissed_local_package_version, remember_local_package_dismissed, _update_settings,
)
from gui.step_card import (
    _make_field_widget, _int_of, _float_of, _int4_of, StepCard, _StepsHost,
    _StepsEditor,
)
from gui.threads import (
    DeviceScanThread, UpdateCheckThread, UpdateDownloadThread,
    run_in_background, CallThread,
)

# ★ 上面这批**转出去**的名字要"被用一次": pyflakes 只看"导入了却没用", 不认 noqa
#   (2026-10-16 之前 CI 的静态检查一直被这一块绊红)。列进 `__all__` 是 Python 里
#   表达"这些是本模块对外提供的名字"的标准写法 —— 本模块本来就是**转发层**:
#   MainWindow 定义在这里, 其余按职责住在 gui/style|widgets|dialogs|step_card|threads。
__all__ = [
    "ImageViewDialog", "StatusWordsDialog", "PreconditionEditDialog",
    "PreconditionsDialog", "NewCaseDialog", "TemplateCropDialog", "_CropView",
    "_to_qimage", "validate_template", "BatteryMonitorDialog",
    "CaseOrderDialog",
    "apply_update_and_restart", "prompt_ready_update", "prompt_update",
    "prompt_local_update", "_start_local_update",
    "dismissed_update_version", "remember_update_dismissed",
    "dismissed_local_package_version", "remember_local_package_dismissed",
    "_update_settings",
    "CASE_STATE_COLORS", "CASE_STATE_ROLE", "_LAMP_SIZE", "_ARROW_W",
    "_FIELD_LABEL_W", "_CHECK_MIN_H", "make_lamp_pixmap", "_LAMP_PIX",
    "lamp_pixmap", "lamp_icon", "_safe_relpath", "CATEGORY_COLORS",
    "QUICK_ACTIONS", "STYLESHEET", "_ASSETS", "CASE_CHIP_W",
    "case_row_icon", "state_dot_icon", "_STATE_DOT", "EnableButton", "apply_case_icon",
    "ClickableLabel", "ClickableFrame", "FlowLayout", "make_action_menu", "WrappedCombo", "WrappedLineEdit",
    "_HistComboDelegate", "_FitCombo", "_FitListView",
    "_HistCombo", "CaseListWidget", "CaseItemDelegate", "mouse_xy",
    "_make_field_widget", "_int_of", "_float_of", "_int4_of", "StepCard",
    "_StepsHost", "_StepsEditor", "StaticCheckBox", "CompactSpin",
    "DeviceScanThread", "UpdateCheckThread", "UpdateDownloadThread",
    "ReportsPanel", "build_hint_row", "make_hint_label", "run_in_background",
    "hide_for_close", "CallThread", "RobotIpCombo", "_LogHintLabel",
]
