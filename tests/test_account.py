# -*- coding: utf-8 -*-
"""AP 同款账号登录: 接口解析 / 本机密码加密(不访问网络)."""
import json

from core import account


class _Resp:
    def __init__(self, payload):
        self._data = json.dumps(payload).encode("utf-8")

    def read(self):
        return self._data

    def __enter__(self):
        return self

    def __exit__(self, *_a):
        return False


def test_login_success_parses_nested_data(monkeypatch):
    payload = {"code": 0, "msg": "success", "data": {
        "username": "Test01", "company": "乐动机器人",
        "token": "tok-123",
        "permissions": {"permission__name": "调试工具-管理员权限",
                        "permission__description": "0",
                        "permission_list": []}}}
    monkeypatch.setattr(account.request, "urlopen",
                        lambda *_a, **_k: _Resp(payload))
    res = account.login("Test01", "ld123456")
    assert res["ok"] is True and res["code"] == 0
    assert res["token"] == "tok-123"
    assert res["company"] == "乐动机器人"
    assert res["level"] == "0"
    assert json.loads(res["permissions"]) == []


def test_login_failure_returns_message(monkeypatch):
    payload = {"code": 1, "msg": "账号或密码错误", "data": {}}
    monkeypatch.setattr(account.request, "urlopen",
                        lambda *_a, **_k: _Resp(payload))
    res = account.login("x", "y")
    assert res["ok"] is False
    assert "账号或密码错误" in res["message"]


def test_login_4xx_is_credential_error(monkeypatch):
    from urllib import error as urlerror

    def boom(*_a, **_k):
        raise urlerror.HTTPError(account.LOGIN_URL, 404, "Not Found", {}, None)

    monkeypatch.setattr(account.request, "urlopen", boom)
    res = account.login("Test01", "wrong")
    assert res["ok"] is False
    assert "账号或密码错误" in res["message"]


def test_login_network_error_message(monkeypatch):
    from urllib import error as urlerror
    monkeypatch.setattr(account.request, "urlopen",
                        lambda *_a, **_k: (_ for _ in ()).throw(
                            urlerror.URLError("down")))
    res = account.login("Test01", "x")
    assert res["ok"] is False
    assert "无法连接登录服务器" in res["message"]


def test_login_empty_credentials():
    res = account.login("", "")
    assert res["ok"] is False and "请输入" in res["message"]


def test_password_dpapi_roundtrip():
    enc = account.protect_text("ld123456")
    assert enc and "ld123456" not in enc
    assert account.unprotect_text(enc) == "ld123456"
