# -*- coding: utf-8 -*-
# 由 gui/main_window.py 拆分而来(结构整理 2026-10-15):
# 各类对话框: 图片查看、故障检测词、前置项编辑/管理、新建用例。
# ★ 拆分只为可读性 —— 这批类原先就在同一个模块里, 行为未改动。

# 只导入本模块用到的名字(结构整理 2026-10-15)
import os

import numpy as np
from PySide6.QtCore import QEvent, Qt, QTimer
from PySide6.QtGui import QAction, QPixmap
from PySide6.QtWidgets import (QAbstractItemView, QApplication, QComboBox,
                                QDialog, QFormLayout, QHBoxLayout, QHeaderView,
                                QLabel, QLineEdit, QListWidget,
                                QListWidgetItem, QMenu, QPlainTextEdit,
                                QPushButton, QScrollArea, QSizePolicy,
                                QSpinBox, QTableWidget, QVBoxLayout, QWidget)
from gui.card_messagebox import QMessageBox
from core import vision
from core.logger import get_logger
from gui.step_card import _StepsEditor
from gui.style import STYLESHEET
from gui.widgets import (_FitCombo, mouse_xy, CompactSpin, EnableButton,
                         StaticCheckBox, NoWheelComboBox)
from gui.card_dialog import make_card_dialog

log = get_logger()


class ImageViewDialog(QDialog):
    """截图独立查看窗口: 按钮/滚轮缩放,滚动条平移"""

    def __init__(self, path, parent=None):
        super().__init__(parent)
        self.setWindowTitle(f"截图查看 - {os.path.basename(path)}")
        self.resize(880, 660)
        self._pix = QPixmap(path)
        self._zoom = None  # None = 适应窗口
        self.image_label = QLabel(alignment=Qt.AlignCenter)
        self.image_label.setStyleSheet("background:#222;")
        self._scroll = QScrollArea()
        self._scroll.setWidget(self.image_label)
        self._scroll.setWidgetResizable(False)

        bar = QHBoxLayout()
        for text, fn in [("缩小", self._zoom_out), ("放大", self._zoom_in),
                         ("适应窗口", self._fit), ("1:1", self._orig)]:
            b = QPushButton(text)
            b.clicked.connect(fn)
            bar.addWidget(b)
        tip = QLabel("滚轮缩放 · 拖动滚动条平移")
        tip.setStyleSheet("color:#94a3b8;")
        bar.addWidget(tip)
        bar.addStretch()

        root = QVBoxLayout(self)
        root.setContentsMargins(8, 8, 8, 8)
        root.addLayout(bar)
        root.addWidget(self._scroll)
        self._fit()
        # ★ 滚轮独占给缩放(在 viewport 层拦截):否则滚轮先滚滚动条,
        #   滚到头才透传给对话框缩放 —— 滚动+缩放同时发生(用户实测)
        self._scroll.viewport().installEventFilter(self)
        self._drag_last = None       # 鼠标拖拽平移的上一位置
        self._scroll.viewport().setCursor(Qt.OpenHandCursor)
        # 截图查看没有取消/关闭按钮, 保留卡片右上角 X
        make_card_dialog(self)   # 无外框卡片风格

    def showEvent(self, event):
        super().showEvent(event)
        # __init__ 里 _fit 时视口尚未布局(尺寸不对),真正显示后重算一次
        self._apply()

    def eventFilter(self, obj, event):
        # ★ 用 getattr: 对话框被回收时 Qt 还会给 viewport 发 Destroy 事件,
        #   此时 Python 侧属性可能已被清掉 —— 原来直接 self._scroll 会抛
        #   AttributeError, 从 eventFilter 冒出去会打断调用方(用户 2026-12-11)
        scroll = getattr(self, "_scroll", None)
        if scroll is not None and obj is scroll.viewport():
            t = event.type()
            if t == QEvent.Wheel:
                delta = event.angleDelta().y()
                if delta > 0:
                    self._zoom_in()
                elif delta < 0:
                    self._zoom_out()
                return True        # 吃掉滚轮:滚动条不再响应
            if t == QEvent.MouseButtonPress and event.button() == Qt.LeftButton:
                self._drag_last = mouse_xy(event)     # Qt6 写法, 见 gui.widgets.mouse_xy
                scroll.viewport().setCursor(Qt.ClosedHandCursor)
                return True
            if t == QEvent.MouseMove and self._drag_last is not None:
                d = mouse_xy(event) - self._drag_last
                self._drag_last = mouse_xy(event)
                # 拖拽平移:内容跟随鼠标(滚动条反向滚动)
                scroll.horizontalScrollBar().setValue(
                    scroll.horizontalScrollBar().value() - d.x())
                scroll.verticalScrollBar().setValue(
                    scroll.verticalScrollBar().value() - d.y())
                return True
            if t == QEvent.MouseButtonRelease and event.button() == Qt.LeftButton:
                self._drag_last = None
                scroll.viewport().setCursor(Qt.OpenHandCursor)
                return True
        return super().eventFilter(obj, event)

    def _apply(self):
        if self._pix.isNull():
            return
        pm = self._pix
        if self._zoom is None:  # 适应窗口
            scaled = pm.scaled(self._scroll.viewport().size(),
                               Qt.KeepAspectRatio, Qt.SmoothTransformation)
            # 记录 fit 缩放比(缩小的下限 = 默认大小)
            if not pm.isNull() and pm.width() > 0:
                self._fit_scale = scaled.width() / pm.width()
        else:
            scaled = pm.scaled(max(1, int(pm.width() * self._zoom)),
                               max(1, int(pm.height() * self._zoom)),
                               Qt.KeepAspectRatio, Qt.SmoothTransformation)
        self.image_label.setPixmap(scaled)
        # ★ 图比视口小时把 label 撑到视口大小(配合 AlignCenter 居中显示);
        #   否则 QScrollArea 把 widget 放左上角,小图不居中。
        #   ⚠ 用 resize 不用 adjustSize —— adjustSize 会无视 minimumSize 缩回去
        vp = self._scroll.viewport().size()
        self.image_label.setMinimumSize(max(scaled.width(), vp.width()),
                                        max(scaled.height(), vp.height()))
        self.image_label.resize(max(scaled.width(), vp.width()),
                                max(scaled.height(), vp.height()))

    def _set_zoom(self, z):
        # ★ 缩小不能低于「适应窗口」的默认大小(用户要求);fit_scale 在
        #   _apply 的 fit 分支里记录(相对原图的缩放比)
        z = max(getattr(self, "_fit_scale", 0.1), min(8.0, z))
        self._zoom = z
        self._apply()

    def _zoom_in(self):
        self._set_zoom((self._zoom or getattr(self, "_fit_scale", 1.0)) * 1.25)

    def _zoom_out(self):
        if self._zoom is None:
            return        # 已是适应窗口(默认大小),不能再小 —— 此前把 None
                          # 当 1.0 算出更小 zoom,fit 显示反而被"放大"(bug)
        nxt = self._zoom / 1.25
        if nxt <= getattr(self, "_fit_scale", 0.1):
            self._fit()   # 缩到底 = 回到适应窗口
        else:
            self._set_zoom(nxt)

    def _fit(self):
        self._zoom = None
        self._apply()

    def _orig(self):
        self._set_zoom(1.0)


class StatusWordsDialog(QDialog):
    """故障词/空闲词配置弹窗(用户 2026-10-13)。

    两个文本框, 词以逗号/顿号/分号/换行/空格分隔(与 core.session._split_texts 兼容)。
    保存路径: 主 config.yaml 的 runner.fault_texts / runner.idle_texts —— 在线编辑
    场景下用户期望改完即时生效, 不重启。ActionRunner 启动时会从 config 读一次, 这里
    保存后立即调 core.session.set_status_words 同步到全局, 当轮如果再触发哨兵
    立即用新词表。
    误触防护(2026-10-13): 两个数字框配连续命中次数 —— 1=瞬时即触发(开发用),
    3=默认(过瞬态 toast), 上限 10。改完同样即时生效。
    """

    def __init__(self, fault_texts, idle_texts,
                 fault_streak=3, idle_streak=3, parent=None):
        super().__init__(parent)
        self.setWindowTitle("故障与空闲词配置")
        lay = QVBoxLayout(self)
        hint = QLabel(
            "文本等待与断言的轮询里, 页面出现以下词时的处理方式:\n"
            "· 故障词: 立即报错, 报错与日志带**整段原文**(如「滚刷被困, 请清理」)\n"
            "· 空闲词: 立即判不成立, 不再傻等满超时\n"
            "多个词用逗号/顿号/分号/换行/空格分隔。\n"
            "★ 误触防护(2026-10-13): 连续命中**下方的次数**才触发 —— 半秒就消失的\n"
            "  toast / 状态栏瞬闪的「等待」字样不会再误判。1=瞬时即触发(开发用)。\n"
            "修改即时生效, 不重启。")
        hint.setStyleSheet("color:#475569;")
        hint.setWordWrap(True)
        lay.addWidget(hint)

        lay.addWidget(QLabel("故障词(命中 → 立即报错):"))
        self.fault_edit = QPlainTextEdit(self)
        self.fault_edit.setPlainText(fault_texts or "")
        self.fault_edit.setPlaceholderText("故障,错误,卡住,被困,问题,检查,失败,异常")
        self.fault_edit.setFixedHeight(70)
        lay.addWidget(self.fault_edit)

        # ★ 连续命中次数(误触防护, 2026-10-13 用户加): 两个 QSpinBox 与词表一同保存
        row = QHBoxLayout()
        row.addWidget(QLabel("故障词连续次数:"))
        self.fault_streak = QSpinBox()
        self.fault_streak.setRange(1, 10)
        self.fault_streak.setValue(int(fault_streak))
        self.fault_streak.setToolTip("必须连续命中多少轮才触发 —— 防止瞬态 toast 误判")
        row.addWidget(self.fault_streak)
        row.addSpacing(20)
        row.addWidget(QLabel("空闲词连续次数:"))
        self.idle_streak = QSpinBox()
        self.idle_streak.setRange(1, 10)
        self.idle_streak.setValue(int(idle_streak))
        self.idle_streak.setToolTip("必须连续命中多少轮才触发")
        row.addWidget(self.idle_streak)
        row.addStretch()
        lay.addLayout(row)

        lay.addWidget(QLabel("空闲词(命中 → 立即判不成立):"))
        self.idle_edit = QPlainTextEdit(self)
        self.idle_edit.setPlainText(idle_texts or "")
        self.idle_edit.setPlaceholderText("待机,空闲,等待")
        self.idle_edit.setFixedHeight(50)
        lay.addWidget(self.idle_edit)

        btns = QHBoxLayout()
        btns.addStretch()
        defaults = QPushButton("恢复默认")
        defaults.clicked.connect(self._restore_defaults)
        btns.addWidget(defaults)
        cancel = QPushButton("取消")
        cancel.clicked.connect(self.reject)
        btns.addWidget(cancel)
        ok = QPushButton("保存")
        ok.setObjectName("statusWordsSaveBtn")
        ok.setDefault(True)
        ok.clicked.connect(self._save)
        btns.addWidget(ok)
        lay.addLayout(btns)
        make_card_dialog(self, close=False)   # 无外框卡片风格

    def _restore_defaults(self):
        from core.session import (DEFAULT_FAULT_WORDS, DEFAULT_IDLE_WORDS,
                                 DEFAULT_FAULT_STREAK, DEFAULT_IDLE_STREAK)
        self.fault_edit.setPlainText(",".join(DEFAULT_FAULT_WORDS))
        self.idle_edit.setPlainText(",".join(DEFAULT_IDLE_WORDS))
        self.fault_streak.setValue(DEFAULT_FAULT_STREAK)
        self.idle_streak.setValue(DEFAULT_IDLE_STREAK)

    def _save(self):
        from core import driver
        fault = self.fault_edit.toPlainText().strip()
        idle = self.idle_edit.toPlainText().strip()
        fault_n = int(self.fault_streak.value())
        idle_n = int(self.idle_streak.value())
        # ★ 写盘 + 同步到内存(2026-10-13): 缺一不可 —— 写盘是永久化, 同步
        #   是让当轮后续步骤立即用上新词表(否则要等下一个 ActionRunner 启动)
        try:
            driver.update_config({"runner.fault_texts": fault,
                                  "runner.idle_texts": idle,
                                  "runner.fault_streak": fault_n,
                                  "runner.idle_streak": idle_n})
        except Exception as e:
            QMessageBox.warning(self, "保存失败", f"写配置失败: {e}")
            return
        try:
            from core import session
            session.set_status_words(fault, idle,
                                     fault_streak=fault_n, idle_streak=idle_n)
        except Exception:
            pass
        self.fault_texts, self.idle_texts = fault, idle
        self.fault_streak_value, self.idle_streak_value = fault_n, idle_n
        self.accept()


class PreconditionEditDialog(QDialog):
    """新增/编辑单个前置条件: 选类型 + 填参数(按类型动态生成表单)"""

    def __init__(self, item=None, parent=None, app_group=""):
        super().__init__(parent)
        from core.session import PRECONDITION_COMMON_PARAMS, PRECONDITION_TYPES
        self._types = PRECONDITION_TYPES
        self._common = PRECONDITION_COMMON_PARAMS
        self._app_group = app_group
        self._item = dict(item) if item else None
        self.setWindowTitle("编辑前置条件" if item else "添加前置条件")
        self.setStyleSheet(STYLESHEET)
        v = QVBoxLayout(self)

        # 标签高度固定: 否则对话框拉高时 QVBoxLayout 会把多余空间分给 QLabel,
        # 「类型」两字悬在一大片空白中间(用户 2026-12-11 反馈布局不美观)
        type_label = QLabel("类型")
        type_label.setSizePolicy(QSizePolicy.Preferred, QSizePolicy.Fixed)
        v.addWidget(type_label)
        self.type_combo = NoWheelComboBox()
        for t, spec in self._types.items():
            self.type_combo.addItem(spec["label"], t)
        v.addWidget(self.type_combo)

        self.form_host = QWidget()
        self.form = QFormLayout(self.form_host)
        # ★ 字段列要能拉伸: 否则步骤编辑区被标签列挤窄, 卡片比对话框还宽
        self.form.setFieldGrowthPolicy(QFormLayout.AllNonFixedFieldsGrow)
        self.form.setRowWrapPolicy(QFormLayout.DontWrapRows)
        v.addWidget(self.form_host)
        self._edits = {}
        v.addStretch(1)      # 非「自定义步骤」时: 多余高度留到底部按钮上方

        btns = QHBoxLayout()
        cancel = QPushButton("取消")
        ok = QPushButton("确定")
        ok.setObjectName("runBtn")
        for b in (cancel, ok):        # 同上: 防回车/焦点变化误关窗
            b.setAutoDefault(False)
            b.setDefault(False)
        cancel.clicked.connect(self.reject)
        ok.clicked.connect(self.accept)
        btns.addStretch(1)
        btns.addWidget(cancel)
        btns.addWidget(ok)
        v.addLayout(btns)

        if item:
            k = self.type_combo.findData(item.get("type"))
            if k >= 0:
                self.type_combo.setCurrentIndex(k)
            self.type_combo.setEnabled(False)
        else:
            # 新增: 默认「自定义(检测文本→执行操作)」—— 最常用(用户要求填名称+操作)
            k = self.type_combo.findData("text_check")
            if k >= 0:
                self.type_combo.setCurrentIndex(k)
        self.type_combo.currentIndexChanged.connect(self._build_form)
        self._build_form()
        make_card_dialog(self, close=False)   # 无外框卡片风格

    def done(self, result):
        # ★ 关闭方式留痕(同 PreconditionsDialog.done): 追"编辑窗自己关闭"的来源
        get_logger().info(f"[前置条件编辑] 关闭(result={result})")
        super().done(result)

    def _fit_dialog_size(self):
        """按内容调整对话框大小: 步骤编辑可以大一点, 但不能大得吓人.

        ★ 用户 2026-12-11: 切到「自定义步骤」窗口突然变得很大。原来固定
          760x660, 现在收成 680x560, 并按当前屏幕可用区域收口 + 居中,
          避免在小屏/远程桌面上撑出屏幕。
        """
        big = self.type_combo.currentData() == "steps"
        scr = self.screen() or QApplication.primaryScreen()
        avail = scr.availableGeometry() if scr is not None else None
        w, h = (680, 560) if big else (520, 420)
        if avail is not None:
            w = min(w, max(320, avail.width() - 80))
            h = min(h, max(280, avail.height() - 80))
        self.resize(w, h)
        if avail is not None:
            geo = self.frameGeometry()
            geo.moveCenter(avail.center())
            self.move(geo.topLeft())

    def accept(self):
        """校验后关闭: 名称必填 / 步骤 YAML 必须能解析"""
        try:
            v = self.values()
        except ValueError as e:
            QMessageBox.warning(self, "格式错误", str(e))
            return
        if v.get("type") == "text_check":
            if not v.get("name"):
                QMessageBox.warning(self, "提示", "请填写前置条件名称")
                return
            if not v.get("wait_text") and not v.get("absent_text"):
                QMessageBox.warning(self, "提示",
                                    "请至少填写一项操作内容(等待文本出现/消失)")
                return
        super().accept()

    def _build_form(self):
        while self.form.count():
            it = self.form.takeAt(0)
            w = it.widget()
            if w:
                w.deleteLater()
        spec = self._types.get(self.type_combo.currentData()) or {}
        self._edits = {}
        # ★ 通用参数(执行间隔 / 失败不阻断)跟在类型参数后面 —— 每一项都有
        #   (用户 2026-10-16: 前置检测的执行间隔默认 5s; 失败要能选"不阻断")
        for prm in list(spec.get("params", [])) + list(self._common):
            cur = (self._item or {}).get(prm["key"], None)
            if cur is None:
                # ★ 没配过 → 用**类型默认**(如 enter_device/map_load 的 soft_default=True),
                #   否则一编辑保存就把"确认不了也继续"的老行为改成"卡住等人"了
                cur = spec.get(f"{prm['key']}_default", prm.get("default"))
            if prm["type"] == "bool":
                # ★ 不带文字: 行标签已由 QFormLayout 的 addRow 给出 ——
                #   勾选框再带一遍文字会重复显示两遍(UI 自查 2026-11-03)
                e = StaticCheckBox()               # 自绘: 不闪(见 widgets 类注释)
                e.setChecked(bool(cur))
                if prm.get("hint"):
                    e.setToolTip(prm.get("hint") or prm["label"])
                self.form.addRow(prm["label"], e)
                self._edits[prm["key"]] = (e, prm)
                continue
            if prm["type"] == "text_area":
                # ★ 卡片式步骤编辑(与用例编辑区同一套组件: 动作菜单/卡片/
                #   参数表单/else 子步骤), 不再是 YAML 文本框(用户要求)
                steps = (self._item or {}).get("steps") or []
                e = _StepsEditor(steps, app_group=self._app_group)
                e.setMinimumHeight(260)
                # 步骤编辑区吃掉多余高度: 否则内容全挤在上面, 底部按钮离得很远
                e.setSizePolicy(QSizePolicy.Preferred, QSizePolicy.Expanding)
                self.form.addRow(prm["label"], e)
                self._edits[prm["key"]] = (e, prm)
                continue
            e = QLineEdit()
            e.setText("" if cur is None else str(cur))
            if prm.get("hint"):
                e.setPlaceholderText(prm["hint"])
            self.form.addRow(prm["label"], e)
            self._edits[prm["key"]] = (e, prm)
        self._sync_root_stretch()
        self._fit_dialog_size()      # 步骤编辑需要更大的编辑区(卡片不被压)

    def _sync_root_stretch(self):
        """「自定义步骤」时让表单区吃掉多余高度, 其余类型保持顶部对齐.

        否则步骤编辑区只占最小高度, 多出来的空间全堆在底部按钮上方,
        按钮离内容很远(用户 2026-12-11)。
        ★ 不能缓存构造时的根布局: make_card_dialog 会把控件搬进卡片内的新
          布局, 旧布局引用就失效了 —— 每次现取 form_host 所在的布局。
        """
        lay = self.form_host.parentWidget().layout()
        if lay is None:
            return
        i = lay.indexOf(self.form_host)
        if i < 0:
            return
        big = self.type_combo.currentData() == "steps"
        lay.setStretch(i, 1 if big else 0)
        if i + 1 < lay.count():
            lay.setStretch(i + 1, 0 if big else 1)

    def values(self):
        t = self.type_combo.currentData()
        item = {"type": t, "enabled": True}
        if self._item:
            item["enabled"] = bool(self._item.get("enabled", True))
        for k, (e, prm) in self._edits.items():
            if prm["type"] == "text_area":
                parsed = e.steps() if hasattr(e, "steps") else []
                if parsed:
                    item["steps"] = [dict(x) for x in parsed]
                continue
            if prm["type"] == "bool":
                item[k] = bool(e.isChecked())
                continue
            txt = e.text().strip()
            if prm["type"] == "int":
                try:
                    item[k] = int(txt) if txt else prm.get("default", 0)
                except ValueError:
                    item[k] = prm.get("default", 0)
            elif txt:
                item[k] = txt
        return item


class PreconditionsDialog(QDialog):
    """前置条件设置: 勾选启用 / 编辑 / 删除 / 新增(用户要求可编辑可新增)"""

    def __init__(self, items, parent=None, app_group=""):
        super().__init__(parent)
        from core.session import item_label
        self._app_group = app_group
        self.setWindowTitle("前置条件设置")
        self.resize(560, 380)
        # ★ 对话框不会自动继承主窗口样式表 → 字体/字号不一致, 勾选框发虚
        self.setStyleSheet(STYLESHEET)
        self._label = item_label
        self.items = [dict(x) for x in items]
        v = QVBoxLayout(self)
        # ★ 说明里点出两条**默认行为**(用户 2026-10-16): 每条前置之间默认等 5s;
        #   哪条没通过就停下弹窗等处理(后面那条不再跑), 想放行就勾「失败不阻断」。
        self._hint_label = QLabel(
            "按顺序依次执行(用 ↑↓ 调整顺序); 取消勾选则不执行; 参数用「编辑」调整\n"
            "每条之间默认间隔 5s; 未通过的项会暂停并弹窗(勾「失败不阻断」可继续后面几项)")
        v.addWidget(self._hint_label)
        self.table = QTableWidget(0, 4)
        self.table.setHorizontalHeaderLabels(["启用 / 前置条件", "顺序", "编辑", "删除"])
        self.table.horizontalHeader().setSectionResizeMode(0, QHeaderView.Stretch)
        self.table.setColumnWidth(1, 64)
        self.table.setColumnWidth(2, 60)
        self.table.setColumnWidth(3, 60)
        self.table.verticalHeader().setVisible(False)
        # ★ 禁止选中: 点表格空白/行会高亮成蓝框(用户实测), 这里只用行内控件交互
        self.table.setSelectionMode(QAbstractItemView.NoSelection)
        self.table.setFocusPolicy(Qt.NoFocus)
        self.table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.table.itemChanged.connect(self._on_item_changed)
        self.table.verticalHeader().setDefaultSectionSize(30)   # 与控件高度匹配
        v.addWidget(self.table)

        row = QHBoxLayout()
        add_btn = QPushButton("＋ 添加前置条件")
        add_btn.setObjectName("chipBtn")
        add_btn.setMenu(self._make_add_menu(add_btn))
        row.addWidget(add_btn)
        row.addStretch(1)
        cancel = QPushButton("取消")
        ok = QPushButton("确定")
        ok.setObjectName("runBtn")
        # ★ 关掉 autoDefault: 否则对话框里任何回车/焦点变化都会触发确定或取消,
        #   表现为"点了某项窗口就关了"(用户实测)
        for b in (cancel, ok):
            b.setAutoDefault(False)
            b.setDefault(False)
        cancel.clicked.connect(self.reject)
        ok.clicked.connect(self.accept)
        row.addWidget(cancel)
        row.addWidget(ok)
        v.addLayout(row)
        self._render()
        make_card_dialog(self, close=False)   # 无外框卡片风格

    def done(self, result):
        # ★ 关闭方式留痕(用户 2026-11-03 反馈"取消勾选一项界面自动关闭"):
        #   离屏复现不了真机现象, 先把每次关闭的 result 记进运行日志 ——
        #   1=确定 0=取消; 若出现"没点按钮却关闭", 日志就能定位到关闭来源。
        get_logger().info(f"[前置条件设置] 关闭(result={result})")
        super().done(result)

    def _render(self):
        # ★ 第一列用「启用 / 不启用」按钮(用户 2026-12-08):
        #   Win11 原生勾选标记不可见; 右侧仍显示前置条件文字。
        self.table.blockSignals(True)
        self.table.setRowCount(0)
        for i, item in enumerate(self.items):
            self.table.insertRow(i)
            host = QWidget()
            hl = QHBoxLayout(host)
            hl.setContentsMargins(4, 0, 4, 0)
            hl.setSpacing(8)
            btn = EnableButton()
            btn.setChecked(bool(item.get("enabled", True)))
            btn.toggled.connect(
                lambda on=False, k=i: self._on_row_enabled(k, on))
            hl.addWidget(btn)
            label = QLabel(self._label(item))
            label.setWordWrap(False)
            hl.addWidget(label, 1)
            self.table.setCellWidget(i, 0, host)
            # ★ 顺序调整(用户要求可手动调整): 左右并排的 ↑↓, 列表顺序=执行顺序
            order = QWidget()
            oh = QHBoxLayout(order)
            oh.setContentsMargins(0, 0, 0, 0)
            oh.setSpacing(2)
            for text, delta, tip in (("↑", -1, "上移(更早执行)"), ("↓", 1, "下移(更晚执行)")):
                b = QPushButton(text)
                b.setAutoDefault(False)      # QToolButton 没有这个方法(踩过)
                b.setToolTip(tip)
                # ★ 全局 QSS 给 QPushButton 设了 padding: 4px 12px —— 箭头按钮只有
                #   26px 宽, 左右内边距就吃掉 24px, 字被整个截掉(用户实测"看不到箭头")。
                #   小按钮必须内联覆盖 padding, 并固定尺寸放得下箭头。
                b.setFixedSize(26, 22)
                b.setStyleSheet("QPushButton { padding: 0px; font-weight: bold; }")
                b.setEnabled(0 <= i + delta < len(self.items))   # 首/末行置灰
                b.clicked.connect(lambda _=False, k=i, d=delta: self._move(k, d))
                oh.addWidget(b)
            self.table.setCellWidget(i, 1, order)
            eb = QPushButton("编辑")
            eb.setObjectName("tableActionBtn")   # 紧凑内边距(单元格只有 60px)
            eb.setAutoDefault(False)      # ★ 否则回车/焦点变化会误触发
            eb.clicked.connect(lambda _=False, k=i: self._edit(k))
            self.table.setCellWidget(i, 2, eb)
            db = QPushButton("删除")
            db.setObjectName("tableActionBtn")
            db.setAutoDefault(False)
            db.clicked.connect(lambda _=False, k=i: self._del(k))
            self.table.setCellWidget(i, 3, db)
        self.table.blockSignals(False)

    def _on_row_enabled(self, idx, on):
        """启用按钮切换 → 同步到 items"""
        if 0 <= idx < len(self.items):
            self.items[idx]["enabled"] = bool(on)

    def _on_item_changed(self, item):
        """(兼容)表格 item 变化; 启用状态已改由按钮维护。"""
        return

    def _toggle(self, idx, on):
        """(兼容入口)设置某项启用状态, 并同步第一列按钮"""
        if 0 <= idx < len(self.items):
            self.items[idx]["enabled"] = bool(on)
            host = self.table.cellWidget(idx, 0)
            btn = host.findChild(EnableButton) if host is not None else None
            if btn is not None:
                btn.blockSignals(True)
                btn.setChecked(bool(on))
                btn.blockSignals(False)

    def _edit(self, idx):
        dlg = PreconditionEditDialog(self.items[idx], self,
                                     app_group=self._app_group)
        if dlg.exec() == QDialog.Accepted:
            self.items[idx] = dlg.values()
            self._render()

    def _del(self, idx):
        if 0 <= idx < len(self.items):
            self.items.pop(idx)
            self._render()

    def _move(self, idx, delta):
        """上移/下移一条前置条件 —— 列表顺序就是执行顺序(用户要求可手动调整)"""
        new = idx + delta
        if not (0 <= new < len(self.items)):
            return
        self.items[idx], self.items[new] = self.items[new], self.items[idx]
        self._render()

    def _make_add_menu(self, parent):
        """添加菜单: 按类型分组列出(与「添加步骤」同风格), 选中即加入列表"""
        from core.session import PRECONDITION_TYPES
        menu = QMenu(parent)
        for t, spec in PRECONDITION_TYPES.items():
            a = QAction(spec["label"], menu)
            a.triggered.connect(lambda _=False, k=t: self._add_of_type(k))
            menu.addAction(a)
        return menu

    def _add_of_type(self, type_key):
        """新增前置条件: 弹出编辑框填写名称与参数(用户要求, 不直接默认增加)"""
        dlg = PreconditionEditDialog({"type": type_key, "enabled": True}, self,
                                     app_group=getattr(self, "_app_group", ""))
        if dlg.exec() == QDialog.Accepted:
            self.items.append(dlg.values())
            self._render()
            self.table.scrollToBottom()

    def values(self):
        return self.items


class NewCaseDialog(QDialog):
    """新建用例对话框: 用例名称 + APP 用例组(可选现有组或输入新组)"""

    def __init__(self, groups, parent=None, default_group=None):
        super().__init__(parent)
        self.setWindowTitle("新建用例")
        v = QVBoxLayout(self)
        v.addWidget(QLabel("用例名称"))
        self.name_edit = QLineEdit()
        self.name_edit.setPlaceholderText("输入新用例的名称")
        v.addWidget(self.name_edit)
        v.addWidget(QLabel("APP 用例组"))
        self.group_combo = _FitCombo()      # 组名长时也能看全
        self.group_combo.setEditable(True)
        self.group_combo.lineEdit().setPlaceholderText("选择现有组或输入新组名")
        if groups:
            # ⚠ 只在此处 addItems 一次 —— 上面再来一次会导致下拉里组名重复
            self.group_combo.addItems(groups)
            self.group_combo.currentTextChanged.connect(
                lambda _t, c=self.group_combo: c.fit_width_to_items())
            self.group_combo.fit_width_to_items()
            # 默认组: 有指定则选中它(用户反馈: 别默认进错组), 否则第一项
            if default_group and default_group in groups:
                self.group_combo.setCurrentIndex(groups.index(default_group))
            else:
                self.group_combo.setCurrentIndex(0)
        v.addWidget(self.group_combo)
        btns = QHBoxLayout()
        cancel = QPushButton("取消")
        ok = QPushButton("创建")
        ok.setObjectName("runBtn")
        cancel.clicked.connect(self.reject)
        ok.clicked.connect(self.accept)
        btns.addStretch(1)
        btns.addWidget(cancel)
        btns.addWidget(ok)
        v.addLayout(btns)
        self.name_edit.setFocus()
        make_card_dialog(self, close=False)   # 无外框卡片风格

    def values(self):
        return (self.name_edit.text().strip(),
                self.group_combo.currentText().strip())


class BatteryMonitorDialog(QDialog):
    """电量监测参数弹窗(用户 2026-11-03: 参数不放主界面, 按钮只显示 启用/关闭)。

    与工具样式同步(setStyleSheet(STYLESHEET), 对话框不会自动继承主窗口样式表)。
    """

    def __init__(self, enabled=False, step=5, interval=60, parent=None,
                 case_steps=None, start=None):
        super().__init__(parent)
        self.setWindowTitle("电量监测")
        # ★ 对话框不会自动继承主窗口样式表 → 字体/字号不一致(与前置设置弹窗同因)
        self.setStyleSheet(STYLESHEET)
        self.setModal(True)
        v = QVBoxLayout(self)

        # ★ 用 StaticCheckBox 不用原生 QCheckBox: 原生走 Qt 状态机, 悬停/焦点/按下/
        #   勾选每次状态切换都是局部重绘, 1.5x DPI 下右/下边会裁掉一帧(闪动),
        #   _FormCheckBox 已修 hover/焦点仍剩"按下→勾选"两帧 —— 自绘一次画完整块,
        #   从根上没有部分边缘可闪(见 gui.widgets.StaticCheckBox 类注释)
        self.enable_chk = StaticCheckBox(
            "启用电量监测(运行时后台采样, 报告新增「电量监测」页)")
        self.enable_chk.setChecked(bool(enabled))
        self.enable_chk.setToolTip(
            "从本轮第一条用例开始采样, 整轮结束/停止时结束\n"
            "报告页含汇总(每 N% 段平均用时等)与详细(每 1% 变化)")
        v.addWidget(self.enable_chk)

        form = QFormLayout()
        # 窄数字框用 CompactSpin: 右侧按钮区点击不"没反应"(见 widgets 类注释)
        self.step_spin = CompactSpin()
        self.step_spin.setRange(1, 50)
        self.step_spin.setValue(int(step))
        # ★ 单位不放输入框里(用户 2026-11-03: "%和秒就不要放输入框里了") —— 标签写明
        self.step_spin.setToolTip("电量监测步长: 每下降 N% 记一段用时")
        form.addRow("电量监测步长(%)", self.step_spin)
        self.interval_spin = CompactSpin()
        self.interval_spin.setRange(5, 3600)
        self.interval_spin.setValue(int(interval))
        self.interval_spin.setToolTip("后台采样间隔(秒)")
        form.addRow("采样间隔(秒)", self.interval_spin)

        # ★ 指定从哪一步开始计时(用户 2026-11-11): 默认仍是"前置步骤后"。
        #   下拉项来自当前勾选的用例文件, 格式: 用例名 · 第N步 · 描述。
        # 用 _FitCombo: 长条目不会只显示半截, 弹出列表宽度也按最长项
        self.start_combo = _FitCombo()
        self.start_combo.setEditable(True)
        self.start_combo.setInsertPolicy(QComboBox.NoInsert)
        self.start_combo.addItem("前置步骤后（默认）", None)
        for case in case_steps or []:
            name = str((case or {}).get("case") or "").strip()
            for i, desc in enumerate((case or {}).get("steps") or [], 1):
                desc = str(desc or "").strip()
                if not name or not desc:
                    continue
                label = f"{name} · 第{i}步 · {desc}"
                self.start_combo.addItem(label, {"case": name, "desc": desc})
                self.start_combo.setItemData(
                    self.start_combo.count() - 1, label, Qt.ToolTipRole)
        if self.start_combo.count() > 1:
            self.start_combo.setToolTip(
                "从选中的步骤开始计时(该步骤一开始就启动监测);\n"
                "默认在前置步骤执行完后、第一条用例的步骤开始时启动")
            comp = self.start_combo.completer()
            if comp is not None:
                comp.setFilterMode(Qt.MatchContains)
                comp.setCaseSensitivity(Qt.CaseInsensitive)
            self.start_combo.fit_width_to_items()
        else:
            self.start_combo.setMinimumWidth(240)
            self.start_combo.setToolTip("先勾选用例, 才能选择具体步骤")
        # 恢复上次的选择(找不到就回到默认项)
        if isinstance(start, dict) and start.get("case") and start.get("desc"):
            for i in range(1, self.start_combo.count()):
                data = self.start_combo.itemData(i) or {}
                if (data.get("case") == start["case"]
                        and data.get("desc") == start["desc"]):
                    self.start_combo.setCurrentIndex(i)
                    break
        form.addRow("开始监测", self.start_combo)
        self.enable_chk.toggled.connect(self.start_combo.setEnabled)
        self.start_combo.setEnabled(self.enable_chk.isChecked())
        v.addLayout(form)

        btns = QHBoxLayout()
        cancel = QPushButton("取消")
        ok = QPushButton("确定")
        ok.setObjectName("runBtn")
        cancel.clicked.connect(self.reject)
        ok.clicked.connect(self.accept)
        btns.addStretch(1)
        btns.addWidget(cancel)
        btns.addWidget(ok)
        v.addLayout(btns)
        make_card_dialog(self, close=False)   # 无外框卡片风格

    def values(self):
        """(是否启用, 里程碑步长 %, 采样间隔 秒, 开始步骤 dict 或 None)"""
        start = None
        data = self.start_combo.currentData()
        if isinstance(data, dict):
            start = dict(data)
        elif self.start_combo.currentText().strip():
            # 用户输入过滤词后光标停在文本上: 按文字找回对应项
            text = self.start_combo.currentText().strip()
            for i in range(1, self.start_combo.count()):
                if self.start_combo.itemText(i) == text:
                    start = dict(self.start_combo.itemData(i) or {})
                    break
        return (self.enable_chk.isChecked(),
                self.step_spin.value(),
                self.interval_spin.value(),
                start)


# ── 裁剪模板(用户 2026-10-16) ──────────────────────────────────────────────

class _CropView(QWidget):
    """截图 + 裁剪框: 点一下定位、按住拖动、滚轮调大小(都换算回**原图像素**)"""

    def __init__(self, frame, box, scale, on_change):
        super().__init__()
        self.frame = frame
        self.box = box            # [x, y, w, h] 原图坐标
        self.scale = scale        # 显示缩放(≤1)
        self.on_change = on_change
        self._drag = None         # 拖动起点(框内偏移)
        # ★ 整屏图只转一次 QImage: 原来 paintEvent 里每帧都跑 cvtColor+copy,
        #   拖动裁剪框时每次重绘都转一遍大图, 手感很卡(用户 2026-12-11)
        self._qimage = _to_qimage(frame)
        self.setFixedSize(int(frame.shape[1] * scale), int(frame.shape[0] * scale))
        self.setMouseTracking(True)
        self.setCursor(Qt.CrossCursor)

    def to_img(self, pos):
        return int(pos.x() / self.scale), int(pos.y() / self.scale)

    def _clamp(self):
        # ★ 必须**原地**改(不要 self.box = [...]): 弹窗那边持有同一个列表当裁剪依据,
        #   重新绑定会让它拿到旧框 —— 拖动一次之后裁出来的就不是框里的东西了(测试逮到过)
        x, y, w, h = self.box
        H, W = self.frame.shape[:2]
        w, h = max(8, min(int(w), W)), max(8, min(int(h), H))
        x = max(0, min(int(x), W - w))
        y = max(0, min(int(y), H - h))
        self.box[:] = [x, y, w, h]

    def center_at(self, cx, cy):
        self.box[0] = cx - self.box[2] // 2
        self.box[1] = cy - self.box[3] // 2
        self._clamp()
        self.on_change()

    def resize_box(self, w, h):
        cx = self.box[0] + self.box[2] // 2
        cy = self.box[1] + self.box[3] // 2
        self.box[:] = [0, 0, int(w), int(h)]        # 原地改(见 _clamp 的说明)
        self.center_at(cx, cy)

    def mousePressEvent(self, ev):
        x, y = self.to_img(mouse_xy(ev))
        bx, by, bw, bh = self.box
        if bx <= x <= bx + bw and by <= y <= by + bh:
            self._drag = (x - bx, y - by)          # 点框内 → 拖动
        else:
            self._drag = (bw // 2, bh // 2)        # 点框外 → 以该点为心重新定位
            self.center_at(x, y)

    def mouseMoveEvent(self, ev):
        if self._drag is None:
            return
        x, y = self.to_img(mouse_xy(ev))
        self.box[0], self.box[1] = x - self._drag[0], y - self._drag[1]
        self._clamp()
        self.on_change()

    def mouseReleaseEvent(self, ev):
        self._drag = None

    def wheelEvent(self, ev):
        step = 4 if ev.angleDelta().y() > 0 else -4
        self.resize_box(self.box[2] + step, self.box[3] + step)

    def paintEvent(self, ev):
        from PySide6.QtGui import QColor, QPainter, QPen
        p = QPainter(self)
        p.scale(self.scale, self.scale)
        p.drawImage(0, 0, self._qimage)
        x, y, w, h = self.box
        p.setPen(QPen(QColor(0, 220, 255), max(2, int(2 / self.scale))))
        p.drawRect(x, y, w - 1, h - 1)
        p.setPen(QPen(QColor(255, 0, 255), max(1, int(1 / self.scale))))
        p.drawLine(x + w // 2, y, x + w // 2, y + h)
        p.drawLine(x, y + h // 2, x + w, y + h // 2)


def _to_qimage(frame_bgr):
    """numpy BGR → QImage(拷贝一份, 免得源数组被回收后花屏)"""
    import cv2
    from PySide6.QtGui import QImage
    rgb = np.ascontiguousarray(cv2.cvtColor(frame_bgr, cv2.COLOR_BGR2RGB))
    h, w = rgb.shape[:2]
    return QImage(rgb.data, w, h, 3 * w, QImage.Format_RGB888).copy()


def validate_template(frame_bgr, crop_bgr, min_score=0.62):
    """**当场校验模板** —— 用户 2026-10-16: "自动校验模板的准确性, 直接给匹配百分比结果"。

    指标都在**整屏**上算(不是跟自己比 —— 那永远是 100%, 没有信息量):
      · 原生匹配分: 模板照原尺寸在屏上找到几分(1.0 = 像素级一致);
      · 是否要靠缩放: 引擎是多尺度匹配, 但"要放大 1.5x/2.0x 才命中"通常意味着模板尺度与
        设备界面不一致(见 core/vision 的尺度预警);
      · **屏上还有几处也像它**(≥ 引擎阈值 min_score 的其它峰): 这才是"点错按钮"的根源 ——
        三星三个圆按钮的旧模板就是这样, 互相都过阈值;
      · 模板纹理强度: 几乎同色的模板既没用、又会让 NCC 在平坦区给出假高分。
    返回 (给人看的结论文本, 是否合格, 明细 dict)。
    """
    import cv2
    gray = cv2.cvtColor(frame_bgr, cv2.COLOR_BGR2GRAY) if frame_bgr.ndim == 3 else frame_bgr
    tpl = cv2.cvtColor(crop_bgr, cv2.COLOR_BGR2GRAY) if crop_bgr.ndim == 3 else crop_bgr
    th, tw = tpl.shape[:2]
    H, W = gray.shape[:2]
    out = {"原生匹配": 0.0, "最佳尺度": 1.0, "次高峰": 0.0, "区分度": 0.0,
           "其它命中": [], "模板标准差": float(tpl.std())}

    def _top_peaks(mat, n=4):
        """前 n 个峰: 每找到一个只压掉**它自己那个框**(+4px 边距), 免得同一个目标被数多次。

        ★ 抑制窗口不能开大: 早先按 3×3 个模板面积压, 把屏幕上**相邻的另一个按钮**一起
          抹掉了 —— 于是"屏上还有几处也像它"永远报 0, 恰好把最该报的漏了。
          (两个真目标比模板还近时本来就该算同一个目标, 所以边距给 4px 就够。)"""
        m = mat.copy()
        peaks = []
        for _ in range(n):
            _, sc, _, loc = cv2.minMaxLoc(m)
            if sc <= -1:
                break
            peaks.append((float(sc), (loc[0] + tw // 2, loc[1] + th // 2)))
            # 抑制窗口 = loc ± 半个模板(等价于"中心相距不到半个模板的算同一个目标")。
            # ★ 两种错法都踩过:
            #   · 按 loc 往右扩一个模板(2 倍宽) → 把 1.3 个模板宽以外的**另一个按钮**
            #     一起抹掉, 恰好漏掉最该报的那条;
            #   · 以峰中心画一个模板大小的框 → 连 **loc 差 1px 的同目标峰**都没盖住,
            #     于是同一个按钮被数成 3、4 处"别的目标"(假警报)。
            m[max(0, loc[1] - th // 2):loc[1] + th // 2,
              max(0, loc[0] - tw // 2):loc[0] + tw // 2] = -1
        return peaks

    peaks = _top_peaks(cv2.matchTemplate(gray, tpl, cv2.TM_CCOEFF_NORMED))
    n_score, n_center = peaks[0] if peaks else (0.0, (0, 0))
    second = peaks[1][0] if len(peaks) > 1 else 0.0
    others = [p for p in peaks[1:] if p[0] >= min_score]

    best_scale, best_score = 1.0, n_score
    for f in getattr(vision, "NCC_SCALES", (1.0,)):
        if f == 1.0:
            continue
        rw, rh = int(round(tw * f)), int(round(th * f))
        if rw < 8 or rh < 8 or rw >= W or rh >= H:
            continue
        _, sc, _, _ = cv2.minMaxLoc(cv2.matchTemplate(gray, cv2.resize(tpl, (rw, rh)),
                                                     cv2.TM_CCOEFF_NORMED))
        if sc > best_score:
            best_scale, best_score = f, float(sc)
    out.update({"原生匹配": n_score, "最佳尺度": best_scale, "次高峰": second,
                "区分度": n_score - second, "其它命中": others, "命中中心": n_center})

    flat = float(tpl.std()) < 5
    ok = True
    tips = []
    if flat:
        tips.append("模板几乎没有纹理(几乎同色) —— 匹配不可靠, 请裁到有内容的区域")
        ok = False
    elif n_score < 0.9:
        tips.append("在屏上都找不到它自己(原生匹配 %.0f%%, 偏低)" % (n_score * 100))
        ok = False
    if best_scale != 1.0:
        tips.append("要缩放到 %.2fx 才命中最准 —— 多半模板尺度与设备界面不一致" % best_scale)
    # ★ 判据用**区分度**(最佳 - 次高), 不是"次高有没有过引擎阈值":
    #   实测真机上正确的整盘模板也有 55~67% 的次高(那是屏幕上的另一个按钮/相似图标),
    #   按绝对阈值会天天误报; 而真正危险的模板是"和别处几乎一样"—— 次高贴着最佳
    #   (旧暂停模板 0.663 命中"启动"按钮、与它的最佳只差 0.04, 这就是点错按钮的来源)。
    margin_ok = (n_score - second) >= 0.25 and second < 0.9
    if not margin_ok and not flat:
        tips.append("屏上**另有 %d 处也像它**(最高 %.0f%%, 与最佳仅差 %.0f%%) —— 真机上容易"
                    "点错按钮, 建议把整个按钮盘(含图标)裁进去, 别带按钮外的背景"
                    % (max(1, len(others)), second * 100, (n_score - second) * 100))
        ok = False
    txt = "匹配 %.1f%% · 命中 %s · 次高 %.1f%% · %s" % (
        n_score * 100, n_center, second * 100,
        ("原生尺度 ✓" if best_scale == 1.0 else "需缩放 %.2fx ⚠" % best_scale))
    if tips:
        txt += "\n· " + "\n· ".join(tips)
    return txt, ok, out


class TemplateCropDialog(QDialog):
    """裁剪模板(用户 2026-10-16): 用**当前 APP 页面**的截图点选位置 → 自动裁 → 命名 →
    保存到本 APP 组的 templates/, 并**当场给出匹配百分比**校验。

    为什么要有它: 模板与真机界面尺度/内容对不上, 匹配就会"同形按钮互相误匹配"
    (实测: 三星三个圆按钮的旧模板都要放大 1.5~2 倍才命中, 于是互相串位)。
    在该设备上、看着当前画面裁, 是唯一能根治的办法。

    交互: 点一下 = 以该点为中心裁当前尺寸; 按住拖动 = 移动; 滚轮 = 调大小(每档 4px);
          也可用右侧"宽/高"输入框精确调。右侧实时显示裁出来的像素与校验结论。
    保存: 自动补 .png、清洗非法字符; 重名会问是否覆盖(否则自动加 _2/_3)。
    """

    DEFAULT_SIZE = 96      # 一个按钮盘的直径(真机实测 92) —— 见 README 的模板规范

    def __init__(self, frame, templates_dir, default_name="", parent=None):
        super().__init__(parent)
        self.setWindowTitle("裁剪模板 - 点选位置, 自动裁切")
        self._frame = frame
        self._dir = templates_dir
        self.saved_name = ""
        H, W = frame.shape[:2]
        size = min(self.DEFAULT_SIZE, W, H)
        self._box = [W // 2 - size // 2, H // 2 - size // 2, size, size]

        # ★ 视图大小要按屏幕收口: 原来固定最多 880 高, 在小屏/远程桌面上
        #   整个弹窗比屏幕还高, 底部「保存模板/取消」根本看不到(用户 2026-12-11)
        scr = QApplication.primaryScreen()
        avail = scr.availableGeometry() if scr is not None else None
        max_w = max(280, avail.width() - 380) if avail else 760   # 右侧面板约 300px
        max_h = max(260, avail.height() - 160) if avail else 880  # 留标题/边距
        view_w = min(760, max_w, W)
        view_h = min(880, max_h, H)
        scale = min(view_w / W, view_h / H, 1.0)

        root = QHBoxLayout(self)
        self.view = _CropView(frame, self._box, scale, self._on_box_changed)
        root.addWidget(self.view, 0)

        side = QVBoxLayout()
        root.addLayout(side, 1)
        side.addWidget(QLabel("裁出来的模板:"))
        self.preview = QLabel(alignment=Qt.AlignCenter)
        self.preview.setMinimumSize(240, 240)
        self.preview.setStyleSheet("background:#1b1b1b;border:1px solid #444;")
        side.addWidget(self.preview)

        form = QFormLayout()
        self.w_spin = QSpinBox()
        self.w_spin.setRange(8, W)
        self.w_spin.setSuffix(" px")
        self.h_spin = QSpinBox()
        self.h_spin.setRange(8, H)
        self.h_spin.setSuffix(" px")
        self.w_spin.setValue(size)
        self.h_spin.setValue(size)
        form.addRow("宽", self.w_spin)
        form.addRow("高", self.h_spin)
        self.name_edit = QLineEdit(default_name or "")
        self.name_edit.setPlaceholderText("模板名(自动补 .png)")
        form.addRow("文件名", self.name_edit)
        side.addLayout(form)
        self.w_spin.valueChanged.connect(self._on_spin)
        self.h_spin.valueChanged.connect(self._on_spin)

        self.verdict = QLabel()
        self.verdict.setWordWrap(True)
        side.addWidget(self.verdict)
        side.addWidget(QLabel(
            "提示: 点一下定位 / 拖动移动 / 滚轮或上面输入框调大小。\n"
            "★ 建议把**整个按钮盘(含图标)**裁进去, 别带按钮外的背景 —— 只裁图标会因图标\n"
            "  尺寸变化而失配, 带大片背景则会让同形按钮互相误匹配(见 README 模板规范)。"))
        side.addStretch()

        btns = QHBoxLayout()
        ok_btn = QPushButton("保存模板")
        ok_btn.setDefault(True)
        cancel = QPushButton("取消")
        ok_btn.clicked.connect(self._save)
        cancel.clicked.connect(self.reject)
        btns.addStretch()
        btns.addWidget(cancel)
        btns.addWidget(ok_btn)
        side.addLayout(btns)

        # 校验结果的防抖定时器: 拖动/滚轮期间只在停手后算一次(见 _refresh)
        self._validate_timer = QTimer(self)
        self._validate_timer.setSingleShot(True)
        self._validate_timer.setInterval(180)
        self._validate_timer.timeout.connect(self._update_verdict)

        self._refresh()
        make_card_dialog(self, close=False)   # 无外框卡片风格

    # ── 状态同步 ──
    def _crop(self):
        x, y, w, h = self._box
        return self._frame[y:y + h, x:x + w]

    def _on_spin(self):
        self.view.resize_box(self.w_spin.value(), self.h_spin.value())
        self._refresh()

    def _on_box_changed(self):
        self.w_spin.blockSignals(True)
        self.h_spin.blockSignals(True)
        self.w_spin.setValue(self._box[2])
        self.h_spin.setValue(self._box[3])
        self.w_spin.blockSignals(False)
        self.h_spin.blockSignals(False)
        self._refresh()

    def _refresh(self):
        self.view.update()
        crop = self._crop()
        pix = QPixmap.fromImage(_to_qimage(crop))
        if pix.width() > 240 or pix.height() > 240:
            pix = pix.scaled(240, 240, Qt.KeepAspectRatio, Qt.SmoothTransformation)
        self.preview.setPixmap(pix)
        # ★ 校验是整屏多尺度模板匹配, 拖动时每个鼠标事件都算一遍会明显卡顿
        #   (用户 2026-12-11) —— 预览图立即更新, 校验等停手后再算
        self._validate_timer.start()

    def _update_verdict(self):
        txt, ok, _detail = validate_template(self._frame, self._crop())
        self.verdict.setText(("✅ 校验通过\n" if ok else "⚠ 建议调整\n") + txt)
        self.verdict.setStyleSheet(
            "font-weight:600;color:%s;" % ("#2e9e4f" if ok else "#c9701a"))

    # ── 保存 ──
    def _save(self):
        from core import imgio, paths as _paths
        name = self.name_edit.text().strip() or "未命名模板"
        stem = name[:-4] if name.lower().endswith(".png") else name
        stem = _paths.safe_name(stem)
        fname = stem + ".png"
        try:
            os.makedirs(self._dir, exist_ok=True)
        except OSError as e:
            QMessageBox.warning(self, "裁剪模板", f"目录不可写: {e}")
            return
        path = os.path.join(self._dir, fname)
        if os.path.exists(path):
            r = QMessageBox.question(self, "模板已存在", f"{fname} 已存在, 覆盖它吗?")
            if r != QMessageBox.Yes:
                i = 2
                while os.path.exists(os.path.join(self._dir, f"{stem}_{i}.png")):
                    i += 1
                fname = f"{stem}_{i}.png"
                path = os.path.join(self._dir, fname)
        if not imgio.imwrite(path, self._crop()):
            QMessageBox.warning(self, "裁剪模板", "写入失败(见日志)")
            return
        self.saved_name = fname
        log.info("[裁剪模板] 已保存 %s (%dx%d)", path, self._box[2], self._box[3])
        self.accept()


def apply_update_and_restart(win):
    """启动 OTA 替换脚本并立刻退出本进程（实现从 main_window 挪出，2026-11-27）。

    ★ 必须 os._exit 而不是正常退出: 单文件 exe 内已释放的 Qt/opencv DLL 句柄若
      不立刻释放, bat 里的改名/复制会因文件被锁而失败(参考项目实战踩过)。
    ★ 下载期间用户可能又点了「运行」—— 带着正在执行的用例退出会毁掉这一轮,
      必须拦下(下次定时器到点再提示)。
    """
    if getattr(win, "worker", None):
        win._update_message(
            "现在不能重启更新",
            "用例正在执行中。等这一轮跑完、重启程序后会重新提示更新。",
            kind="warn")
        return
    bat = getattr(win, "_update_bat_path", "")
    if not bat or not os.path.exists(bat):
        win._update_message("更新失败",
                            "替换脚本不存在，请重启程序后重试（启动时会自动检查更新）。",
                            kind="error")
        return
    # ★ 用户 2026-12-02 OTA 崩溃(crash.log: apply_update_and_restart → logging →
    #   gui/main_window.py emit access violation): 退出前先摘掉 GUI 日志桥,
    #   之后日志只落文件; 否则替换/退出过程中 Qt 的警告会经 crashlog 的 Qt 处理器
    #   再走 logging → 已销毁的 QObject.emit.
    try:
        win._detach_log_handler()
    except Exception:
        pass
    # 双保险: 确保 logger 上没有任何 GUI 桥(重复实例/旧窗口残留)
    try:
        from gui.log_bridge import detach_gui_handlers
        detach_gui_handlers()
    except Exception:
        pass
    # ★ 留痕: 这行之后本进程会 os._exit(0)(静默退出) —— 有这行才说明是**更新重启**,
    #   而不是崩溃(见 core/crashlog.py)。
    log.info("[退出] 应用更新: 已启动替换脚本, 本进程即将退出并自动重启")
    import subprocess
    # ★ 不弹 cmd 黑框(用户 2026-12-10): 用 CREATE_NO_WINDOW 隐藏控制台,
    #   输出全部丢弃; 替换脚本不需要交互。
    subprocess.Popen(
        ["cmd", "/c", bat],
        creationflags=subprocess.CREATE_NO_WINDOW
        | subprocess.CREATE_NEW_PROCESS_GROUP,
        cwd=os.path.dirname(bat),
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    os._exit(0)


def prompt_ready_update(win, version):
    """已下载好、点过「稍后」的更新包: 再查到同版本时只提示重启(2026-11-27)。

    返回 True = 已处理（弹过窗），调用方应直接 return，不要再走下载。
    """
    bat = getattr(win, "_update_bat_path", "")
    if not (getattr(win, "_update_ready_version", "") == version
            and bat and os.path.exists(bat)):
        return False
    picked = win._update_message(
        "更新包已下载",
        f"v{version} 更新包已经下载并通过校验，无需重新下载。\n\n"
        "点「立即重启」即可完成替换并重新启动。",
        buttons=["立即重启", "稍后"], default=0)
    if picked == "立即重启":
        apply_update_and_restart(win)
    return True


# ── OTA 更新弹窗去重(用户 2026-11-30: 弹窗只能有一个, 不能重复弹) ──

def _update_settings():
    """QSettings 从 gui.main_window 取 —— 测试会把那里的 QSettings 换成内存替身。"""
    from gui import main_window as mw
    return mw.QSettings("vacuum_test", "case_studio")


def dismissed_update_version():
    """用户点过「稍后」的版本(持久化, 重启后仍生效)。"""
    try:
        return str(_update_settings().value("update/dismissed_version", "") or "")
    except Exception:
        return ""


def remember_update_dismissed(version):
    try:
        st = _update_settings()
        st.setValue("update/dismissed_version", str(version))
        st.sync()
    except Exception as e:
        log.debug(f"[更新] 保存稍后版本失败(忽略): {e}")


def dismissed_local_package_version():
    """用户对「本地已有更新包」点过「稍后」的版本。

    ★ 与正常 OTA 的 dismissed_version **分开存**: 两套提示互不影响 —— 用户对本地包
      点稍后, 不能把之后正常在线更新也一起静音(用户 2026-12-10)。
    """
    try:
        return str(_update_settings().value(
            "update/local_pkg_dismissed", "") or "")
    except Exception:
        return ""


def remember_local_package_dismissed(version):
    try:
        st = _update_settings()
        st.setValue("update/local_pkg_dismissed", str(version))
        st.sync()
    except Exception as e:
        log.debug(f"[更新] 保存本地包稍后版本失败(忽略): {e}")


def _start_local_update(win, state):
    """用本地已保存的更新包准备升级(不下载), 成功后直接重启替换。

    解压/生成替换脚本仍走后台线程 —— 400MB 包在 GUI 线程解压会把窗口卡死。
    """
    from core import updater
    from gui import main_window as mw
    from gui.threads import UpdateDownloadThread
    from gui.update_ui import (start_progress, finish_progress,
                               enter_ota_only, leave_ota_only)

    th = getattr(win, "_update_download_thread", None)
    if th is not None and th.isRunning():
        win._set_status("更新包正在准备，请稍候…")
        return
    version = str(state.get("version") or "")
    info = updater.VersionInfo(version=version,
                               sha256=str(state.get("sha256") or ""))
    win._update_target_version = version
    thread = UpdateDownloadThread(mw.load_config(), info, None, win,
                                  pkg_path=state.get("zip_path", ""))
    win._update_download_thread = thread
    thread.progress.connect(win._on_download_progress)

    def _done(bat, err):
        finish_progress(win)
        win._set_nav_message("")
        if err:
            # 准备失败(解压/磁盘): 恢复主界面, 清掉"本会话已提示", 下次还能再问
            leave_ota_only(win)
            win._local_pkg_prompted_version = ""
            win._update_prompt_open = True
            try:
                win._update_message(
                    "更新没有成功",
                    f"{err}\n\n程序仍是可用的，稍后可以再试一次。", kind="error")
            finally:
                win._update_prompt_open = False
            return
        win._update_bat_path = bat
        win._update_ready_version = version
        apply_update_and_restart(win)
        leave_ota_only(win)      # 只有替换脚本缺失等提前返回才会走到

    thread.done.connect(_done)
    enter_ota_only(win); start_progress(win, version, "正在准备本地更新包…")
    win._set_nav_message(f"正在准备更新 v{version}…")
    thread.start()


def prompt_local_update(win, manual=False, remote_version=""):
    """本地已有校验好的更新包: 让用户选「重新安装 / 删除安装包 / 稍后」。

    返回 True = 已处理(不应再弹"发现新版本"); False = 没有本地包, 或用户删除了包,
    调用方可以继续走正常下载流程。

    ★ 用户 2026-12-10: 更新失败后下载好的包要保留, 下次检测到就直接问要不要用,
      不能悄悄删掉让用户重下 400MB。
    """
    from core import updater
    from core.version import is_newer

    # 正在执行用例: 更新提示一律延后(用户 2026-12-10)
    if getattr(win, "worker", None):
        return True
    state = updater.local_ready_update()
    if not state:
        return False
    version = state["version"]
    # 远程已经有更新版本: 按正常流程下载新的。本地旧包先保留 —— 新包下载是
    # 写 .part 再原子替换, 万一下载失败, 用户手里仍有可离线重试的旧包。
    if remote_version and is_newer(str(remote_version), version):
        log.info(f"[更新] 本地 v{version} 更新包已过时(远程 v{remote_version}), "
                 f"保留旧包, 下载新版本")
        return False
    # 本会话已提示过 / 用户点过「稍后」: 自动检查不再打扰(手动检查照常弹)
    # ★ 用自己的去重键, 不碰正常 OTA 的 _ready_prompted_version / dismissed_version
    if (not manual and version
            == getattr(win, "_local_pkg_prompted_version", "")):
        return True
    if not manual and version == dismissed_local_package_version():
        return True

    prev_open = getattr(win, "_update_prompt_open", False)
    win._update_prompt_open = True
    try:
        picked = win._update_message(
            f"本地更新包待安装（v{version}）",
            "这是上次更新未完成时保留下来的安装包，已通过校验，"
            "不需要联网下载。\n\n"
            "选择「重新安装」会直接走 OTA 替换流程：关闭程序、完成替换并自动重启；"
            "「删除安装包」只删除本地包，更新检查照常进行。\n"
            "配置、用例、模板都不会受影响。",
            kind="local",
            buttons=["重新安装", "删除安装包", "稍后"], default=0)
    except Exception as e:
        log.warning(f"[更新] 本地更新包提示失败: {e}")
        return False
    finally:
        win._update_prompt_open = prev_open
    if picked == "重新安装":
        _start_local_update(win, state)
        win._local_pkg_prompted_version = version
        return True
    if picked == "删除安装包":
        removed = updater.discard_local_update()
        log.info(f"[更新] 已删除本地更新包 v{version}"
                 f"({', '.join(removed) or '无文件'})")
        try:
            win._set_status("已删除本地更新包")
        except Exception:
            pass
        return False
    # 「稍后」/直接关窗: 记住版本, 自动检查不再重复打扰(只静音本地包提示)
    remember_local_package_dismissed(version)
    win._local_pkg_prompted_version = version
    return True


def prompt_update(win, result, manual):
    """检查到新版本后的弹窗: 去重 + 展示。返回 True = 已处理。

    规则(用户 2026-11-30):
      · 同一版本的自动检查只弹一次 —— 用户点过「稍后」的版本记录下来,
        重启后也不再自动弹(强制更新除外);
      · 手动检查是用户的明确动作, 照常回应;
      · 更新弹窗没关时不叠第二个, 迟到的检查结果直接忽略。
    """
    from core.version import __version__
    # 正在执行用例: 不在此时弹任何更新窗(用户 2026-12-10)
    if getattr(win, "worker", None):
        log.info("[更新] 用例执行中, 本次更新提示延后")
        return True
    info = result.info
    version = str(getattr(info, "version", "") or "")
    # 下载好但点了「稍后」: 同一提示在自动检查里只出现一次
    if (not manual and version
            and version == getattr(win, "_ready_prompted_version", "")):
        log.info(f"[更新] v{version} 更新包已就绪，本次自动检查不再重复提示")
        return True
    win._update_prompt_open = True
    try:
        handled = prompt_ready_update(win, info.version)
        if handled:
            win._ready_prompted_version = version
        elif prompt_local_update(win, manual, info.version):
            # 本地包提示有自己的去重状态; 直接返回, 不影响正常 OTA 的记录与弹窗
            return True
    finally:
        win._update_prompt_open = False
    if handled:
        return True
    # 用户点过「稍后」的版本: 自动检查不再重复弹窗(强制更新除外)
    if (not manual and not result.force and version
            and version == dismissed_update_version()):
        log.info(f"[更新] v{version} 已提示过并选择稍后，自动检查不再弹窗")
        return True
    notes = (info.release_notes or "").strip()
    if len(notes) > 600:
        notes = notes[:600] + "…"
    head = f"发现新版本 v{info.version}"
    if result.force:
        head += "（需更新）"
    body = f"当前版本：v{__version__}\n最新版本：v{info.version}"
    if info.release_date:
        body += f"（{info.release_date}）"
    if notes:
        body += f"\n\n更新内容\n{notes}"
    buttons = ["立即更新"] if result.force else ["立即更新", "稍后再说"]
    win._update_prompt_open = True
    try:
        picked = win._update_message(head, body, buttons=buttons, default=0)
    finally:
        win._update_prompt_open = False
    if picked == "立即更新":
        win._start_update_download(result)
    elif version and not result.force:
        # 「稍后再说」/直接关窗都算放弃本次提示: 记住版本, 不再重复打扰
        remember_update_dismissed(version)
    return True


class CaseOrderDialog(QDialog):
    """用例列表手动排序窗口（只作用于用例列表，不涉及用例步骤）。

    用户 2026-12-08: 点击列表头「排序」→ 只显示当前选中用例组的用例，
    可拖动或点「上移/下移」调整执行顺序，确定后写回 case_order。
    """

    def __init__(self, items, parent=None, title="用例排序"):
        super().__init__(parent)
        self.setWindowTitle(title)
        self.setStyleSheet(STYLESHEET)
        self.resize(420, 520)
        v = QVBoxLayout(self)
        tip = QLabel("拖动或点「上移 / 下移」调整顺序；只作用于当前选中的用例组。")
        tip.setWordWrap(True)
        tip.setStyleSheet("color:#64748b;font-size:12px;")
        v.addWidget(tip)
        self.listw = QListWidget()
        self.listw.setDragDropMode(QAbstractItemView.InternalMove)
        self.listw.setDefaultDropAction(Qt.MoveAction)
        self.listw.setSelectionMode(QAbstractItemView.SingleSelection)
        for key, label in items or []:
            it = QListWidgetItem(str(label))
            it.setData(Qt.UserRole, key)
            self.listw.addItem(it)
        v.addWidget(self.listw, 1)
        row = QHBoxLayout()
        up = QPushButton("上移")
        down = QPushButton("下移")
        up.clicked.connect(lambda: self._move(-1))
        down.clicked.connect(lambda: self._move(1))
        row.addWidget(up)
        row.addWidget(down)
        row.addStretch(1)
        cancel = QPushButton("取消")
        ok = QPushButton("确定")
        for b in (cancel, ok):
            b.setAutoDefault(False)
            b.setDefault(False)
        cancel.clicked.connect(self.reject)
        ok.clicked.connect(self.accept)
        row.addWidget(cancel)
        row.addWidget(ok)
        v.addLayout(row)
        if self.listw.count():
            self.listw.setCurrentRow(0)
        make_card_dialog(self, close=False)   # 无外框卡片风格

    def _move(self, delta):
        r = self.listw.currentRow()
        j = r + delta
        if r < 0 or not (0 <= j < self.listw.count()):
            return
        it = self.listw.takeItem(r)
        self.listw.insertItem(j, it)
        self.listw.setCurrentRow(j)

    def ordered_keys(self):
        return [self.listw.item(i).data(Qt.UserRole)
                for i in range(self.listw.count())]
