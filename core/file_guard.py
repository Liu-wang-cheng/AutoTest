# -*- coding: utf-8 -*-
"""企业透明加密文件检测（天锐绿盾 %TSD-Header-###%）。

公司内网的文件可能被 DLP 透明加密：在装了加密客户端且进程在信任
清单里的机器上读到明文，其它进程/没装客户端的机器读到的是带
``%TSD-Header-###%`` 头的密文。openpyxl/python-docx 直接解析这种
文件只会抛出 ``BadZipFile: File is not a zip file`` 之类难以理解的
错误，这里统一翻译成一句能直接定位问题的提示。
"""
import os

ENCRYPTED_HEADER = b"%TSD-Header"


class EncryptedFileError(ValueError):
    """文件是企业透明加密密文，当前进程无法解析。"""


def is_encrypted_file(path):
    """文件头是否为 %TSD-Header 透明加密头；读不到文件时返回 False。"""
    try:
        with open(path, "rb") as f:
            return f.read(len(ENCRYPTED_HEADER)).startswith(ENCRYPTED_HEADER)
    except OSError:
        return False


def check_file_readable(path, what="文件"):
    """检测透明加密密文；命中时抛 EncryptedFileError 并给出处置建议。"""
    if is_encrypted_file(path):
        name = os.path.basename(str(path or "")) or str(path)
        raise EncryptedFileError(
            f"{name} 是企业透明加密文件（%TSD-Header-###%），当前进程读到"
            f"的是密文，{what}无法解析。请先用授权进程/加密客户端解密，"
            f"或换用未加密的明文副本后重试。")
    return True
