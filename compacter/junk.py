# SPDX-License-Identifier: MIT
# Copyright (c) 2026 shin2225
"""不要ファイルのルール。ルールの追加は RULES に行う。"""
from __future__ import annotations

import fnmatch
import time
from dataclasses import dataclass

from .scanner import FileInfo

RISK_ORDER = ["low", "medium", "high"]


@dataclass(frozen=True)
class Rule:
    name: str
    patterns: tuple[str, ...]
    reason: str
    risk: str
    dir_patterns: tuple[str, ...] = ()  # この名前のディレクトリの中身すべてが対象


RULES: list[Rule] = [
    Rule("temp", ("*.tmp", "*.temp"), "一時ファイル。通常は作成したアプリが終了すると不要になる", "low"),
    Rule("office-lock", ("~$*", ".~lock.*#"),
         "Office / LibreOffice のロックファイル。元の文書を開いている間は使われている", "medium"),
    Rule("editor-backup", ("*~", "*.swp", "*.swo", "*.bak", "*.orig"),
         "エディタやマージツールのバックアップ、スワップファイル。作業中のエディタがあると使われている可能性がある", "medium"),
    Rule("os-metadata", (".DS_Store", "Thumbs.db", "ehthumbs.db", "._*", ".directory"),
         "OS が自動で作るメタデータ。消しても必要に応じて再生成される", "low"),
    Rule("python-cache", ("*.pyc", "*.pyo"), "Python のバイトコードキャッシュ。実行時に再生成される", "low",
         dir_patterns=("__pycache__", ".pytest_cache", ".mypy_cache", ".ruff_cache")),
    Rule("partial-download", ("*.crdownload", "*.part", "*.partial", "*.download"),
         "途中で止まったダウンロード。ダウンロード中なら消すと失敗する", "medium"),
]


def _bump(risk: str) -> str:
    i = RISK_ORDER.index(risk)
    return RISK_ORDER[min(i + 1, len(RISK_ORDER) - 1)]


def classify(
    f: FileInfo, recent_seconds: float, now: float | None = None,
    rel_parts: tuple[str, ...] | None = None,
) -> tuple[Rule, str, str] | None:
    """(rule, reason, risk) を返す。該当しなければ None。
    rel_parts は走査ルートからの相対パス。ルートより上のディレクトリ名で誤判定しないために使う。"""
    now = time.time() if now is None else now
    parts = rel_parts if rel_parts is not None else f.path.parts
    name = f.path.name
    hit: Rule | None = None
    for r in RULES:
        if any(fnmatch.fnmatchcase(name.lower(), p.lower()) for p in r.patterns) or any(
            part in r.dir_patterns for part in parts[:-1]
        ):
            hit = r
            break
    if hit is None:
        if f.size == 0:
            hit = Rule("empty", (), "空ファイル。ただし目印（.keep や __init__.py など）として置かれていることがある", "medium")
            if name in {"__init__.py", ".gitkeep", ".keep", "py.typed"}:
                return None
        else:
            return None
    reason, risk = hit.reason, hit.risk
    if now - f.mtime < recent_seconds:
        risk = _bump(risk)
        reason += f"（注意: {int((now - f.mtime) // 60)} 分前に更新。使用中の可能性あり）"
    return hit, reason, risk
