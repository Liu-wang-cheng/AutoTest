# -*- coding: utf-8 -*-
"""模拟真实故障页: 通过改电池温度测量值触发真实保护/上报链路。

当前只放电池保护 4 个场景(充电高/低温、放电高/低温)。流程会 SSH 操作机器人,
必须保证无论成功/失败/停止都恢复温度表; 页面只做 UI/进度, 具体逻辑在
core.apos.battery_sim。
"""
import html
import re
import threading
import time

from PySide6.QtCore import QTimer, Qt, Signal, QThread
from PySide6.QtGui import QTextOption
from PySide6.QtWidgets import (QHBoxLayout, QLabel, QTextEdit, QPushButton, QSpinBox,
                               QVBoxLayout, QWidget)
from gui.card_messagebox import QMessageBox
from gui.widgets import NoWheelComboBox

from core.apos import battery_sim
from core.apos.status import status_label
from core.logger import get_logger

log = get_logger()


class _RecoverWorker(QThread):
    """后台检查/恢复上次未完成的模拟状态(SSH, 不能卡 UI)."""
    log_line = Signal(str)
    done = Signal(bool)

    def __init__(self, ip, parent=None):
        super().__init__(parent)
        self._ip = ip

    def run(self):
        sim = battery_sim.BatterySim(self._ip, log_fn=self.log_line.emit)
        try:
            self.done.emit(bool(sim.recover_stale()))
        except Exception as e:
            self.log_line.emit("[恢复] 自动恢复失败: %s" % e)
            self.done.emit(False)
        finally:
            sim.close()


class _ReadyWorker(QThread):
    """后台探测设备是否稳定可用(SSH + carrier + APOS 应用状态)."""
    result = Signal(bool, str)

    def __init__(self, ip, svc, timeout=90, parent=None):
        super().__init__(parent)
        self._ip = ip
        self._svc = svc
        self._timeout = timeout
        self._stop_event = threading.Event()

    def stop(self):
        self._stop_event.set()

    def run(self):
        sim = battery_sim.BatterySim(self._ip)
        try:
            battery_sim.wait_ready(sim, self._svc, stop=self._stop_event,
                                   timeout=self._timeout)
            self.result.emit(True, "")
        except Exception as e:
            self.result.emit(False, str(e))
        finally:
            sim.close()


class _SimWorker(QThread):
    log_line = Signal(str)
    finished_run = Signal(bool, str, object)     # ok, 失败原因, 完整结果

    def __init__(self, device, cases, sim, hold_s=60, parent=None):
        super().__init__(parent)
        self._device = device
        self._cases = list(cases or [])
        self._sim = sim
        self._hold_s = int(hold_s)
        self._stop = threading.Event()

    def stop(self):
        self._stop.set()

    def run(self):
        try:
            svc = getattr(self._device, "service", None)
            mcu = (self._device.shared_mcu()
                   if hasattr(self._device, "shared_mcu") else None)
            if svc is None:
                raise battery_sim.BatterySimError("设备未连接")
            results = []
            for case in self._cases:
                if self._stop.is_set():
                    break
                self.log_line.emit("\n—— %s ——" % case.get("name", ""))
                res = battery_sim.run_scenario(
                    self._sim, svc, mcu, case,
                    log_fn=self.log_line.emit, stop=self._stop,
                    hold_s=self._hold_s)
                res["label"] = case.get("name") or res.get("label")
                results.append(res)
            ok = bool(results) and all(bool(r.get("ok")) for r in results)
            reasons = [str(r.get("reason") or "") for r in results
                       if not r.get("ok")]
            reason = "；".join(x for x in reasons if x) or (
                "通过" if ok else "未捕获到事件上报")
            self.finished_run.emit(ok, reason, {"results": results})
        except Exception as e:
            self.finished_run.emit(False, str(e), {})
        finally:
            try:
                self._sim.close()
            except Exception:
                pass


class RealFaultPage(QWidget):
    """独立一级页: 模拟真实故障(目前电池保护)."""

    runningChanged = Signal(bool)

    def __init__(self, device=None, parent=None):
        super().__init__(parent)
        self.device = device if device is not None else parent
        self.worker = None
        self._recover_worker = None
        self._ready_worker = None
        self._stopping = False
        self._device_ready = False
        self._was_connected = False
        self._timer = QTimer(self)
        self._timer.setInterval(1000)
        self._timer.timeout.connect(self._refresh_state)

        root = QVBoxLayout(self)
        root.setContentsMargins(14, 10, 14, 10)
        root.setSpacing(8)

        head = QHBoxLayout()
        title = QLabel("模拟真实故障")
        title.setStyleSheet("font-size:16px;font-weight:700;color:#1e293b;")
        head.addWidget(title)
        head.addStretch(1)
        root.addLayout(head)

        # 第二行: 场景 + 目标温度 + 保持时间(用户 2026-12-09)
        ctrl = QHBoxLayout()
        ctrl.addWidget(QLabel("场景"))
        self.scenario_combo = NoWheelComboBox()
        self.scenario_combo.setFixedWidth(160)
        self.scenario_combo.addItem("请选择场景", "")
        for g in battery_sim.SCENARIO_GROUPS:
            self.scenario_combo.addItem(g["name"], g["id"])
        ctrl.addWidget(self.scenario_combo)
        ctrl.addSpacing(10)
        # 目标温度只对电池充放电保护场景有意义, 绑定在这个容器上按选择显隐
        self.temp_host = QWidget()
        temp_row = QHBoxLayout(self.temp_host)
        temp_row.setContentsMargins(0, 0, 0, 0)
        temp_row.setSpacing(6)
        temp_row.addWidget(QLabel("目标温度"))
        self.target_spin = QSpinBox()
        # 输入阶段不限制大小, 超出 -40~80 只在回车/失焦时夹到边界(用户 2026-12-09)
        self.target_spin.setRange(-999, 999)
        self.target_spin.setFixedWidth(100)
        self.target_spin.setKeyboardTracking(False)
        self.target_spin.setToolTip(
            "只设目标温度, 不区分高低; 超出 -40~80°C 自动按边界值处理")
        temp_row.addWidget(self.target_spin)
        temp_row.addWidget(QLabel("°C"))
        self.target_spin.editingFinished.connect(self._clamp_target)
        ctrl.addWidget(self.temp_host)
        ctrl.addSpacing(6)
        ctrl.addWidget(QLabel("保持"))
        self.hold_spin = QSpinBox()
        self.hold_spin.setRange(5, 300)
        self.hold_spin.setValue(60)
        self.hold_spin.setFixedWidth(90)
        self.hold_spin.setToolTip("温度保持/等待事件的最长时间；不同项目保护判定时间不同")
        ctrl.addWidget(self.hold_spin)
        ctrl.addWidget(QLabel("秒"))
        ctrl.addSpacing(10)
        self.start_btn = QPushButton("模拟触发")
        self.start_btn.setObjectName("runBtn")
        self.start_btn.clicked.connect(self.start)
        ctrl.addWidget(self.start_btn)
        self.stop_btn = QPushButton("停止并恢复")
        self.stop_btn.setObjectName("chipBtn")
        self.stop_btn.setEnabled(False)
        self.stop_btn.clicked.connect(self.stop)
        ctrl.addWidget(self.stop_btn)
        ctrl.addStretch(1)
        self.scenario_combo.currentIndexChanged.connect(
            self._on_scenario_changed)
        self._on_scenario_changed()
        root.addLayout(ctrl)

        self.state_label = QLabel("未连接设备")
        self.state_label.setStyleSheet("color:#475569;font-size:12px;")
        self.state_label.setWordWrap(True)
        # 默认未选场景: 温度/状态先隐藏(选中充放电保护后再显示, 用户 2026-12-10)
        self.state_label.setVisible(bool(self._group()))
        root.addWidget(self.state_label)
        self.step_label = QLabel("")
        self.step_label.setStyleSheet("color:#b45309;font-size:12px;")
        self.step_label.setWordWrap(True)
        root.addWidget(self.step_label)

        # 测试结果放在日志上方(用户 2026-12-09): 先看结果再看明细
        self.result_label = QLabel("")
        self.result_label.setStyleSheet("font-size:13px;")
        self.result_label.setWordWrap(True)
        root.addWidget(self.result_label)

        self.log_view = QTextEdit()
        self.log_view.setReadOnly(True)
        self.log_view.document().setMaximumBlockCount(2000)
        self.log_view.setMinimumHeight(140)
        # 设备日志里可能带 \r / ANSI 控制字符: 原样塞进 QPlainTextEdit 会在
        # 同一行反复覆盖, 看起来像文字互相遮挡。这里按窗口宽度换行并关掉
        # 横向滚动, 长行不撑出可视区。
        self.log_view.setLineWrapMode(QTextEdit.WidgetWidth)
        self.log_view.setWordWrapMode(
            QTextOption.WrapAtWordBoundaryOrAnywhere)
        self.log_view.setHorizontalScrollBarPolicy(
            Qt.ScrollBarAlwaysOff)
        self.log_view.setStyleSheet(
            "QTextEdit{font-family:Consolas,'Microsoft YaHei';font-size:11px;"
            "color:#475569;background:#f8fafc;border:1px solid #e4e8ee;"
            "border-radius:4px;padding:4px;}")
        root.addWidget(self.log_view, 1)

        if device is not None and hasattr(device, "connectionChanged"):
            device.connectionChanged.connect(self._on_connection_changed)
        self._on_connection_changed(
            bool(getattr(device, "connected", False)))

    # ── 状态 ──
    @staticmethod
    def _clean_log_text(text):
        """去掉设备日志里的 ANSI/回车等控制字符, 防止同一行覆盖遮挡."""
        s = str(text or "")
        s = re.sub(r"\x1b\[[0-9;?]*[ -/]*[@-~]", "", s)   # ANSI 颜色/光标
        s = s.replace("\r", "")
        # 其余 C0 控制字符(退格/响铃/垂直制表等)全部去掉, 只保留换行/制表
        s = "".join(ch for ch in s
                    if ch in ("\n", "\t") or ord(ch) >= 32)
        return s

    def _append(self, text):
        stamp = time.strftime("%H:%M:%S")
        clean = self._clean_log_text(text)
        # 一行一行 append: 避免多行字符串/控制字符在 QPlainTextEdit 里
        # 被当成同一行反复覆盖
        for line in clean.splitlines():
            if not line.strip():
                continue          # 不输出纯空白行(第一行曾出现空日志)
            self.log_view.append(html.escape("[%s] %s" % (stamp, line)))

    def _append_rich(self, body_html):
        """追加一行带颜色的日志(与灯显语音测试页一致, 用户 2026-12-09).

        body_html 必须是已经转义好的 HTML（如 faults.highlight_log_line 的输出）。
        """
        stamp = time.strftime("%H:%M:%S")
        self.log_view.append(
            '<span style="color:#94a3b8">[%s]</span> %s'
            % (stamp, body_html))

    def _on_connection_changed(self, connected, _label=""):
        # ★ 测试结束设备会重启 app, 连接短暂可用不代表设备已就绪;
        #   只有后台探测确认后才放开「模拟触发」(用户 2026-12-09)
        connected = bool(connected)
        if not connected:
            self._device_ready = False
        elif not self._was_connected:
            self._device_ready = False
            self._start_ready_probe()
        self._was_connected = connected
        self._refresh_buttons()
        self._refresh_state()

    def _start_ready_probe(self):
        """后台探测设备就绪; 已在探测/正在测试/页面不可见时不重复开."""
        if (self._ready_worker is not None or self.worker is not None
                or not self.isVisible()):
            return
        svc = getattr(self.device, "service", None) if self.device else None
        ip = str(getattr(self.device, "connected_ip", "") or "")
        if svc is None or not ip:
            return
        rw = _ReadyWorker(ip, svc, parent=self)
        self._ready_worker = rw
        rw.result.connect(self._on_probe_done)
        rw.finished.connect(self._on_probe_finished)
        rw.start()

    def _on_probe_done(self, ok, reason):
        self._device_ready = bool(ok)
        if not ok and self._was_connected:
            log.info("[模拟真实故障] 设备未就绪: %s", reason)
            QTimer.singleShot(5000, self._start_ready_probe)
        self._refresh_buttons()

    def _on_probe_finished(self):
        self._ready_worker = None
        self._refresh_buttons()

    def _refresh_buttons(self):
        connected = bool(getattr(self.device, "connected", False))
        busy = self.worker is not None
        ready = bool(self._device_ready) and self._ready_worker is None
        self.start_btn.setEnabled(connected and not busy and ready)
        # 测试中即使连接闪断也要能点停止, 否则没有机会触发恢复流程
        self.stop_btn.setEnabled(busy and not self._stopping)

    def _refresh_state(self):
        if self._stopping:
            return
        svc = getattr(self.device, "service", None) if self.device else None
        if svc is None:
            self.state_label.setText("未连接设备")
            return
        try:
            ok = (svc.latest() or {}).get("ok") or {}
            temp = ok.get("/BatteryBattery/BatteryTemp")
            status = ok.get("/CleanTask/CleanAppStatus")
            parts = []
            if temp is not None:
                parts.append("电池温度 %s°C" % temp)
            if status is not None:
                parts.append("状态 %s" % status_label(status))
            self.state_label.setText(" | ".join(parts) or "已连接（等待参数）")
        except Exception as e:
            self.state_label.setText("读取状态失败: %s" % e)

    # ── 运行 ──
    def _group(self):
        gid = str(self.scenario_combo.currentData() or "")
        return battery_sim.group_by_id(gid)

    def _clamp_target(self):
        """输入超出范围时自动夹到 -40 / 80(用户 2026-12-09)."""
        value = self.target_spin.value()
        clamped = max(-40, min(80, value))
        if clamped != value:
            self.target_spin.setValue(clamped)

    def _on_scenario_changed(self, *_):
        group = self._group()
        self.temp_host.setVisible(bool(group))
        # 电池温度/状态只在选中充放电保护场景时显示(用户 2026-12-10)
        state_label = getattr(self, "state_label", None)
        if state_label is not None:
            state_label.setVisible(bool(group))
        if not group:
            return
        self.target_spin.setValue(80)
        if state_label is not None:
            self._refresh_state()

    def start(self):
        if self.worker is not None:
            return
        rw = self._recover_worker
        if rw is not None and rw.isRunning():
            self.step_label.setText("正在检查上次模拟状态，请稍后…")
            return
        if not getattr(self.device, "connected", False):
            QMessageBox.warning(self, "未连接", "请先连接扫地机")
            return
        group = self._group()
        if not group:
            self.step_label.setText("请先选择场景")
            return
        self._clamp_target()   # 直接点按钮时也保证目标温度在 -40~80 内
        # 只设一个目标温度; 充电/放电各包含高低两种事件, 由设备实际上报决定
        subcases = battery_sim.group_cases(group)
        cases = [dict(group,
                      event=(subcases[0]["event"] if subcases else ""),
                      events=[c["event"] for c in subcases],
                      requires_dock=bool(subcases and
                                         subcases[0].get("requires_dock")),
                      target_temp=int(self.target_spin.value()))]
        ip = str(getattr(self.device, "connected_ip", "") or "")
        if not ip:
            QMessageBox.warning(self, "未连接", "找不到设备 IP")
            return
        self.log_view.clear()
        self.result_label.setText("")
        self._stopping = False
        self.start_btn.setEnabled(False)
        self.stop_btn.setEnabled(True)
        self.step_label.setText("准备中…")
        # ★ 不能在 worker 线程里直接调 _append 操作 QTextEdit(用户 2026-12-09):
        #   跨线程更新 Qt 控件会造成界面卡死/堆损坏闪退。sim 的日志也走信号,
        #   由主线程排队执行 _append。
        sim = battery_sim.BatterySim(ip)
        self.worker = _SimWorker(self.device, cases, sim,
                                 hold_s=int(self.hold_spin.value()), parent=self)
        sim.set_log_fn(self.worker.log_line.emit)
        self.worker.log_line.connect(self._append)
        self.worker.finished_run.connect(self._on_done)  # ok, reason, result
        self.worker.finished.connect(self._on_finished)
        self.worker.start()
        self.runningChanged.emit(True)

    def stop(self):
        if self.worker is None:
            return
        # ★ 停止后会进入恢复流程(carrier/app 重启), 期间不要再轮询设备状态:
        #   设备暂时不可达时同步读取会让界面卡住/显示无响应(用户 2026-12-09)
        self._stopping = True
        self._timer.stop()
        self.step_label.setText("正在停止并恢复…")
        self.worker.stop()
        self.stop_btn.setEnabled(False)

    def _on_done(self, ok, reason, res=None):
        from core.apos import faults
        res = res or {}
        results = res.get("results") or [res]
        summary = []
        printed_reason = False
        for item in results:
            actual = item.get("actual") or {}
            expected = item.get("expected") or {}
            event = str(item.get("event") or "")
            # ★ 结果要写具体触发的事件中文名, 不能只写场景组名(用户 2026-12-09)
            event_cn = (faults.event_name(
                event, {event: expected} if expected else {})
                if event else "")
            label = event_cn or str(item.get("label") or event)
            fired = bool(actual.get("matched") or actual.get("beep")
                         or actual.get("led") or actual.get("code"))
            if event_cn and not fired:
                label = "%s（未触发）" % event_cn
            beep = actual.get("beep") or "未捕获"
            led_text = faults.led_display(
                actual.get("led") or {},
                {event: expected} if expected else {})
            led_text = led_text or "未捕获"
            code = actual.get("code") or "—"
            line = ("%s：语音 %s · 灯显 %s · 故障码 %s"
                    % (label, beep, led_text, code))
            self._append(line)
            summary.append(("✅ " if item.get("ok") else "❌ ") + line)
            evidence = actual.get("evidence") or []
            for raw in evidence[-12:]:
                clean = self._clean_log_text(str(raw))
                if not clean.strip():
                    continue
                # ★ 和灯显语音测试页一样给事件名/语音序号/灯显/故障码加颜色
                self._append_rich(faults.highlight_log_line(clean))
            if not evidence:
                self._append("（日志中未找到该事件对应的语音/灯显/故障码）")
            if not item.get("ok"):
                # 只显示实际结果; 旧版本 reason 里的"期望 xxx"不再展示
                why = str(item.get("reason") or "")
                if not why or "期望" in why:
                    why = battery_sim.actual_summary(
                        actual, event, expected)
                self._append("失败原因：" + why)
                printed_reason = True
        self.result_label.setStyleSheet(
            "color:%s;font-size:13px;font-weight:600;"
            % ("#16a34a" if ok else "#dc2626"))
        self.result_label.setText("  |  ".join(summary))
        if not ok and not printed_reason:
            why = str(reason or "")
            if not why or "期望" in why:
                why = "未捕获到语音/灯显/故障码"
            self._append("失败原因：" + why)
        self.step_label.setText("已恢复" if ok else "已尝试恢复，请确认设备温度正常")

    def _on_finished(self):
        self.worker = None
        self._stopping = False
        # 测试结束会重启机器人 app: 重新探测, 就绪前「模拟触发」保持置灰
        self._device_ready = False
        if self.isVisible():
            self._timer.start()
        self._start_ready_probe()
        self._refresh_buttons()
        self.runningChanged.emit(False)

    def is_running(self):
        return self.worker is not None and self.worker.isRunning()

    def showEvent(self, ev):
        super().showEvent(ev)
        self._refresh_state()
        self._timer.start()
        if getattr(self.device, "connected", False):
            self._start_ready_probe()   # 就绪前「模拟触发」保持置灰
        # 上次异常退出可能留下模拟状态: 连接后进页面自动恢复
        if (getattr(self.device, "connected", False)
                and not self.is_running()):
            QTimer.singleShot(100, self._start_recover)

    def hideEvent(self, ev):
        self._timer.stop()
        super().hideEvent(ev)

    def _start_recover(self):
        if self.is_running() or not getattr(self.device, "connected", False):
            return
        if self._recover_worker is not None and self._recover_worker.isRunning():
            return
        ip = str(getattr(self.device, "connected_ip", "") or "")
        if not ip:
            return
        self._recover_worker = _RecoverWorker(ip, self)
        self._recover_worker.log_line.connect(self._append)
        self._recover_worker.done.connect(self._on_recovered)
        self._recover_worker.finished.connect(
            lambda: setattr(self, "_recover_worker", None))
        self._recover_worker.start()

    def _on_recovered(self, recovered):
        if recovered:
            self.result_label.setText("已恢复上次未完成的模拟状态")

    def shutdown(self):
        # ★ 关窗时必须等后台线程真正退出: 恢复流程最长几十秒(重启 carrier/app),
        #   固定等 8 秒后窗口析构会销毁仍在运行的 QThread → qFatal 闪退。
        from gui.qthread_safe import detach_running_thread
        if self.worker is not None:
            self.worker.stop()
            # 3 秒内没退出(卡在 adb/网络)就脱管, 避免关窗长卡
            detach_running_thread(self.worker, 3000)
        for attr in ("_ready_worker", "_recover_worker"):
            t = getattr(self, attr, None)
            if t is not None and t.isRunning():
                stop = getattr(t, "stop", None)
                if callable(stop):
                    try:
                        stop()
                    except Exception:
                        pass
                detach_running_thread(t, 3000)

