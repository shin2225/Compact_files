# SPDX-License-Identifier: MIT
# Copyright (c) 2026 shin2225
"""重複をまとめてよいかの判断材料（バックアップらしい、プロジェクト内、同期フォルダ…）。"""
from __future__ import annotations

import re
from pathlib import Path

BACKUP_NAME = re.compile(
    r"(backup|バックアップ|\bbak\b|_old\b|\bold\b|archive|アーカイブ|snapshot|"
    r"\d{4}[-_.]?\d{2}[-_.]?\d{2}|世代)", re.IGNORECASE)
PROJECT_DIRS = {"node_modules", "venv", ".venv", "vendor", "site-packages", "target", "dist", "build"}
PROJECT_MARKERS = {".git", "package.json", "pyproject.toml", "Cargo.toml", "go.mod", ".sln"}
SYNC_NAME = re.compile(r"(onedrive|dropbox|google drive|googledrive|icloud|box sync|pcloud)", re.IGNORECASE)


def tags_for(path: Path, root: Path) -> set[str]:
    try:
        rel_parts = path.relative_to(root).parts[:-1]
    except ValueError:
        rel_parts = path.parts[:-1]
    tags: set[str] = set()
    if any(BACKUP_NAME.search(p) for p in rel_parts):
        tags.add("backup-like")
    if any(p in PROJECT_DIRS for p in rel_parts):
        tags.add("project")
    if any(SYNC_NAME.search(p) for p in path.parts):
        tags.add("sync")
    # 祖先にプロジェクトの目印があるか。走査ルート自体は見ない
    # （ユーザーがプロジェクトを指定して走査したときは、その中の提案を見たいはずなので）
    d = path.parent
    while d != root and root in d.parents:
        try:
            if any((d / m).exists() for m in PROJECT_MARKERS):
                tags.add("project")
                break
        except OSError:
            break
        d = d.parent
    return tags


TAG_LABEL = {
    "backup-like": "バックアップらしい場所",
    "project": "プロジェクトの中",
    "sync": "同期フォルダ（消すとクラウドや他の端末からも消える）",
}
