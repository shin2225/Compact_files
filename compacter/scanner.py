# SPDX-License-Identifier: MIT
# Copyright (c) 2026 shin2225
"""① 走査: ファイルのメタデータを集める（読み取りのみ）。"""
from __future__ import annotations

import os
import stat
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Iterator

DEFAULT_EXCLUDE_DIRS = {".git", ".hg", ".svn", ".compacter_quarantine"}


IS_WINDOWS = sys.platform == "win32"


def _is_junction(ent: os.DirEntry) -> bool:
    fn = getattr(ent, "is_junction", None)  # Python 3.12 以降
    return bool(fn and fn())


@dataclass(frozen=True)
class FileInfo:
    path: Path
    size: int
    mtime: float
    dev: int
    inode: int

    @property
    def identity(self) -> tuple:
        """ハードリンクを見分けるための実体 ID。inode が取れないときはパスで代用する。"""
        if self.inode == 0:
            return ("path", str(self.path))
        return (self.dev, self.inode)


@dataclass
class ScanResult:
    files: list[FileInfo]
    dirs: list[Path]
    errors: list[tuple[Path, str]]


def scan(root: Path, exclude_dirs: set[str] | None = None) -> ScanResult:
    exclude = DEFAULT_EXCLUDE_DIRS if exclude_dirs is None else exclude_dirs
    files: list[FileInfo] = []
    dirs: list[Path] = []
    errors: list[tuple[Path, str]] = []

    def walk(d: Path) -> Iterator[None]:
        try:
            entries = list(os.scandir(d))
        except OSError as e:
            errors.append((d, str(e)))
            return
        for ent in entries:
            p = Path(ent.path)
            try:
                # シンボリックリンクと Windows のジャンクションは辿らない
                # （ループの回避と、リンク先の誤削除の防止）
                if ent.is_symlink() or _is_junction(ent):
                    continue
                if ent.is_dir(follow_symlinks=False):
                    if ent.name in exclude:
                        continue
                    dirs.append(p)
                    yield from walk(p)
                    continue
                st = ent.stat(follow_symlinks=False)
                if IS_WINDOWS and st.st_ino == 0:
                    # Windows の DirEntry.stat() は st_ino/st_dev が 0 のため取り直す
                    st = os.stat(p, follow_symlinks=False)
                if not stat.S_ISREG(st.st_mode):
                    continue  # デバイスや FIFO などは対象外
                files.append(FileInfo(p, st.st_size, st.st_mtime, st.st_dev, st.st_ino))
            except OSError as e:
                errors.append((p, str(e)))
        yield None

    for _ in walk(root):
        pass
    return ScanResult(files, dirs, errors)
