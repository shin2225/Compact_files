# SPDX-License-Identifier: MIT
# Copyright (c) 2026 shin2225
"""②〜④ 多段フィルタで重複グループを作り、残すファイルを選ぶ。"""
from __future__ import annotations

import re
from collections import defaultdict
from pathlib import Path
from typing import Callable

from .hasher import full_hash, partial_hash
from .scanner import FileInfo

COPY_NAME = re.compile(
    r"(\bcopy\b|コピー|\(\d+\)|- copy|_copy|\bcopy of\b)", re.IGNORECASE
)


def _group_by(items, key: Callable, errors: list) -> dict:
    groups: dict = defaultdict(list)
    for it in items:
        try:
            groups[key(it)].append(it)
        except OSError as e:
            errors.append((it.path, str(e)))
    return {k: v for k, v in groups.items() if len(v) > 1}


def find_duplicates(
    files: list[FileInfo], errors: list, min_size: int = 1
) -> list[tuple[str, list[FileInfo]]]:
    """戻り値: [(全体ハッシュ, [FileInfo, ...]), ...]。各グループは別々の実体だけを含む。"""
    # ハードリンクは同じ実体なので代表を1つにする（容量は減らないため）
    by_identity: dict[tuple[int, int], FileInfo] = {}
    for f in files:
        if f.size >= min_size:
            by_identity.setdefault(f.identity, f)
    uniq = list(by_identity.values())

    result = []
    for _, same_size in _group_by(uniq, lambda f: f.size, errors).items():           # ②
        for _, same_part in _group_by(
            same_size, lambda f: partial_hash(f.path, f.size), errors              # ③
        ).items():
            for h, same_full in _group_by(
                same_part, lambda f: full_hash(f.path), errors                      # ④
            ).items():
                result.append((h, same_full))
    result.sort(key=lambda g: -g[1][0].size * (len(g[1]) - 1))
    return result


def choose_keep(group: list[FileInfo], root: Path, prefer: list[Path]) -> FileInfo:
    prefer_resolved = [p.resolve() for p in prefer]

    def rank(f: FileInfo):
        rp = f.path.resolve()
        in_prefer = any(rp.is_relative_to(p) for p in prefer_resolved)
        looks_copy = bool(COPY_NAME.search(f.path.name))
        depth = len(f.path.relative_to(root).parts) if f.path.is_relative_to(root) else 99
        return (not in_prefer, looks_copy, depth, f.mtime, str(f.path))

    return min(group, key=rank)
