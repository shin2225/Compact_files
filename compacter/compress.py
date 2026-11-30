# SPDX-License-Identifier: MIT
# Copyright (c) 2026 shin2225
"""圧縮の効果の見積もり。先頭の一部を試しに圧縮して、圧縮率を推定する（読み取りのみ）。"""
from __future__ import annotations

import zlib
from pathlib import Path

try:  # Python 3.14 以降（任意のモジュールなので、ない環境もある）
    from compression import zstd as _zstd  # type: ignore
except ImportError:
    _zstd = None

SAMPLE = 1024 * 1024

# 既に圧縮されている形式。ほとんど縮まないので見積もりもしない
ALREADY_COMPRESSED = {
    ".jpg", ".jpeg", ".png", ".gif", ".webp", ".heic", ".avif", ".jxl",
    ".mp3", ".aac", ".m4a", ".ogg", ".opus", ".flac",
    ".mp4", ".mkv", ".mov", ".avi", ".webm", ".m4v",
    ".zip", ".7z", ".rar", ".gz", ".bz2", ".xz", ".zst", ".lz4", ".tgz", ".cab",
    ".docx", ".xlsx", ".pptx", ".odt", ".ods", ".odp", ".epub", ".jar", ".apk", ".whl",
    ".pdf",
}


def estimate_ratio(path: Path) -> float | None:
    """圧縮後のサイズ / 元のサイズ の推定値。見積もれなければ None。"""
    if path.suffix.lower() in ALREADY_COMPRESSED:
        return None
    try:
        with open(path, "rb") as f:
            data = f.read(SAMPLE)
    except OSError:
        return None
    if not data:
        return None
    if _zstd is not None:
        out = _zstd.compress(data, level=3)
    else:
        out = zlib.compress(data, 6)
    return len(out) / len(data)


def algorithm_hint(mode: str) -> str:
    """実際の圧縮方式の目安（実行は未実装）。"""
    if mode == "archive":
        return "Windows: compact /c /exe:lzx / Linux(btrfs): zstd（強）"
    return "Windows: compact /c（XPRESS） / Linux(btrfs): zstd（軽）"
