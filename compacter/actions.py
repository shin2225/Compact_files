# SPDX-License-Identifier: MIT
# Copyright (c) 2026 shin2225
"""apply / undo / purge。

- apply : 承認された提案を再検証し、隔離フォルダへ「移動」する（undo で戻せる）。
- undo  : manifest をもとに、隔離したファイルを元の場所へ戻す。
- purge : 隔離済みのファイルを完全に削除する。ファイルを消せるのはこれだけ。
          残すファイルがまだあって内容も同じだと確かめられたものだけを消す。

ここにある関数は確認のやり取りを行わない。確認は confirm.py が担当し、
確認を通ったパス（only）だけをここに渡す。
"""
from __future__ import annotations

import json
import os
import shutil
import stat
from datetime import datetime, timezone
from pathlib import Path

from .hasher import full_hash, same_bytes

MTIME_TOLERANCE = 2.0  # FAT/exFAT の mtime は 2 秒単位のため


def _unchanged(entry: dict) -> str | None:
    """問題がなければ None、あれば理由を返す。"""
    p = Path(entry["path"])
    try:
        st = os.stat(p, follow_symlinks=False)
    except FileNotFoundError:
        return "ファイルが見つからない"
    if not stat.S_ISREG(st.st_mode):
        return "通常のファイルではなくなっている"
    if st.st_size != entry["size"]:
        return "サイズが変わっている"
    if abs(st.st_mtime - entry["mtime"]) > MTIME_TOLERANCE:
        return "更新日時が変わっている"
    return None


def _keep_ok(keep: dict) -> str | None:
    why = _unchanged(keep)
    if why is None and full_hash(Path(keep["path"])) != keep["hash"]:
        why = "内容が変わっている"
    return why


def verify(p: dict, byte_compare: bool = False) -> dict[str, str | None]:
    """remove の各パスについて、処理してよい（None）か、スキップする理由かを返す。"""
    results: dict[str, str | None] = {}
    keep = p.get("keep")
    keep_problem = _keep_ok(keep) if keep else None
    for r in p["remove"]:
        if keep_problem:
            results[r["path"]] = f"残すファイルに問題あり: {keep_problem}"
            continue
        why = _unchanged(r)
        if why is None and keep:
            if full_hash(Path(r["path"])) != r["hash"]:
                why = "内容が変わっている"
            elif os.path.samefile(r["path"], keep["path"]):
                why = "残すファイルと同じ実体（ハードリンク）"
            elif byte_compare and not same_bytes(Path(r["path"]), Path(keep["path"])):
                why = "1バイトずつの比較で一致しない"
        results[r["path"]] = why
    return results


def _quarantine_target(path: Path, root: Path, qdir: Path) -> Path:
    try:
        rel = path.relative_to(root)
    except ValueError:
        rel = Path(str(Path(*path.parts[1:])).replace(":", ""))  # Windows のドライブ名を取り除く
    target = qdir / rel
    n = 1
    while target.exists():
        target = target.with_name(f"{target.stem}.{n}{target.suffix}")
        n += 1
    return target


def _write_json(path: Path, data: dict) -> None:
    tmp = path.with_suffix(".tmp-write")
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
    os.replace(tmp, path)


def apply_plan(
    plan: dict,
    quarantine: Path | None = None,
    byte_compare: bool = False,
    dry_run: bool = False,
    only: set[str] | None = None,
    out=print,
) -> dict:
    """承認済み（かつ only に含まれる）ファイルを隔離フォルダへ移動する。"""
    root = Path(plan["root"])
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    qdir = (quarantine or root / ".compacter_quarantine") / stamp
    manifest = {
        "root": str(root), "created_at": datetime.now(timezone.utc).isoformat(),
        "quarantine": str(qdir), "dry_run": dry_run,
        "moved": [], "skipped": [], "purged": [],
    }
    for p in (x for x in plan["proposals"] if x.get("approved")):
        for path_s, why in verify(p, byte_compare).items():
            if only is not None and path_s not in only:
                continue
            if why:
                manifest["skipped"].append({"id": p["id"], "path": path_s, "why": why})
                out(f"スキップ [{p['id']}] {path_s}: {why}")
                continue
            path = Path(path_s)
            action = p.get("action", "quarantine")
            target = _quarantine_target(path, root, qdir)
            label = "隔離してハードリンクに置き換え" if action == "link" else "隔離"
            out(f"{'(dry-run) ' if dry_run else ''}{label} {path_s} -> {target}")
            orig_mode = None
            if not dry_run:
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.move(str(path), str(target))
                if action == "link":
                    keep_p = Path(p["keep"]["path"])
                    orig_mode = stat.S_IMODE(os.stat(keep_p).st_mode)
                    try:
                        os.link(keep_p, path)
                        # 長期保存なので、うっかり書き換えて両方が変わらないよう読み取り専用にする
                        os.chmod(keep_p, orig_mode & ~(stat.S_IWUSR | stat.S_IWGRP | stat.S_IWOTH))
                    except OSError as e:
                        shutil.move(str(target), str(path))  # 失敗したら元に戻す
                        manifest["skipped"].append({"id": p["id"], "path": path_s, "why": f"ハードリンクを作れない: {e}"})
                        out(f"スキップ [{p['id']}] {path_s}: ハードリンクを作れない: {e}")
                        continue
            src = next(r for r in p["remove"] if r["path"] == path_s)
            manifest["moved"].append({
                "id": p["id"], "kind": p["kind"], "action": action, "from": path_s, "to": str(target),
                "size": src["size"], "hash": src.get("hash"),
                "reason": p["reason"], "risk": p["risk"], "keep": p.get("keep"),
                "keep_orig_mode": orig_mode, "obvious": p.get("obvious", False),
            })
    if not dry_run and manifest["moved"]:
        qdir.mkdir(parents=True, exist_ok=True)
        mpath = qdir / "manifest.json"
        _write_json(mpath, manifest)
        manifest["manifest_path"] = str(mpath)
        out(f"manifest: {mpath}")
    return manifest


def load_manifest(path: Path) -> dict:
    with open(path, encoding="utf-8") as f:
        return json.load(f)


def undo(manifest_path: Path, dry_run: bool = False, out=print) -> int:
    m = load_manifest(manifest_path)
    if m.get("purged"):
        out(f"注意: 完全に削除済みの {len(m['purged'])} 件は復元できません。")
    purged = {x["to"] for x in m.get("purged", [])}
    restored = 0
    for item in m.get("moved", []):
        if item["to"] in purged:
            continue
        src, dst = Path(item["to"]), Path(item["from"])
        if not src.exists():
            out(f"スキップ: 隔離先にない {src}")
            continue
        keep = item.get("keep")
        is_our_link = (
            item.get("action") == "link" and keep and dst.exists()
            and Path(keep["path"]).exists() and os.path.samefile(dst, keep["path"])
        )
        if dst.exists() and not is_our_link:
            out(f"スキップ: 元の場所に既にファイルがある {dst}")
            continue
        out(f"{'(dry-run) ' if dry_run else ''}復元 {src} -> {dst}")
        if not dry_run:
            if is_our_link:
                # apply が作ったハードリンクを外す（中身は残すファイル側に残っている）
                os.remove(dst)
                if item.get("keep_orig_mode") is not None:
                    os.chmod(keep["path"], item["keep_orig_mode"])
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.move(str(src), str(dst))
        restored += 1
    return restored


def purge_candidates(m: dict) -> tuple[list[dict], list[dict]]:
    """(削除してよい項目, 削除しない項目と理由) を返す。"""
    ok, ng = [], []
    purged = {x["to"] for x in m.get("purged", [])}
    for item in m.get("moved", []):
        if item["to"] in purged:
            continue
        q = Path(item["to"])
        why = None
        if not q.exists():
            why = "隔離先にファイルがない（復元済み、または移動された）"
        elif item.get("keep"):
            # 重複の場合: 残すファイルがまだあり、内容も同じであることが削除の条件
            kp = _keep_ok(item["keep"])
            if kp:
                why = f"残すファイルに問題があるため、これが唯一のコピーかもしれない（{kp}）"
            elif item.get("hash") and full_hash(q) != item["hash"]:
                why = "隔離中のファイルの内容が変わっている"
        (ng if why else ok).append({**item, "why": why} if why else item)
    return ok, ng


def purge(manifest_path: Path, only: set[str], out=print) -> int:
    """確認を通った隔離済みファイル（only = 隔離先パスの集合）を完全に削除する。"""
    m = load_manifest(manifest_path)
    ok, _ = purge_candidates(m)  # 確認中に状況が変わっていないか、もう一度確かめる
    n = 0
    for item in ok:
        if item["to"] not in only:
            continue
        q = Path(item["to"])
        try:
            os.remove(q)
        except PermissionError:
            os.chmod(q, stat.S_IWRITE)  # Windows の読み取り専用属性を外して再試行する
            os.remove(q)
        out(f"削除 {q}")
        m.setdefault("purged", []).append({
            "to": item["to"], "from": item["from"],
            "at": datetime.now(timezone.utc).isoformat(),
        })
        n += 1
    _write_json(Path(manifest_path), m)
    return n
