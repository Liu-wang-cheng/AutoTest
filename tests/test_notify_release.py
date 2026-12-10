# -*- coding: utf-8 -*-
"""钉钉发版通知: 内容组装/加签/脱敏/CLI dry-run."""
import base64
import hashlib
import hmac
from urllib import parse

from tools import notify_release as nr


def test_brief_notes_strips_headings_and_limits_lines():
    notes = "### 新增\n\n- A\n### 修复\n- B\n- C\n- D"
    out = nr.brief_notes(notes, max_lines=3, max_chars=200)
    assert "###" not in out
    assert out.splitlines() == ["**新增**", "- A", "**修复**"]
    assert "B" not in out


def test_brief_notes_skips_dingtalk_skip_lines():
    notes = chr(10).join([
        "- A",
        "- 登录界面改版 <!-- dingtalk-skip -->",
        "- B（不发钉钉）",
        "- C",
    ])
    out = nr.brief_notes(notes, max_lines=10)
    assert "A" in out and "B" not in out and "C" in out
    assert "登录界面" not in out


def test_brief_notes_truncates_long_text():
    out = nr.brief_notes("- " + "x" * 1000, max_lines=1, max_chars=20)
    assert len(out) <= 21 and out.endswith("…")


def test_build_markdown_contains_tool_version_notes_and_link():
    text = nr.build_markdown("2.0.57", "- 修复 A", "https://x/y.zip")
    assert "AP自动化测试平台 v2.0.57 发布" in text
    assert "**版本号**：2.0.57" in text
    assert "- 修复 A" in text
    assert "[下载 v2.0.57](https://x/y.zip)" in text


def test_sign_url_matches_dingtalk_formula():
    secret = "SEC-test"
    ts = 1700000000000
    url = nr.sign_url("https://oapi.dingtalk.com/robot/send?access_token=abc",
                      secret, timestamp=ts)
    q = parse.parse_qs(parse.urlparse(url).query)
    assert q["timestamp"] == [str(ts)]
    expected = base64.b64encode(
        hmac.new(secret.encode(), ("%s\n%s" % (ts, secret)).encode(),
                 hashlib.sha256).digest()).decode()
    assert q["sign"] == [expected]


def test_sign_url_without_secret_unchanged():
    url = "https://oapi.dingtalk.com/robot/send?access_token=abc"
    assert nr.sign_url(url, "") == url


def test_redact_url_hides_token_and_sign():
    url = ("https://oapi.dingtalk.com/robot/send?access_token=secret123"
           "&timestamp=1&sign=XYZ")
    out = nr.redact_url(url)
    assert "secret123" not in out and "XYZ" not in out
    assert "access_token=***" in out


def test_changelog_section(tmp_path):
    p = tmp_path / "CHANGELOG.md"
    p.write_text("# 履历\n\n## [2.0.57] - 2026-12-04\n\n- 甲\n- 乙\n\n"
                 "## [2.0.56] - 2026-12-03\n\n- 丙\n", encoding="utf-8")
    assert nr.changelog_section(str(p), "2.0.57").strip() == "- 甲\n- 乙"
    assert nr.changelog_section(str(p), "9.9.9") == ""


def test_cli_dry_run_prints_payload(capsys):
    assert nr.main(["--version", "2.0.57", "--dry-run",
                    "--version-json", "version.json"]) == 0
    out = capsys.readouterr().out
    assert '"msgtype": "markdown"' in out
    assert "AP自动化测试平台 v2.0.57 发布" in out


def test_cli_skips_without_webhook(monkeypatch, capsys):
    monkeypatch.delenv("DINGTALK_WEBHOOK", raising=False)
    assert nr.main(["--version", "2.0.57", "--webhook", ""]) == 0
    assert "跳过" in capsys.readouterr().out


def test_cli_sends_signed_payload(monkeypatch):
    seen = {}

    def fake_post(url, payload, timeout=10):
        seen["url"] = url
        seen["payload"] = payload
        return {"errcode": 0, "errmsg": "ok"}

    monkeypatch.setattr(nr, "post_json", fake_post)
    monkeypatch.delenv("DINGTALK_WEBHOOK", raising=False)
    assert nr.main(["--version", "2.0.57",
                    "--webhook", "https://oapi.dingtalk.com/robot/send?access_token=a",
                    "--secret", "SEC"]) == 0
    assert "timestamp=" in seen["url"] and "sign=" in seen["url"]
    assert seen["payload"]["msgtype"] == "markdown"
    assert "AP自动化测试平台 v2.0.57" in seen["payload"]["markdown"]["text"]


def test_script_runs_when_invoked_as_file():
    """★ 2026-12-09 发版实测: `python tools/notify_release.py` 时 sys.path[0]
    是 tools/, `import core` 失败 → 钉钉通知没发出去。脚本必须自己补仓库根."""
    import subprocess
    import sys
    from pathlib import Path

    root = Path(__file__).resolve().parent.parent
    r = subprocess.run(
        [sys.executable, "tools/notify_release.py",
         "--version", "2.0.57", "--dry-run",
         "--version-json", "version.json"],
        cwd=root, capture_output=True, text=True,
        encoding="utf-8", errors="replace", timeout=60)
    assert r.returncode == 0, r.stderr
    assert "AP自动化测试平台 v2.0.57" in (r.stdout or "")
