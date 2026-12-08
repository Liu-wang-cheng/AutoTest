# -*- coding: utf-8 -*-
"""企业透明加密文件（%TSD-Header-###%）检测与提示。"""
import pytest

from core import file_guard
from core.apos import ai_prd, hs4_config

TSD = b"%TSD-Header-###%\x00\x00\x00\x00"


def test_is_encrypted_file(tmp_path):
    enc = tmp_path / "enc.xlsx"
    enc.write_bytes(TSD + b"rest")
    assert file_guard.is_encrypted_file(str(enc))
    plain = tmp_path / "plain.xlsx"
    plain.write_bytes(b"PK\x03\x04")
    assert not file_guard.is_encrypted_file(str(plain))
    assert not file_guard.is_encrypted_file(str(tmp_path / "missing.xlsx"))


def test_check_file_readable_message(tmp_path):
    p = tmp_path / "LG新语音包1.xlsx"
    p.write_bytes(TSD)
    with pytest.raises(file_guard.EncryptedFileError) as ei:
        file_guard.check_file_readable(str(p), "PRD")
    msg = str(ei.value)
    assert "企业透明加密" in msg
    assert "TSD-Header" in msg
    assert "LG新语音包1.xlsx" in msg


def test_extract_text_rejects_encrypted(tmp_path):
    p = tmp_path / "prd.xlsx"
    p.write_bytes(TSD + b"x" * 100)
    with pytest.raises(file_guard.EncryptedFileError):
        ai_prd.extract_text(str(p))


def test_voice_catalog_rejects_encrypted(tmp_path):
    p = tmp_path / "prd.xlsx"
    p.write_bytes(TSD)
    with pytest.raises(file_guard.EncryptedFileError):
        ai_prd.extract_voice_catalog(str(p))


def test_hs4_load_project_rejects_encrypted(tmp_path):
    p = tmp_path / "cfg.xlsx"
    p.write_bytes(TSD)
    with pytest.raises(file_guard.EncryptedFileError):
        hs4_config.load_project(str(p))
