# -*- coding: utf-8 -*-
"""发版成功后给钉钉群机器人发版本变更通知.

用户 2026-12-04:
  · 内容 = 工具名称 + 版本号 + 简要变更;
  · 只在正式发布(非 dry-run)成功后发送, 通知失败不能影响发版.

凭据只从环境变量读取, 不落盘、不打印:
  DINGTALK_WEBHOOK  自定义机器人的 Webhook 地址
  DINGTALK_SECRET   安全设置选「加签」时的密钥(可选; 没有则按关键词方式)
"""
import argparse
import base64
import hashlib
import hmac
import json
import os
import re
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib import parse, request

# ★ 以 `python tools/notify_release.py` 直接运行时, sys.path[0] 是 tools/ 而不是
#   仓库根 → `import core` 会失败(2026-12-09 发版实测钉钉通知因此没发出去)。
ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from core.console import force_utf8_stdout  # noqa: E402

TOOL_NAME = "AP自动化测试平台"
CST = timezone(timedelta(hours=8))

_HEADING_RE = re.compile(r"^#{1,6}\s*")
_TOKEN_RE = re.compile(r"(access_token=)[^&]+")


def load_version_info(path):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f) or {}
    except Exception:
        return {}


def changelog_section(path, version):
    """从 CHANGELOG.md 取 `## [version]` 到下一个 `## ` 之间的正文."""
    try:
        text = Path(path).read_text(encoding="utf-8")
    except Exception:
        return ""
    pat = re.compile(r"^##\s*\[%s\][^\n]*\n(.*?)(?=^##\s|\Z)"
                     % re.escape(str(version)), re.S | re.M)
    m = pat.search(text)
    return (m.group(1).strip() if m else "")


def brief_notes(notes, max_lines=6, max_chars=600):
    """压缩变更说明: 去 markdown 标题符号, 限制行数/字数."""
    lines = []
    for raw in str(notes or "").splitlines():
        line = raw.strip()
        if not line:
            continue
        # 标记了 dingtalk-skip 的条目只写进 GitHub 发布说明, 不进钉钉摘要
        if "dingtalk-skip" in line or "不发钉钉" in line:
            continue
        m = _HEADING_RE.match(line)
        if m:
            line = "**%s**" % line[m.end():].strip()
        if not line or line == "****":
            continue
        lines.append(line)
        if len(lines) >= max(1, int(max_lines)):
            break
    out = "\n".join(lines)
    if len(out) > int(max_chars):
        out = out[:int(max_chars)].rstrip() + "…"
    return out


def build_markdown(version, notes, download_url="", now=None):
    ts = (now or datetime.now(CST)).strftime("%Y-%m-%d %H:%M")
    parts = [
        "### %s v%s 发布" % (TOOL_NAME, version),
        "**版本号**：%s" % version,
        "**发布时间**：%s（北京时间）" % ts,
        "",
        "**变更内容**",
        notes or "- （无变更说明）",
    ]
    if download_url:
        parts.extend(["", "[下载 v%s](%s)" % (version, download_url)])
    return "\n".join(parts)


def sign_url(webhook, secret, timestamp=None):
    """钉钉加签: base64(HMAC-SHA256(secret, f"{ts}\\n{secret}"))."""
    if not secret:
        return webhook
    ts = str(int(timestamp if timestamp is not None else time.time() * 1000))
    string_to_sign = "%s\n%s" % (ts, secret)
    digest = hmac.new(secret.encode("utf-8"),
                      string_to_sign.encode("utf-8"),
                      hashlib.sha256).digest()
    sign = base64.b64encode(digest).decode("ascii")
    sep = "&" if "?" in webhook else "?"
    return "%s%stimestamp=%s&sign=%s" % (
        webhook, sep, ts, parse.quote(sign, safe=""))


def redact_url(url):
    """日志脱敏: access_token / sign 不打印."""
    url = _TOKEN_RE.sub(r"\1***", str(url or ""))
    url = re.sub(r"([?&]sign=)[^&]+", r"\1***", url)
    return url


def post_json(url, payload, timeout=10):
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = request.Request(
        url, data=data, method="POST",
        headers={"Content-Type": "application/json; charset=utf-8"})
    with request.urlopen(req, timeout=timeout) as resp:
        body = resp.read().decode("utf-8", "replace")
    return json.loads(body) if body else {}


def main(argv=None):
    force_utf8_stdout()      # CI(cp1252) 下打印中文不能崩
    ap = argparse.ArgumentParser()
    ap.add_argument("--version", required=True)
    ap.add_argument("--version-json", default=str(ROOT / "version.json"))
    ap.add_argument("--changelog", default=str(ROOT / "CHANGELOG.md"))
    ap.add_argument("--webhook", default=os.environ.get("DINGTALK_WEBHOOK", ""))
    ap.add_argument("--secret", default=os.environ.get("DINGTALK_SECRET", ""))
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--max-lines", type=int, default=6)
    ap.add_argument("--max-chars", type=int, default=600)
    args = ap.parse_args(argv)

    info = load_version_info(args.version_json)
    notes = info.get("release_notes") or changelog_section(
        args.changelog, args.version)
    notes = brief_notes(notes, args.max_lines, args.max_chars)
    download_url = info.get("download_url") or ""
    if info.get("version") and str(info.get("version")) != str(args.version):
        print("[通知] version.json 版本 %s 与发布版本 %s 不一致, 用 CHANGELOG 内容"
              % (info.get("version"), args.version))
        notes = brief_notes(changelog_section(args.changelog, args.version),
                            args.max_lines, args.max_chars)

    text = build_markdown(args.version, notes, download_url)
    payload = {"msgtype": "markdown",
               "markdown": {"title": "%s v%s 发布" % (TOOL_NAME, args.version),
                            "text": text}}
    if args.dry_run:
        print(json.dumps(payload, ensure_ascii=False, indent=1))
        return 0
    if not args.webhook:
        print("[通知] 未配置 DINGTALK_WEBHOOK, 跳过")
        return 0

    url = sign_url(args.webhook, args.secret)
    try:
        resp = post_json(url, payload)
    except Exception as e:
        print("[通知] 发送失败: %s (%s)" % (e, redact_url(url)))
        return 1
    if int(resp.get("errcode", 0) or 0) != 0:
        print("[通知] 钉钉返回错误: %s" % resp)
        return 1
    print("[通知] 已发送: %s v%s" % (TOOL_NAME, args.version))
    return 0


if __name__ == "__main__":
    sys.exit(main())
