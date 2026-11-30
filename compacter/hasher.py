# SPDX-License-Identifier: MIT
# Copyright (c) 2026 shin2225
"""③④ ハッシュ計算（部分ハッシュと全体ハッシュ）。"""
from __future__ import annotations

import hashlib
from pathlib import Path

PARTIAL_BYTES = 64 * 1024
CHUNK = 1024 * 1024


def partial_hash(path: Path, size: int, n: int = PARTIAL_BYTES) -> str:
    """先頭と末尾の n バイトだけをハッシュする。小さいファイルは全体を読む。"""
    h = hashlib.blake2b(digest_size=16)
    with open(path, "rb") as f:
        if size <= 2 * n:
            h.update(f.read())
        else:
            h.update(f.read(n))
            f.seek(-n, 2)
            h.update(f.read(n))
    return h.hexdigest()


def full_hash(path: Path) -> str:
    h = hashlib.blake2b(digest_size=32)
    with open(path, "rb") as f:
        while chunk := f.read(CHUNK):
            h.update(chunk)
    return h.hexdigest()


def same_bytes(a: Path, b: Path) -> bool:
    """⑤ 1バイトずつの比較（apply 前の最終確認用）。"""
    with open(a, "rb") as fa, open(b, "rb") as fb:
        while True:
            ca, cb = fa.read(CHUNK), fb.read(CHUNK)
            if ca != cb:
                return False
            if not ca:
                return True
