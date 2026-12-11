# -*- coding: utf-8 -*-
"""设备参数页 → 设备日志子页.

显示机器人运行状态变化与触发事件(清扫/回充/洗拖布/烘干/集尘/报错故障),
数据复用现有 APOS 上传流与 7809 调试流, 不新开会话。
"""
import re
import threading
import time
from datetime import datetime, timedelta

from PySide6.QtCore import Qt, QThread, QTimer, Signal
from PySide6.QtGui import QKeySequence, QShortcut
from PySide6.QtWidgets import (QAbstractItemView, QApplication,
                               QHBoxLayout, QHeaderView, QLabel, QMenu,
                               QPushButton, QTableWidget, QTableWidgetItem,
                               QVBoxLayout, QWidget)
from gui.widgets import NoWheelComboBox

from core.apos import faults
from core.apos.status import CLEAN_STATUSES, status_label

MAX_ROWS = 500
CATEGORIES = ("全部", "清扫", "全局清扫", "选区清扫", "划区清扫", "定点清扫",
              "充电", "回充", "洗拖布", "烘干", "集尘", "建图", "报错故障",
              "内存", "其他")
CLEAN_CATEGORIES = frozenset({"全局清扫", "选区清扫", "划区清扫", "定点清扫"})
COL_TIME, COL_CAT, COL_NAME, COL_RAW, COL_DETAIL = range(5)

#: event:xxx / event_id xxx(带不带冒号都见过)
_EVENT_RE = re.compile(
    r"event(?:_id)?\s*(?:[:=]\s*|\s+)([A-Za-z][A-Za-z0-9_]*)")
#: debug_proxy 的事件标签: `1317/debug_proxy E/error_fan_stuck: {}`
#: 只认 I/E 级别的标签; D/xxx.cpp 和 JSON 字段(error_code)不算事件。
_TAG_EVENT_RE = re.compile(r"(?:^|[\s/])[IE]/([a-z][a-z0-9_]*)\s*:")
_BEEP_RE = re.compile(r"beep:\s*(\d+)")
_CODE_RE = re.compile(r"\bcode[=:]\s*(\d+)")


def _status_name(status):
    """状态中文名; 满电单独叫「满电状态」而不是「充满」(用户 2026-12-10)."""
    if status == "work_status_full_charging":
        return "满电状态"
    return status_label(status) or status


def _event_detail(line):
    """事件说明只留可读信息(语音/故障码/内存), 没有就截断原始日志."""
    text = str(line or "")
    mem = re.search(r"Current memory free\s*(\d+)KB.*?Memory cleaner\s*(\d+)KB",
                    text, re.I)
    if mem:
        return f"剩余内存 {mem.group(1)}KB · 已清理 {mem.group(2)}KB"
    parts = []
    beep = _BEEP_RE.search(text)
    code = _CODE_RE.search(text)
    if beep:
        parts.append("语音 %s" % beep.group(1))
    if code:
        parts.append("故障码 %s" % code.group(1))
    if parts:
        return " · ".join(parts)
    return text.strip()[:160]


def _status_value(ok):
    value = (ok or {}).get("/CleanTask/CleanAppStatus")
    if isinstance(value, dict):
        return str(value.get("CleanAppStatus") or "")
    return str(value or "")


def _battery_value(ok):
    value = (ok or {}).get("/BatteryBattery/BatteryLevel")
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def status_category(status):
    """work_status_* → 页面类别."""
    status = str(status or "")
    if "wash_mop" in status or "wash" in status and "mop" in status:
        return "洗拖布"
    if "dry_mop" in status or "dry" in status:
        return "烘干"
    if "collect_dust" in status:
        return "集尘"
    if "error" in status or "fault" in status:
        return "报错故障"
    if "build_map" in status or "explore_map" in status:
        return "建图"
    if ("back_charge" in status or "go_charge" in status
            or "find_charger" in status or "base_station" in status):
        return "回充"
    if "charg" in status:
        return "充电"
    if status in CLEAN_STATUSES or "clean" in status:
        return "清扫"
    return "其他"


def clean_event_category(event):
    """清扫动作 → 具体清扫类型; 不是清扫启动事件返回 ""."""
    low = str(event or "").lower()
    if "segment_clean" in low:
        return "选区清扫"
    if "area_clean" in low:
        # current_area_clean_done / *_done 只是「区域清扫完成」; 具体是选区
        # 还是划区看不出来, 不能硬归到划区(用户 2026-12-10 实测)
        if any(k in low for k in ("current", "done", "finish", "complete")):
            return "清扫"
        return "划区清扫"
    if "curpoint" in low or "point_clean" in low or "spot_clean" in low:
        return "定点清扫"
    if "total_clean" in low or "clean_all" in low:
        return "全局清扫"
    return ""


_INTERNAL_SUFFIXES = (
    "_sort", "_state", "_mode", "_id", "_count", "_percent", "_time",
    "_distance", "_value", "_flag", "_conf", "_cfg", "_version", "_data",
    "_info", "_level", "_enable", "_adc", "_voltage", "_current", "_temp",
    "_vol", "_status",
)


def is_internal_event(event):
    """内部属性/进度类事件(不是用户要看的触发事件)."""
    ev = str(event or "").lower()
    if ev.startswith(("work_status_", "unclean")):
        return True
    return ev.endswith(_INTERNAL_SUFFIXES)


def event_category(event):
    """触发事件标识 → 页面类别; 返回 "" 表示不记录(内部杂项事件)."""
    ev = str(event or "").strip()
    if not ev:
        return ""
    low = ev.lower()
    if faults.is_fault_event(ev):
        return "报错故障"
    if is_internal_event(ev) and "erp" not in low:
        return ""
    if any(k in low for k in ("fail", "failure", "lost_pose")):
        return "报错故障"
    if any(k in low for k in ("build_map", "explore_map", "map_build")):
        return "建图"
    if ev.startswith("work_status_"):
        # 状态变化由每秒轮询记录; 调试流里的同名事件不再重复记一遍
        return ""
    # 清扫进度内部属性(unclean_percent 等)不是触发事件, 不刷进日志
    if (low.startswith("unclean") or low in (
            "clean_percent", "clean_progress", "clean_area",
            "clean_area_percent")):
        return ""
    # 定时/预约触发的清扫事件优先归到「其他」, 不要混进普通清扫
    if any(k in low for k in ("schedule", "appoint", "reserve", "timer")):
        return "其他"
    if "erp" in low:
        return "其他"
    # 内存清理事件(event_memory_cleaner)不是清扫动作: 名字里带 clean 会被
    # 下面的清扫判断误归类(用户 2026-12-11)
    if "memory" in low or low.startswith("mem_"):
        return "内存"
    if "wash" in low and "mop" in low:
        return "洗拖布"
    if "dry" in low:
        return "烘干"
    if "collect" in low and "dust" in low:
        return "集尘"
    if ("back_charge" in low or "go_charge" in low
            or "find_charger" in low):
        return "回充"
    if "charg" in low:
        return "充电"
    clean = clean_event_category(ev)
    if clean:
        return clean
    if any(k in low for k in ("clean", "sweep", "mop")):
        return "清扫"
    return ""


def clean_start_event(line):
    """解析 debug_proxy 的结构化 clean_start 行, 返回 (类别, 名称, 标识).

    AP 下发的清扫类型在参数里:
      cleanRange=CLEAN_RANGE_TOTAL → 全局;
      cleanRange=CLEAN_RANGE_AREA + areaFillType=FILL_TYPE_AUTO → 选区;
      areaFillType=FILL_TYPE_AREA → 划区;
      POINT/CURPOINT → 定点;
      isTimerWorkStart=true → 定时触发。
    """
    text = str(line or "")
    if "clean_start" not in text:
        return None
    if "isTimerWorkStart : true" in text or "isTimerWorkStart:true" in text:
        return "其他", "定时清扫触发", "clean_start_timer"
    range_m = re.search(r"cleanRange\s*:\s*(CLEAN_RANGE_[A-Z_]+)", text)
    fill_m = re.search(r"areaFillType\s*:\s*(FILL_TYPE_[A-Z_]+)", text)
    rng = range_m.group(1) if range_m else ""
    fill = fill_m.group(1) if fill_m else ""
    if rng == "CLEAN_RANGE_TOTAL":
        category = "全局清扫"
    elif "POINT" in rng:
        category = "定点清扫"
    elif fill == "FILL_TYPE_AUTO":
        category = "选区清扫"
    elif fill == "FILL_TYPE_AREA":
        category = "划区清扫"
    elif rng == "CLEAN_RANGE_AREA":
        category = "清扫"
    else:
        return None
    return category, "开始" + category, "clean_start"


def _erp_name(line):
    """ERP 事件按参数区分进入/退出, 看不出时写切换."""
    low = str(line or "").lower()
    if "enter" in low:
        return "进入ERP模式"
    if "exit" in low or "quit" in low or "leave" in low:
        return "退出ERP模式"
    return "切换ERP模式"


def event_ids_in_line(line):
    """从一行设备日志里提取事件标识(去重保序)."""
    text = str(line or "")
    out = [m.group(1) for m in _EVENT_RE.finditer(text)]
    for m in _TAG_EVENT_RE.finditer(text):
        ev = m.group(1)
        # 工作状态由 _record_status 单独记录, 不能再当触发事件
        if not ev.startswith("work_status_"):
            out.append(ev)
    seen = set()
    return [x for x in out if not (x in seen or seen.add(x))]


def event_display_name(ev, line):
    """事件中文名(ERP/清扫启动事件优先给出具体动作)."""
    if "erp" in str(ev).lower():
        return _erp_name(line)
    low = str(ev).lower()
    if "memory" in low or low.startswith("mem_"):
        return "内存信息"
    category = clean_event_category(ev)
    if category:
        if any(k in low for k in ("done", "finish", "complete")):
            return "区域清扫完成" if "area" in low else "清扫完成"
        return "开始" + category
    if any(k in low for k in ("build_map", "explore_map", "map_build")):
        return ("建图完成" if any(k in low for k in
                                ("done", "finish", "complete", "success"))
                else "开始建图")
    return faults.event_name(ev)


#: 机器人 syslog 时间戳(UTC) → 北京时间
_ROBOT_TZ_OFFSET = timedelta(hours=8)
_HISTORY_TS_RE = re.compile(r"^(\d{4}/\d{2}/\d{2} \d{2}:\d{2}:\d{2})")


def parse_history_text(text, hours=24, now=None):
    """解析机器人 syslog 里最近 N 小时的状态变化/触发事件."""
    now = now or datetime.now()
    since = now - timedelta(hours=float(hours))
    rows = []
    seen = {}
    last_event = {}
    last_status = ""
    last_clean_cat = ""
    for line in str(text or "").splitlines():
        m = _HISTORY_TS_RE.match(line.strip())
        if not m:
            continue
        try:
            dt = datetime.strptime(m.group(1), "%Y/%m/%d %H:%M:%S") \
                + _ROBOT_TZ_OFFSET
        except ValueError:
            continue
        if dt < since:
            continue
        stamp = dt.strftime("%Y-%m-%d %H:%M:%S")
        info = clean_start_event(line)
        if info:
            category, name, key = info
            prev = last_event.get(key)
            if prev is None or (dt - prev).total_seconds() >= 60:
                last_event[key] = dt
                if category in CLEAN_CATEGORIES:
                    last_clean_cat = category
                rows.append({"time": stamp, "category": category,
                             "name": name, "raw": key,
                             "detail": _event_detail(line)})
        sm = re.search(r"\b(work_status_[a-z_]+)\b", line)
        if sm:
            status = sm.group(1)
            if status != last_status:
                last_status = status
                category = status_category(status)
                if category == "清扫" and last_clean_cat:
                    category = last_clean_cat
                if category:
                    name = _status_name(status)
                    if category in CLEAN_CATEGORIES and name == "清扫中":
                        name = category + "中"
                    rows.append({"time": stamp, "category": category,
                                 "name": name, "raw": status,
                                 "detail": ""})
        for ev in event_ids_in_line(line):
            if ev.startswith("work_status_"):
                continue
            category = event_category(ev)
            if not category:
                continue
            key = (ev, line.lower() if "erp" in ev.lower() else "")
            if key in seen and seen[key] == stamp:
                continue
            # 同一事件 60 秒内只记一条(历史里报错会周期性重复)
            prev = last_event.get(key)
            if prev is not None and (dt - prev).total_seconds() < 60:
                continue
            seen[key] = stamp
            last_event[key] = dt
            rows.append({"time": stamp, "category": category,
                         "name": event_display_name(ev, line) or ev,
                         "raw": ev, "detail": _event_detail(line)})
    rows.sort(key=lambda r: r["time"])
    return rows[-MAX_ROWS:]


class HistoryWorker(QThread):
    """后台读取机器人 syslog(最近 24 小时), 不阻塞界面."""
    done = Signal(list)
    failed = Signal(str)

    def __init__(self, ip, hours=24, parent=None):
        super().__init__(parent)
        self._ip = ip
        self._hours = hours
        self._stop = threading.Event()
        self._client = None

    def stop(self):
        """关窗时叫停: 关闭 SSH 客户端可以立即打断阻塞中的 exec/read。"""
        self._stop.set()
        client = self._client
        if client is not None:
            try:
                client.close()
            except Exception:
                pass

    def run(self):
        from core.apos.map_data import _connect
        if self._stop.is_set():
            return
        client, err = _connect(self._ip, 8)
        if client is None:
            if not self._stop.is_set():
                self.failed.emit("SSH 连接失败: %s" % (err or "未知错误"))
            return
        self._client = client
        try:
            if self._stop.is_set():
                return
            _in, out, errf = client.exec_command(
                "cat /userdata/records/syslog/apos_*.log 2>/dev/null",
                timeout=20)
            text = out.read().decode("utf-8", "replace")
            if self._stop.is_set():
                return
            if not text.strip():
                text = ""
                _ = errf.read()
            self.done.emit(parse_history_text(text, hours=self._hours))
        except Exception as e:
            if not self._stop.is_set():
                self.failed.emit(str(e))
        finally:
            self._client = None
            try:
                client.close()
            except Exception:
                pass


class DeviceLogTab(QWidget):
    """运行状态变化 + 触发事件列表(只读, 最多 MAX_ROWS 行)."""

    def __init__(self, device=None, parent=None):
        super().__init__(parent)
        self.device = device if device is not None else parent
        self._rows = []
        self._seen = {}
        self._last_ts = time.time()
        self._last_status = ""
        self._last_clean_category = ""
        self._last_clean_ts = 0.0
        self._history_loading = False
        self._history_done = False
        self._history_worker = None
        self._paused = False
        self._filter = "全部"

        root = QVBoxLayout(self)
        root.setContentsMargins(0, 8, 0, 0)
        root.setSpacing(7)

        top = QHBoxLayout()
        self.state_label = QLabel("未连接设备")
        self.state_label.setStyleSheet("color:#334155;font-size:12px;")
        self.state_label.setWordWrap(True)
        top.addWidget(self.state_label, 1)
        root.addLayout(top)

        bar = QHBoxLayout()
        bar.addWidget(QLabel("类别"))
        self.filter_combo = NoWheelComboBox()
        self.filter_combo.addItems(CATEGORIES)
        self.filter_combo.setFixedWidth(120)
        self.filter_combo.currentTextChanged.connect(self._on_filter)
        bar.addWidget(self.filter_combo)
        bar.addStretch(1)
        self.pause_btn = QPushButton("暂停记录")
        self.pause_btn.setObjectName("chipBtn")
        self.pause_btn.clicked.connect(self._toggle_pause)
        bar.addWidget(self.pause_btn)
        self.clear_btn = QPushButton("清空")
        self.clear_btn.setObjectName("chipBtn")
        self.clear_btn.clicked.connect(self._clear)
        bar.addWidget(self.clear_btn)
        root.addLayout(bar)

        self.table = QTableWidget(0, 5)
        self.table.setHorizontalHeaderLabels(
            ["时间", "类别", "名称", "原始标识", "说明"])
        for c in range(self.table.columnCount()):
            self.table.horizontalHeaderItem(c).setTextAlignment(Qt.AlignCenter)
        self.table.verticalHeader().setVisible(False)
        self.table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        # 不要选中高亮/虚线焦点框(用户 2026-12-10)
        self.table.setSelectionMode(QAbstractItemView.ExtendedSelection)
        # 按行多选(Ctrl/Shift), 方便一次复制多行日志
        self.table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.table.setFocusPolicy(Qt.ClickFocus)
        self.table.setWordWrap(True)
        self.table.setTextElideMode(Qt.ElideNone)
        self.table.setContextMenuPolicy(Qt.CustomContextMenu)
        self.table.customContextMenuRequested.connect(self._table_menu)
        # ★ 只在焦点位于本表时生效: 默认的 WindowShortcut 会和设备参数页
        #   同窗口的 Ctrl+C 快捷键冲突, Qt 判定为歧义 → 两个都不触发
        #   (用户 2026-12-11 反馈设备日志无法快捷键复制)
        sc = QShortcut(QKeySequence.Copy, self.table,
                       activated=self._copy_selection)
        sc.setContext(Qt.WidgetWithChildrenShortcut)
        self.table.setStyleSheet(
            "QTableWidget{outline:0;} "
            "QTableWidget::item:focus{outline:none;} "
            "QTableWidget::item:selected{background:transparent;"
            "color:inherit;}")
        self.table.setAlternatingRowColors(True)
        self.table.setVerticalScrollMode(QAbstractItemView.ScrollPerPixel)
        hdr = self.table.horizontalHeader()
        hdr.setStretchLastSection(True)
        # 前四列按内容自适应宽度, 说明列占满剩余并按内容换行
        for col in (COL_TIME, COL_CAT, COL_NAME, COL_RAW):
            hdr.setSectionResizeMode(col, QHeaderView.ResizeToContents)
        # 行高按实际内容(说明换行后)自适应, 不再留大片空白
        self.table.verticalHeader().setSectionResizeMode(
            QHeaderView.ResizeToContents)
        root.addWidget(self.table, 1)

        self.timer = QTimer(self)
        self.timer.setInterval(1000)
        self.timer.timeout.connect(self.refresh)
        self.timer.start()

        if device is not None and hasattr(device, "connectionChanged"):
            device.connectionChanged.connect(self._on_connection)

    # ── 生命周期 ──
    def shutdown(self):
        """关窗前等历史/实时后台线程收尾(运行中的 QThread 被析构会 qFatal)."""
        self.timer.stop()
        worker = self._history_worker
        if worker is not None and worker.isRunning():
            # 先叫停(关闭 SSH 客户端打断 exec/read), 别再干等最多 30 秒 ——
            # 用户 2026-12-10: 2.0.58 关窗短暂"无响应"
            try:
                worker.stop()
            except Exception:
                pass
            # 3 秒还没退出(SSH 卡住)就脱离父对象, 关窗不再干等
            from gui.qthread_safe import detach_running_thread
            if not detach_running_thread(worker, 3000):
                self._history_worker = None

    def current_clean_category(self):
        """最近一次 clean_start 解析出的清扫类型(供参数表「工作状态」用)."""
        return self._last_clean_category or ""

    def _on_connection(self, connected, _label=""):
        self._last_ts = time.time()
        self._last_status = ""
        self._history_done = False
        if not connected:
            self.state_label.setText("未连接设备")

    def _toggle_pause(self):
        self._paused = not self._paused
        self.pause_btn.setText("继续记录" if self._paused else "暂停记录")

    def _on_filter(self, text):
        self._filter = str(text or "全部")
        self._rebuild()

    def _clear(self):
        self._rows = []
        self._seen = {}
        self.table.setRowCount(0)

    # ── 刷新 ──
    def refresh(self):
        """每秒调用一次: 更新当前状态, 采集状态变化与触发事件."""
        device = self.device
        if device is None:
            return
        svc = getattr(device, "service", None)
        if svc is None or not getattr(device, "connected", False):
            self.state_label.setText("未连接设备")
            return
        try:
            ok = (svc.latest() or {}).get("ok") or {}
        except Exception:
            return
        status = _status_value(ok)
        battery = _battery_value(ok)
        parts = []
        if status:
            parts.append("当前状态：%s" % _status_name(status))
        if battery is not None:
            parts.append("电量 %s%%" % battery)
        parts.append("更新 %s" % time.strftime("%H:%M:%S"))
        self.state_label.setText(" | ".join(parts))

        if not self._history_done and not self._history_loading:
            self._start_history()
        if self._paused:
            return
        # 先解析触发事件, 清扫启动类型才能带到同一拍的状态行上
        self._record_events()
        self._record_status(status, battery)

    def _start_history(self):
        """连接后自动加载最近 24 小时历史(用户 2026-12-10)."""
        ip = str(getattr(self.device, "connected_ip", "") or "")
        if not ip:
            return
        self._history_loading = True
        worker = HistoryWorker(ip, parent=self)
        self._history_worker = worker
        worker.done.connect(self._on_history_done)
        worker.failed.connect(self._on_history_failed)
        worker.finished.connect(self._on_history_finished)
        worker.start()

    def _on_history_done(self, rows):
        self._history_done = True
        if not rows:
            return
        merged = {(r["time"], r["category"], r["raw"], r["detail"]): r
                  for r in self._rows}
        for row in rows:
            merged[(row["time"], row["category"],
                    row["raw"], row["detail"])] = row
        self._rows = sorted(merged.values(),
                            key=lambda r: r["time"], reverse=True)[:MAX_ROWS]
        # 历史里最近一次 clean_start 的清扫类型, 回填当前「清扫中」状态行
        latest = ""
        for row in rows:
            if (str(row.get("raw") or "").startswith("clean_start")
                    and row.get("category") in CLEAN_CATEGORIES):
                latest = row["category"]
        if latest:
            self._last_clean_category = latest
            self._last_clean_ts = time.time()
            self._enrich_last_clean_status(latest)
        self._rebuild()

    def _on_history_failed(self, message):
        # 读不到历史不影响实时日志; 下次连接再试
        self._history_done = True
        self._on_history_finished()
        _ = message

    def _on_history_finished(self):
        self._history_loading = False
        self._history_worker = None

    def _enrich_last_clean_status(self, category):
        """状态行先到、清扫类型事件后到: 回填最近一条「清扫中」的具体类型."""
        for row in self._rows:
            raw = str(row.get("raw") or "")
            if not raw.startswith("work_status_") or "clean" not in raw:
                continue
            if row.get("category") in CLEAN_CATEGORIES or \
                    row.get("category") == "清扫":
                row["category"] = category
                row["name"] = category + "中"
                self._rebuild()
            return

    def _record_status(self, status, battery):
        if not status or status == self._last_status:
            return
        self._last_status = status
        category = status_category(status)
        if (category == "清扫" and self._last_clean_ts
                and time.time() - self._last_clean_ts <= 120):
            category = self._last_clean_category or category
        detail = []
        if battery is not None:
            detail.append("电量 %s%%" % battery)
        name = _status_name(status)
        if category in CLEAN_CATEGORIES and name == "清扫中":
            # 类别是具体清扫类型, 名称也写具体状态(用户 2026-12-10)
            name = category + "中"
        self._add_row(category, name, status, " · ".join(detail))

    def _record_events(self):
        mcu = None
        try:
            mcu = self.device.shared_mcu() if hasattr(
                self.device, "shared_mcu") else None
        except Exception:
            mcu = None
        if mcu is None:
            return
        try:
            lines = mcu.log_since(self._last_ts)
        except Exception:
            return
        now = time.time()
        self._last_ts = now
        for _ts, line in lines:
            # debug_proxy 的 clean_start 行带 cleanRange/areaFillType, 是判断
            # 全局/选区/划区/定点的权威来源(7809 流里没有 event: 前缀)
            info = clean_start_event(line)
            if info:
                category, name, key = info
                last = self._seen.get(key, 0.0)
                if now - last >= 2.0:
                    self._seen[key] = now
                    if category in CLEAN_CATEGORIES:
                        self._last_clean_category = category
                        self._last_clean_ts = now
                        self._enrich_last_clean_status(category)
                    self._add_row(category, name, key, _event_detail(line))
            for ev in event_ids_in_line(line):
                category = event_category(ev)
                if not category:
                    continue
                # ERP 进出是同一事件名、靠参数区分, 去重键要带上方向
                key = ev
                if "erp" in ev.lower():
                    low = str(line).lower()
                    key = ev + (":enter" if "enter" in low else
                                ":exit" if ("exit" in low or "quit" in low
                                            or "leave" in low) else "")
                last = self._seen.get(key, 0.0)
                if now - last < 2.0:
                    continue
                self._seen[key] = now
                if category in CLEAN_CATEGORIES:
                    self._last_clean_category = category
                    self._last_clean_ts = now
                    self._enrich_last_clean_status(category)
                name = event_display_name(ev, line)
                self._add_row(category, name or ev, ev,
                              _event_detail(line))

    def _table_menu(self, pos):
        menu = QMenu(self)
        copy_cell = menu.addAction("复制选中内容")
        copy_row = menu.addAction("复制整行")
        chosen = menu.exec(self.table.viewport().mapToGlobal(pos))
        if chosen is copy_cell:
            self._copy_selection()
        elif chosen is copy_row:
            self._copy_current_row()

    def _copy_selection(self):
        indexes = sorted(self.table.selectedIndexes(),
                         key=lambda i: (i.row(), i.column()))
        if not indexes:
            self._copy_current_row()
            return
        rows = {}
        for idx in indexes:
            # selectedIndexes() 返回 QModelIndex(没有 .text()), 要按行列取 item
            item = self.table.item(idx.row(), idx.column())
            rows.setdefault(idx.row(), []).append(
                item.text() if item is not None else "")
        QApplication.clipboard().setText(
            chr(10).join(chr(9).join(v) for v in rows.values()))

    def _copy_current_row(self):
        """复制整行: 有多个选中行时一次复制全部(用户 2026-12-11)."""
        rows = sorted({i.row() for i in self.table.selectedIndexes()})
        if not rows:
            row = self.table.currentRow()
            if row < 0:
                return
            rows = [row]
        lines = []
        for row in rows:
            values = [self.table.item(row, c).text()
                      if self.table.item(row, c) is not None else ""
                      for c in range(self.table.columnCount())]
            lines.append("\t".join(values))
        QApplication.clipboard().setText("\n".join(lines))

    def _add_row(self, category, name, raw, detail):
        row = {"time": time.strftime("%Y-%m-%d %H:%M:%S"),
               "category": category,
               "name": str(name or raw), "raw": str(raw or ""),
               "detail": str(detail or "")}
        self._rows.insert(0, row)
        del self._rows[MAX_ROWS:]
        # ★ 不再每来一条就全表重建(事件密集时滚轮会卡): 只在第一行插一条,
        #   超出上限时删最后一行(用户 2026-12-10)
        if self._filter != "全部" and row["category"] != self._filter:
            return
        self.table.insertRow(0)
        for c, key in ((COL_TIME, "time"), (COL_CAT, "category"),
                       (COL_NAME, "name"), (COL_RAW, "raw"),
                       (COL_DETAIL, "detail")):
            item = QTableWidgetItem(row[key])
            item.setTextAlignment(
                Qt.AlignLeft | Qt.AlignVCenter
                if c == COL_DETAIL else Qt.AlignCenter)
            if row["category"] == "报错故障":
                item.setForeground(Qt.red)
            self.table.setItem(0, c, item)
        # ★ 插入后显式按内容重算这一行的高度: 只靠 ResizeToContents 时, 说明列
        #   换行后的实际高度有时不会立刻生效, 表现为长说明被截成一行(用户 2026-12-10)
        self.table.resizeRowToContents(0)
        if self.table.rowCount() > MAX_ROWS:
            self.table.removeRow(self.table.rowCount() - 1)

    def _rebuild(self):
        rows = [r for r in self._rows
                if self._filter == "全部" or r["category"] == self._filter]
        self.table.setRowCount(len(rows))
        for r, row in enumerate(rows):
            for c, key in ((COL_TIME, "time"), (COL_CAT, "category"),
                           (COL_NAME, "name"), (COL_RAW, "raw"),
                           (COL_DETAIL, "detail")):
                item = QTableWidgetItem(row[key])
                item.setTextAlignment(
                    Qt.AlignLeft | Qt.AlignVCenter
                    if c == COL_DETAIL else Qt.AlignCenter)
                if row["category"] == "报错故障":
                    item.setForeground(Qt.red)
                self.table.setItem(r, c, item)
        # 历史/筛选重建是一次性批量: 最后统一按内容重算行高, 保证长说明完整换行
        self.table.resizeRowsToContents()
