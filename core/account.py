# -*- coding: utf-8 -*-
"""AP 上位机同款账号登录(只做身份验证, 不做权限限制).

接口(AP 反编译确认):
  POST http://rt.ldrobot.com:9099/debugger/login/
  {"username": ..., "password": ...}
  code==0 成功, data_token/company/level/permissions/projects 随响应返回.

凭据只在本机保存: 密码用 Windows DPAPI 加密, token 明文放 QSettings
(与 AP 的离线 token 语义一致; 仅内部工具, 不做功能权限门禁).
"""
import base64
import ctypes
import json
import os
from ctypes import wintypes
from urllib import error as urlerror
from urllib import request

LOGIN_URL = "http://rt.ldrobot.com:9099/debugger/login/"
UA = "AutoTest-Login"


def login(username, password, timeout=10):
    """调用 AP 登录接口; 返回 dict(ok/code/token/company/level/...)."""
    username = str(username or "").strip()
    password = str(password or "")
    out = {"ok": False, "code": None, "message": "", "token": "",
           "company": "", "level": "", "permissions": "", "projects": "",
           "raw": {}}
    if not username or not password:
        out["message"] = "请输入账号和密码"
        return out
    data = json.dumps({"username": username, "password": password},
                      ensure_ascii=False).encode("utf-8")
    req = request.Request(
        LOGIN_URL, data=data, method="POST",
        headers={"Content-Type": "application/json",
                 "User-Agent": UA})
    try:
        with request.urlopen(req, timeout=timeout) as resp:
            body = resp.read().decode("utf-8", "replace")
        payload = json.loads(body) if body else {}
    except urlerror.HTTPError as e:
        # AP 同款: 账号/密码错误时服务端返回 4xx(实测 404), 不要显示成"服务器异常"
        if 400 <= int(e.code) < 500:
            out["message"] = "账号或密码错误，请检查后重试"
        else:
            out["message"] = "登录服务器异常（HTTP %s），请稍后重试" % e.code
        return out
    except (urlerror.URLError, TimeoutError, OSError):
        out["message"] = "无法连接登录服务器，请检查网络后重试"
        return out
    except ValueError:
        out["message"] = "登录接口返回格式异常，请稍后重试"
        return out
    if not isinstance(payload, dict):
        out["message"] = "登录接口返回格式异常"
        return out
    out["raw"] = payload
    try:
        out["code"] = int(payload.get("code"))
    except (TypeError, ValueError):
        out["code"] = None
    data = payload.get("data")
    if not isinstance(data, dict):
        data = {}
    perms = data.get("permissions")
    if not isinstance(perms, dict):
        perms = {}
    out.update(
        token=str(data.get("token") or payload.get("data_token") or ""),
        company=str(data.get("company") or payload.get("data_company") or ""),
        level=str(perms.get("permission__description")
                  or payload.get("data_permissions_permission__description")
                  or ""),
        permissions=json.dumps(perms.get("permission_list") or [],
                               ensure_ascii=False),
        projects=json.dumps(data.get("projects") or [],
                            ensure_ascii=False))
    out["ok"] = out["code"] == 0 and bool(out["token"])
    if out["code"] == 0 and not out["token"]:
        out["message"] = "登录响应缺少令牌，请稍后重试"
    elif not out["ok"]:
        msg = str(payload.get("msg") or payload.get("message") or "").strip()
        if not msg or msg.lower() == "success":
            msg = "账号或密码错误，请检查后重试"
        out["message"] = msg
    return out


# ── Windows DPAPI: 本机加密保存密码 ──
class _DATA_BLOB(ctypes.Structure):
    _fields_ = [("cbData", wintypes.DWORD),
                ("pbData", ctypes.POINTER(ctypes.c_char))]


def _blob(data):
    buf = ctypes.create_string_buffer(data, len(data))
    return _DATA_BLOB(len(data), ctypes.cast(buf, ctypes.POINTER(ctypes.c_char)))


def _blob_bytes(blob):
    return ctypes.string_at(blob.pbData, blob.cbData)


def _crypt(data, protect):
    if os.name != "nt":
        return base64.b64encode(data).decode("ascii") if protect else \
            base64.b64decode(data)
    if not protect:
        data = base64.b64decode(str(data or ""))
    crypt32 = ctypes.windll.crypt32
    kernel32 = ctypes.windll.kernel32
    func = crypt32.CryptProtectData if protect else crypt32.CryptUnprotectData
    in_blob = _blob(data)
    out_blob = _DATA_BLOB()
    ok = func(ctypes.byref(in_blob), None, None, None, None,
              0, ctypes.byref(out_blob))
    if not ok:
        raise OSError("DPAPI 调用失败")
    try:
        result = _blob_bytes(out_blob)
    finally:
        kernel32.LocalFree(out_blob.pbData)
    if protect:
        return base64.b64encode(result).decode("ascii")
    return result


def protect_text(text):
    return _crypt(str(text or "").encode("utf-8"), True)


def unprotect_text(text):
    try:
        return _crypt(str(text or ""), False).decode("utf-8", "replace")
    except Exception:
        return ""
