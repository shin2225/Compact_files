# SPDX-License-Identifier: MIT
# Copyright (c) 2026 shin2225
"""ファイル本文以外のデータ（Windows の代替データストリーム / Linux・macOS の拡張属性）を調べる。

全体ハッシュは本文しか見ないため、本文が同じ重複でも、ADS や xattr が片方にしかないことがある。
そのファイルを消すと、それらは失われる。そこで:
- 本文以外のデータがあるもの、または列挙できないものは、ハードリンクでまとめる対象にも、
  自動の purge の対象にもしない（レビュー Issue #1 の再レビュー P0-3）。
"""
from __future__ import annotations

import os
import sys
from pathlib import Path

# どのファイルにも付くことが多く、ファイル固有のデータではない属性（SELinux のラベル）
IGNORED_XATTRS = {"security.selinux"}


def _windows_streams(path: Path) -> list[str]:
    """名前付きストリームの一覧（既定の ::$DATA 以外）。列挙できなければ OSError。"""
    import ctypes
    from ctypes import wintypes

    class WIN32_FIND_STREAM_DATA(ctypes.Structure):
        _fields_ = [("StreamSize", ctypes.c_longlong), ("cStreamName", ctypes.c_wchar * 296)]

    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.FindFirstStreamW.restype = wintypes.HANDLE
    k32.FindFirstStreamW.argtypes = [wintypes.LPCWSTR, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD]
    k32.FindNextStreamW.argtypes = [wintypes.HANDLE, ctypes.c_void_p]
    k32.FindClose.argtypes = [wintypes.HANDLE]
    INVALID = wintypes.HANDLE(-1).value
    ERROR_HANDLE_EOF = 38

    data = WIN32_FIND_STREAM_DATA()
    h = k32.FindFirstStreamW(str(path), 0, ctypes.byref(data), 0)
    if h == INVALID:
        err = ctypes.get_last_error()
        if err == ERROR_HANDLE_EOF:
            return []
        raise OSError(err, "FindFirstStreamW に失敗")
    names = []
    try:
        while True:
            if data.cStreamName != "::$DATA":
                names.append(data.cStreamName)
            if not k32.FindNextStreamW(h, ctypes.byref(data)):
                err = ctypes.get_last_error()
                if err == ERROR_HANDLE_EOF:
                    break
                raise OSError(err, "FindNextStreamW に失敗")
    finally:
        k32.FindClose(h)
    return names


def extra_data(path: Path) -> str | None:
    """本文以外のデータがなければ None。あれば（または確かめられなければ）理由を返す。"""
    path = Path(path)
    try:
        if sys.platform == "win32":
            streams = _windows_streams(path)
            if streams:
                return f"代替データストリーム（ADS）がある: {', '.join(streams[:3])}"
            return None
        if hasattr(os, "listxattr"):
            try:
                names = [n for n in os.listxattr(path, follow_symlinks=False) if n not in IGNORED_XATTRS]
            except OSError as e:
                import errno
                if e.errno in (errno.ENOTSUP, getattr(errno, "EOPNOTSUPP", errno.ENOTSUP)):
                    return None  # このファイルシステムには拡張属性がない
                raise
            if names:
                return f"拡張属性（xattr）がある: {', '.join(names[:3])}"
            return None
        return "本文以外のデータを確かめる方法がない環境"
    except OSError as e:
        return f"本文以外のデータを確かめられない（{e}）"
