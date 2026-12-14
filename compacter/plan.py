# SPDX-License-Identifier: MIT
# Copyright (c) 2026 shin2225
"""scan の結果から提案（plan）を作り、JSON で保存・読み込みする。ファイルは変更しない。

plan の中身:
    proposals   : 実行できる提案（review で承認し、apply で処理する）。削減量の大きい順
    info        : 実行しない情報（モードをまたぐ重複、まとめないほうがよい重複、圧縮の見積もり）
    large_files : 大きいファイルの一覧（まずここから見ると効果が大きい）
"""
from __future__ import annotations

import json
import os
import tempfile
import time
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path

from .compress import ALREADY_COMPRESSED, LIVE_DATA, algorithm_hint, estimate_ratio
from .fscompress import Backend, get_backend
from .config import Config
from .context import TAG_LABEL, tags_for
from .duplicates import COPY_NAME, choose_keep, find_duplicates
from .junk import classify
from .scanner import FileInfo, scan

PLAN_VERSION = 4
COMPRESS_MIN_SIZE = 64 * 1024
COMPRESS_MAX_ESTIMATES = 2000
COMPRESS_WORTH_RATIO = 0.8  # 20% 以上縮みそうなら提案する
COMPRESS_MIN_SAVED = 64 * 1024  # 1ファイルあたり、これ以上縮みそうなものだけ提案する
SKIP_SAMPLES = 20  # 対象外の理由ごとに、画面に出す例の数


def _entry(f: FileInfo, h: str | None = None) -> dict:
    # dev / ino は「走査したときと同じ実体か」を実行前に確かめるために使う
    d = {"path": str(f.path), "size": f.size, "mtime": f.mtime, "dev": f.dev, "ino": f.inode}
    if h:
        d["hash"] = h
    return d


def _dup_proposal(group, h, size, root, prefer, min_dup, mode_of, proposals, info, n) -> int:
    """同じ側（archive 内、または archive 以外）の重複グループについて提案を作る。"""
    modes = {mode_of(f.path)[0] for f in group}
    keep = choose_keep(group, root, prefer or [])
    others = sorted((f for f in group if f is not keep), key=lambda f: str(f.path))
    base = {"hash": h, "size": size, "files": [str(f.path) for f in group]}

    if modes == {"archive"}:
        # 長期保存は書き換えないので、ハードリンクで実体を共有し読み取り専用にする
        from .extradata import extra_data
        with_extra = {f.path: extra_data(f.path) for f in others}
        for f in others:
            if with_extra[f.path]:
                info.append({"hash": h, "size": size, "files": [str(keep.path), str(f.path)],
                             "kind": "duplicate-extra-data",
                             "reason": f"本文は同じですが、{with_extra[f.path]}。ハードリンクでまとめると失われるため提案しません"})
        same_dev = [f for f in others if f.dev == keep.dev and not with_extra[f.path]]
        if not same_dev:
            info.append({**base, "kind": "duplicate-other-volume",
                         "reason": "別のドライブにあるため、実体を共有できません"})
            return n
        n += 1
        proposals.append({
            "id": f"dup-{n:04d}", "kind": "duplicate", "action": "link", "mode": "archive",
            "remove": [_entry(f, h) for f in same_dev], "keep": _entry(keep, h),
            "reason": f"内容が完全に一致（blake2b: {h[:12]}…）。パスは残したまま、実体を1つにまとめます（ハードリンク・読み取り専用）",
            "risk": "low", "bytes_saved": size * len(same_dev), "obvious": False, "approved": False,
        })
        return n

    # active / recommended
    if size < min_dup:
        return n
    tags = set().union(*(tags_for(f.path, root) for f in group))
    if tags & {"backup-like", "project"}:
        why = "、".join(TAG_LABEL[t] for t in sorted(tags & {"backup-like", "project"}))
        info.append({**base, "kind": "duplicate-keep-both", "tags": sorted(tags),
                     "reason": f"{why}にあるため、まとめないほうがよい重複として扱います（提案しません）"})
        return n
    names_similar = all(f.path.name == keep.path.name or COPY_NAME.search(f.path.name) for f in others)
    if "sync" in tags:
        risk = "high"
    elif modes == {"recommended"} and names_similar:
        risk = "low"
    else:
        risk = "medium"  # active は1件ずつ確認する
    reason = f"残すファイルと内容が完全に一致（blake2b: {h[:12]}…）"
    from .extradata import extra_data
    extras = [x for x in (extra_data(f.path) for f in others) if x]
    if extras:
        reason += f"。ただし{extras[0]}ため、隔離はできますが自動の完全削除はしません"
        risk = "high" if risk == "high" else "medium"
    if not names_similar:
        reason += "。ただし名前が違うため、別の用途のコピーかもしれません"
    if "sync" in tags:
        reason += "。" + TAG_LABEL["sync"]
    n += 1
    proposals.append({
        "id": f"dup-{n:04d}", "kind": "duplicate", "action": "quarantine",
        "mode": "/".join(sorted(modes)), "tags": sorted(tags),
        "remove": [_entry(f, h) for f in others], "keep": _entry(keep, h),
        "reason": reason, "risk": risk, "bytes_saved": size * len(others),
        "obvious": False, "approved": False,
    })
    return n


def _pct(x: float) -> str:
    return "99% 以上" if x > 0.99 else f"{100 * x:.0f}%"

def _compress_section(files, root, st, now, recent_hours, mode_of, taken, backend,
                      proposals, info, compress_est) -> None:
    """透過圧縮の提案（実行できる環境の recommended）と、見積もり・対象外の理由（情報）を作る。"""
    cold = st["cold_days"] * 86400
    unsupported = backend.unsupported_reason(root)
    skipped: dict[tuple[str, str], list[str]] = defaultdict(list)

    def skip(mode, why, f):
        skipped[(mode, why)].append(str(f.path))

    cands = []
    for f in files:
        mode = mode_of(f.path)[0]
        if mode == "active" or f.size < COMPRESS_MIN_SIZE:
            continue  # active は提案しない。小さいものは効果がないので理由も出さない
        if f.path in taken:
            skip(mode, "同じ plan で隔離・リンクの対象、または重複で残すファイルになっている", f)
            continue
        if now - f.mtime < recent_hours * 3600:
            skip(mode, "最近更新された", f)
            continue
        if mode == "recommended" and now - f.mtime < cold:
            skip(mode, f"最近 {st['cold_days']} 日以内に更新された（recommended は使われていないものだけ）", f)
            continue
        ext = f.path.suffix.lower()
        if ext in ALREADY_COMPRESSED:
            continue  # 既に圧縮された形式（画像・動画・zip など）はほとんど縮まない
        if ext in LIVE_DATA:
            skip(mode, "データベースや仮想マシンのイメージ（使用中に書き換えられることが多い）", f)
            continue
        if "sync" in tags_for(f.path, root):
            skip(mode, "同期フォルダの中（クラウドとの同期に影響しうる）", f)
            continue
        cands.append((f, mode))
    cands.sort(key=lambda x: -x[0].size)

    runnable_dirs: dict[tuple[Path, int], list[tuple[FileInfo, float, int | None]]] = defaultdict(list)
    est_dirs: dict[tuple[Path, str], list[tuple[FileInfo, float]]] = defaultdict(list)
    for f, mode in cands[:COMPRESS_MAX_ESTIMATES]:
        runnable = mode == "recommended" and unsupported is None and backend.method is not None
        if runnable:
            # 適用の条件（リンク数・属性など）を、見積もりより先に確かめる（3.8）
            try:
                why = backend.probe(f.path)
            except OSError as e:
                why = f"状態を確かめられない（{e}）"
            if why:
                skip(mode, why, f)
                continue
        r = estimate_ratio(f.path, backend.method if runnable else None)
        if r is None:
            continue
        compress_est[f.path] = r
        saved = int(f.size * (1 - r))
        if r > COMPRESS_WORTH_RATIO or saved < COMPRESS_MIN_SAVED:
            continue
        if runnable:
            runnable_dirs[(f.path.parent, f.dev)].append((f, r, backend.allocated(f.path)))
        else:
            est_dirs[(f.path.parent, mode)].append((f, r))

    n = 0
    for (d, dev), items in sorted(runnable_dirs.items(), key=lambda kv: -sum(f.size for f, _, _ in kv[1])):
        total = sum(f.size for f, _, _ in items)
        saved = int(sum(f.size * (1 - r) for f, r, _ in items))
        n += 1
        proposals.append({
            "id": f"cmp-{n:04d}", "kind": "compress", "action": "compress", "mode": "recommended",
            "dir": str(d), "volume": dev, "method": backend.method, "method_label": backend.label,
            "files": [{**_entry(f), "est_ratio": round(r, 4), "allocated": a} for f, r, a in items],
            "reason": (f"{len(items)} ファイルが平均 {_pct(saved / total)} 縮む見込み（分散した位置のサンプルでの推定）。"
                       "ファイルの中身・名前・場所は変わりません"),
            "risk": "low", "bytes_saved": saved, "estimated": True, "obvious": False, "approved": False,
        })

    for (d, mode), items in est_dirs.items():
        total = sum(f.size for f, _ in items)
        saved = int(sum(f.size * (1 - r) for f, r in items))
        if mode == "archive":
            why = "archive の圧縮（LZX）は、まだ実行には対応していません"
        else:
            why = unsupported or "この環境では実行できません"
        info.append({
            "kind": "compress", "dir": str(d), "mode": mode, "files": len(items),
            "size": total, "bytes_saved_est": saved, "method": algorithm_hint(mode),
            "reason": f"{len(items)} ファイルが平均 {_pct(saved / total)} 縮む見込み（推定）。実行しない理由: {why}",
        })

    for (mode, why), paths in skipped.items():
        info.append({
            "kind": "compress-skip", "mode": mode, "reason": why, "count": len(paths),
            "examples": paths[:SKIP_SAMPLES], "size": 0,
        })


def build_plan(
    root: Path,
    config: Config | None = None,
    prefer: list[Path] | None = None,
    include_junk: bool = True,
    include_duplicates: bool = True,
    include_compress: bool = True,
    recent_hours: float = 24.0,
    min_dup_size: int | None = None,
    backend: Backend | None = None,
) -> dict:
    root = root.resolve()
    if include_compress and backend is None:
        backend = get_backend(root)
    compress_backend_info = None
    if include_compress:
        why = backend.unsupported_reason(root)
        compress_backend_info = {"name": backend.name, "label": backend.label, "method": backend.method,
                                 "available": why is None, "reason": why}
    cfg = config or Config()
    st = cfg.settings
    min_dup = st["min_dup_size"] if min_dup_size is None else min_dup_size
    now = time.time()
    res = scan(root)
    errors = list(res.errors)
    proposals: list[dict] = []
    info: list[dict] = []
    junk_paths: set[Path] = set()
    dup_paths: dict[Path, str] = {}
    mode_cache: dict[Path, tuple[str, int, str | None]] = {}

    def mode_of(p: Path):
        if p not in mode_cache:
            mode_cache[p] = cfg.mode_for(p)
        return mode_cache[p]

    # --- 不要ファイル ---
    if include_junk:
        n = 0
        for f in sorted(res.files, key=lambda f: -f.size):
            c = classify(f, recent_hours * 3600, now=now, rel_parts=f.path.relative_to(root).parts)
            if c is None:
                continue
            rule, reason, risk = c
            junk_paths.add(f.path)
            n += 1
            proposals.append({
                "id": f"junk-{n:04d}", "kind": "junk", "action": "quarantine", "rule": rule.name,
                "mode": mode_of(f.path)[0], "remove": [_entry(f)], "keep": None,
                "reason": reason, "risk": risk, "bytes_saved": f.size,
                # 明らかに不要: リスクが低く、最近使われていない（一括処理の対象）
                "obvious": risk == "low",
                "approved": False,
            })

    # --- 重複 ---
    if include_duplicates:
        candidates = [f for f in res.files if f.path not in junk_paths]
        groups = find_duplicates(candidates, errors, min_size=1)
        n = 0
        for h, full_group in groups:
            for f in full_group:
                dup_paths[f.path] = h
            size = full_group[0].size
            in_archive = [f for f in full_group if mode_of(f.path)[0] == "archive"]
            outside = [f for f in full_group if mode_of(f.path)[0] != "archive"]
            if in_archive and outside:
                # モードをまたぐ関係はどちらも消さない。各側の中の重複は、それぞれ下で扱う
                info.append({"hash": h, "size": size, "files": [str(f.path) for f in full_group],
                             "kind": "duplicate-cross-mode",
                             "reason": "archive と他のモードの両方にある重複。バックアップが機能している状態なので、"
                                       "両側に少なくとも1つずつ残します"})
            for group in (in_archive, outside):
                if len(group) < 2:
                    continue
                n = _dup_proposal(group, h, size, root, prefer, min_dup, mode_of, proposals, info, n)

    # --- 圧縮（recommended は透過圧縮の提案、archive と非対応の環境は見積もりの情報だけ） ---
    compress_est: dict[Path, float] = {}
    if include_compress:
        # 同じ plan の中で、隔離・リンクの対象と残すファイルは圧縮の対象にしない
        taken = set(junk_paths)
        for p in proposals:
            taken.update(Path(r["path"]) for r in p.get("remove") or [])
            if p.get("keep"):
                taken.add(Path(p["keep"]["path"]))
        _compress_section(res.files, root, st, now, recent_hours, mode_of, taken, backend,
                          proposals, info, compress_est)

    proposals.sort(key=lambda p: -p["bytes_saved"])
    info.sort(key=lambda x: -(x.get("bytes_saved_est") or x.get("size", 0) * (len(x.get("files", [])) or 1)))

    # --- 大きいファイルの一覧 ---
    large = []
    for f in sorted(res.files, key=lambda f: -f.size)[: st["large_top"]]:
        flags = []
        if f.path in dup_paths:
            flags.append("重複あり")
        if f.path in junk_paths:
            flags.append("不要ファイル候補")
        r = compress_est.get(f.path)
        if r is not None and r <= COMPRESS_WORTH_RATIO:
            flags.append(f"圧縮で約 {_pct(1 - r)} 減")
        large.append({"path": str(f.path), "size": f.size, "mtime": f.mtime,
                      "mode": mode_of(f.path)[0], "flags": flags})

    return {
        "version": PLAN_VERSION,
        "root": str(root),
        "created_at": datetime.now(timezone.utc).isoformat(),
        "stats": {
            "files_scanned": len(res.files),
            "total_size": sum(f.size for f in res.files),
            "proposals": len(proposals),
            # 隔離・リンクで確実に減る量。圧縮は推定なので別に数える
            "bytes_saved_if_all": sum(p["bytes_saved"] for p in proposals if p["kind"] != "compress"),
            "bytes_saved_compress_est": (sum(x.get("bytes_saved_est", 0) for x in info if x["kind"] == "compress")
                                         + sum(p["bytes_saved"] for p in proposals if p["kind"] == "compress")),
            "compress_backend": compress_backend_info,
        },
        "errors": [{"path": str(p), "error": e} for p, e in errors],
        "proposals": proposals,
        "info": info,
        "large_files": large,
    }


def save_plan(plan: dict, path: Path) -> None:
    """途中で失敗しても plan が壊れないよう、一時ファイルに書いてから置き換える。"""
    path = Path(path).resolve()
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".plan-", suffix=".json")
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump(plan, f, ensure_ascii=False, indent=2)
    os.replace(tmp, path)


def load_plan(path: Path) -> dict:
    with open(path, encoding="utf-8") as f:
        plan = json.load(f)
    if plan.get("version") != PLAN_VERSION:
        raise ValueError(f"未対応の plan バージョン: {plan.get('version')}（scan をやり直してください）")
    return plan
