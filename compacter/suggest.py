# SPDX-License-Identifier: MIT
# Copyright (c) 2026 shin2225
"""フォルダの使われ方からモードを推定する（提案するだけで、自動では切り替えない）。"""
from __future__ import annotations

import time
from pathlib import Path

from .context import BACKUP_NAME
from .scanner import scan

DAY = 86400


def suggest_mode(folder: Path, cold_days: int = 180, max_files: int = 50000) -> dict:
    folder = Path(folder).expanduser().resolve()
    if not folder.is_dir():
        raise ValueError(f"フォルダが見つかりません: {folder}")
    files = scan(folder).files[:max_files]
    now = time.time()
    total = sum(f.size for f in files) or 1
    cold = sum(f.size for f in files if now - f.mtime > cold_days * DAY) / total
    very_old = sum(f.size for f in files if now - f.mtime > 730 * DAY) / total
    recent = sum(f.size for f in files if now - f.mtime < 30 * DAY) / total
    reasons = [
        f"{len(files)} ファイル",
        f"容量の {cold:.0%} が {cold_days} 日以上更新なし",
        f"{very_old:.0%} が2年以上更新なし",
        f"{recent:.0%} が30日以内に更新",
    ]
    if BACKUP_NAME.search(folder.name):
        mode = "archive"
        reasons.insert(0, "フォルダ名がバックアップらしい")
    elif very_old >= 0.9 and recent < 0.01:
        mode = "archive"
    elif cold >= 0.6:
        mode = "recommended"
    else:
        mode = "active"
    if not files:
        mode, reasons = "active", ["ファイルがないため判断できません（安全側の active）"]
    return {"path": str(folder), "mode": mode, "reasons": reasons}
