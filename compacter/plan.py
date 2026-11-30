"""scan の結果から提案（plan）を作り、JSON で保存・読み込みする。ファイルは変更しない。"""
from __future__ import annotations

import json
import os
import tempfile
from datetime import datetime, timezone
from pathlib import Path

from .duplicates import choose_keep, find_duplicates
from .junk import classify
from .scanner import FileInfo, scan

PLAN_VERSION = 1


def _entry(f: FileInfo, h: str | None = None) -> dict:
    d = {"path": str(f.path), "size": f.size, "mtime": f.mtime}
    if h:
        d["hash"] = h
    return d


def build_plan(
    root: Path,
    prefer: list[Path] | None = None,
    include_junk: bool = True,
    include_duplicates: bool = True,
    recent_hours: float = 24.0,
    min_dup_size: int = 1,
) -> dict:
    root = root.resolve()
    res = scan(root)
    errors = list(res.errors)
    proposals: list[dict] = []
    junk_paths: set[Path] = set()

    if include_junk:
        by_rule: dict[tuple[str, str], list[tuple[FileInfo, str]]] = {}
        for f in res.files:
            rel = f.path.relative_to(root)
            c = classify(f, recent_hours * 3600, rel_parts=rel.parts)
            if c is None:
                continue
            rule, reason, risk = c
            junk_paths.add(f.path)
            by_rule.setdefault((rule.name, risk), []).append((f, reason))
        n = 0
        for (rule_name, risk), items in sorted(by_rule.items()):
            for f, reason in sorted(items, key=lambda x: str(x[0].path)):
                n += 1
                proposals.append({
                    "id": f"junk-{n:04d}", "kind": "junk", "rule": rule_name,
                    "remove": [_entry(f)], "keep": None,
                    "reason": reason, "risk": risk, "bytes_saved": f.size,
                    "approved": False,
                })

    if include_duplicates:
        # 不要ファイルとして提案済みのものは重複検出から外す（二重提案を避ける）
        candidates = [f for f in res.files if f.path not in junk_paths]
        groups = find_duplicates(candidates, errors, min_size=min_dup_size)
        for i, (h, group) in enumerate(groups, 1):
            keep = choose_keep(group, root, prefer or [])
            remove = sorted((f for f in group if f is not keep), key=lambda f: str(f.path))
            proposals.append({
                "id": f"dup-{i:04d}", "kind": "duplicate",
                "remove": [_entry(f, h) for f in remove], "keep": _entry(keep, h),
                "reason": f"残すファイルと内容が完全に一致（blake2b: {h[:12]}…）",
                "risk": "low", "bytes_saved": keep.size * len(remove),
                "approved": False,
            })

    return {
        "version": PLAN_VERSION,
        "root": str(root),
        "created_at": datetime.now(timezone.utc).isoformat(),
        "stats": {
            "files_scanned": len(res.files),
            "proposals": len(proposals),
            "bytes_saved_if_all": sum(p["bytes_saved"] for p in proposals),
        },
        "errors": [{"path": str(p), "error": e} for p, e in errors],
        "proposals": proposals,
    }


def save_plan(plan: dict, path: Path) -> None:
    """途中で失敗しても plan が壊れないよう、一時ファイルに書いてから置き換える。"""
    path = Path(path)
    fd, tmp = tempfile.mkstemp(dir=path.parent or ".", prefix=".plan-", suffix=".json")
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump(plan, f, ensure_ascii=False, indent=2)
    os.replace(tmp, path)


def load_plan(path: Path) -> dict:
    with open(path, encoding="utf-8") as f:
        plan = json.load(f)
    if plan.get("version") != PLAN_VERSION:
        raise ValueError(f"未対応の plan バージョン: {plan.get('version')}")
    return plan
