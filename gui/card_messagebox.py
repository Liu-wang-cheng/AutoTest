# -*- coding: utf-8 -*-
"""QMessageBox 的卡片式兼容层(用户 2026-12-10: 所有弹窗统一无边框卡片).

用法与原 QMessageBox 完全一致:
    from gui.card_messagebox import QMessageBox
    if QMessageBox.question(self, "标题", "内容",
                            QMessageBox.Yes | QMessageBox.No,
                            QMessageBox.No) == QMessageBox.Yes:
        ...
也兼容少量实例用法(addButton/clickedButton/exec)。

★ 新代码优先直接用 gui.card_dialog.card_message; 这个类只是为了让历史代码
  能用最小改动切换到卡片风格。
"""
from PySide6.QtWidgets import QMessageBox as _QtMessageBox

from gui.card_dialog import card_message

StandardButton = _QtMessageBox.StandardButton
ButtonRole = _QtMessageBox.ButtonRole
Icon = _QtMessageBox.Icon

_BUTTON_LABELS = (
    (StandardButton.Yes, "是"),
    (StandardButton.No, "否"),
    (StandardButton.Ok, "确定"),
    (StandardButton.Cancel, "取消"),
)


def _labels_for(buttons):
    """按调用方给的 StandardButton 组合生成按钮文案; 未指定时默认"确定"."""
    if buttons is None:
        return [(StandardButton.Ok, "确定")]
    out = []
    for flag, text in _BUTTON_LABELS:
        if buttons & flag:
            out.append((flag, text))
    if not out:
        return [(StandardButton.Ok, "确定")]
    return out


def _question_impl(parent, title, text, buttons=None, defaultButton=None):
    """question 的实际实现(测试可以绕过 conftest 的统一 mock 来验证语义)."""
    # 与原 QMessageBox.question 默认值保持一致: 不传 buttons = Yes|No
    if buttons is None:
        buttons = StandardButton.Yes | StandardButton.No
    labels = _labels_for(buttons)
    names = [t for _f, t in labels]
    default = 0
    if defaultButton is not None:
        for i, (flag, _t) in enumerate(labels):
            if defaultButton & flag:
                default = i
                break
    picked = card_message(parent, title, text, names, default=default,
                          title=title)
    for (flag, name) in labels:
        if picked == name:
            return flag
    return StandardButton.NoButton


def _message_impl(parent, title, text, buttons=None, defaultButton=None):
    # 有些历史代码用 warning 承载 Yes/No 确认(如危险事件触发), 要保留返回值
    if buttons is not None and (buttons & StandardButton.Yes):
        return _question_impl(parent, title, text, buttons, defaultButton)
    card_message(parent, title, text, ["确定"], default=0, title=title)
    return StandardButton.Ok


class _Button:
    """实例用法 addButton() 返回的按钮句柄."""

    def __init__(self, text, role):
        self.text = text
        self.role = role


class QMessageBox:
    """静态方法/实例方法都可用的卡片式消息框."""

    Yes = StandardButton.Yes
    No = StandardButton.No
    Ok = StandardButton.Ok
    Cancel = StandardButton.Cancel
    NoButton = StandardButton.NoButton
    Warning = Icon.Warning
    Information = Icon.Information
    Critical = Icon.Critical
    Question = Icon.Question
    AcceptRole = ButtonRole.AcceptRole
    RejectRole = ButtonRole.RejectRole

    def __init__(self, parent=None):
        self._parent = parent
        self._title = ""
        self._text = ""
        self._info = ""
        self._buttons = []
        self._default = None
        self._clicked = None

    # ── 实例用法 ──
    def setWindowTitle(self, text):
        self._title = str(text or "")

    def setText(self, text):
        self._text = str(text or "")

    def setInformativeText(self, text):
        self._info = str(text or "")

    def setIcon(self, _icon):
        pass

    def addButton(self, text, role=ButtonRole.AcceptRole):
        btn = _Button(str(text), role)
        self._buttons.append(btn)
        return btn

    def setDefaultButton(self, button):
        self._default = button

    def exec(self):
        labels = [b.text for b in self._buttons] or ["确定"]
        body = "\n\n".join(x for x in (self._text, self._info) if x)
        picked = card_message(self._parent, self._title or "提示", body,
                              labels, default=0, title=self._title)
        for b in self._buttons:
            if b.text == picked:
                self._clicked = b
                break
        return 0

    def clickedButton(self):
        return self._clicked

    # ── 静态用法 ──
    @staticmethod
    def question(parent, title, text, buttons=None, defaultButton=None,
                 **_kwargs):
        return _question_impl(parent, title, text, buttons, defaultButton)

    @staticmethod
    def warning(parent, title, text, buttons=None, defaultButton=None,
                **_kwargs):
        return _message_impl(parent, title, text, buttons, defaultButton)

    information = warning
    critical = warning
    about = warning
