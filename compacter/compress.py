# SPDX-License-Identifier: MIT
# Copyright (c) 2026 shin2225
"""圧縮の効果の見積もり（読み取りのみ）。

ファイルの先頭・中間・末尾など、分散した位置からサンプルを取って試しに圧縮し、圧縮率を推定する。
先頭だけで判断すると、先頭がゼロや固定ヘッダーのファイルで過大に見積もるため（レビュー 3.7）。

これは**推定**であり、実測（GetCompressedFileSizeW など）とは区別して表示する。
"""
from __future__ import annotations

import os
import zlib
from pathlib import Path

try:  # Python 3.14 以降（任意のモジュールなので、ない環境もある）
    from compression import zstd as _zstd  # type: ignore
except ImportError:
    _zstd = None

SAMPLE_CHUNK = 256 * 1024   # 1か所あたりのサンプル
SAMPLE_POINTS = 4           # 何か所から取るか（先頭・中間2か所・末尾）
CLUSTER = 4096              # NTFS 圧縮が使えるクラスタサイズ（4 KiB）
UNIT = 16 * CLUSTER         # NTFS 圧縮の単位（16 クラスタ = 64 KiB）

# 既に圧縮されている形式。ほとんど縮まないので見積もりもしない
ALREADY_COMPRESSED = {
    ".jpg", ".jpeg", ".png", ".gif", ".webp", ".heic", ".avif", ".jxl",
    ".mp3", ".aac", ".m4a", ".ogg", ".opus", ".flac",
    ".mp4", ".mkv", ".mov", ".avi", ".webm", ".m4v",
    ".zip", ".7z", ".rar", ".gz", ".bz2", ".xz", ".zst", ".lz4", ".tgz", ".cab",
    ".docx", ".xlsx", ".pptx", ".odt", ".ods", ".odp", ".epub", ".jar", ".apk", ".whl",
    ".pdf",
}

# 使用中に書き換えられることが多く、透過圧縮に向かないもの（DB・VM のイメージなど）
LIVE_DATA = {
    ".db", ".sqlite", ".sqlite3", ".db-wal", ".db-shm", ".mdf", ".ldf", ".ndf", ".accdb", ".mdb",
    ".vhd", ".vhdx", ".vmdk", ".vdi", ".qcow2", ".img", ".iso", ".avhdx",
    ".pst", ".ost", ".edb",
}


def _samples(path: Path) -> list[bytes] | None:
    try:
        size = os.path.getsize(path)
        with open(path, "rb") as f:
            if size <= SAMPLE_CHUNK * SAMPLE_POINTS:
                data = f.read()
                return [data] if data else None
            out = []
            for i in range(SAMPLE_POINTS):
                # 先頭から末尾まで等間隔に（最後は末尾ちょうど）
                off = (size - SAMPLE_CHUNK) * i // (SAMPLE_POINTS - 1)
                f.seek(off)
                out.append(f.read(SAMPLE_CHUNK))
            return out
    except OSError:
        return None


def _lznt1_like(data: bytes) -> int:
    """NTFS 圧縮を模した概算。64 KiB 単位で圧縮し、クラスタ（4 KiB）単位に切り上げる。
    単位ごとに 1 クラスタ以上縮まなければ、その単位は圧縮されずに元のまま保存される。

    LZNT1 そのものではなく zlib（レベル 1）で代用しているため、実際より良く見積もることがある。"""
    used = 0
    for i in range(0, len(data), UNIT):
        unit = data[i:i + UNIT]
        raw = -(-len(unit) // CLUSTER)
        comp = -(-len(zlib.compress(unit, 1)) // CLUSTER)
        used += comp if comp < raw else raw
    return used * CLUSTER


def estimate_ratio(path: Path, method: str | None = None) -> float | None:
    """圧縮後のサイズ / 元のサイズ の推定値。見積もれなければ None。

    method="lznt1" のときは NTFS 圧縮の単位とクラスタを考慮した概算にする。"""
    if path.suffix.lower() in ALREADY_COMPRESSED:
        return None
    parts = _samples(path)
    if not parts:
        return None
    total = sum(len(p) for p in parts)
    if method == "lznt1":
        alloc = sum(-(-len(p) // CLUSTER) * CLUSTER for p in parts)
        return sum(_lznt1_like(p) for p in parts) / alloc
    if _zstd is not None:
        out = sum(len(_zstd.compress(p, level=3)) for p in parts)
    else:
        out = sum(len(zlib.compress(p, 6)) for p in parts)
    return out / total


def algorithm_hint(mode: str) -> str:
    """実際の圧縮方式の目安。"""
    if mode == "archive":
        return "Windows: LZX（WOF。まだ実行には対応していません） / Linux(btrfs): zstd（情報表示のみ）"
    return "Windows: NTFS 圧縮（LZNT1） / Linux(btrfs): zstd（情報表示のみ）"
