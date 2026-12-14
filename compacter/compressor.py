# SPDX-License-Identifier: MIT
# Copyright (c) 2026 shin2225
"""透過圧縮の実行・元に戻す（展開）・記録（HANDOFF-compress.md 3.1・3.4〜3.6）。

隔離・purge とは完全に別の操作として扱う:
- 対象は plan の kind="compress" の提案の files だけ。remove / keep は使わない。
- 元のパスに対する unlink・truncate・rename・置き換えや、隔離へのフォールバックは一切しない。
  ファイルに対して行うのは「開いたハンドルへの圧縮状態の変更」だけ。
- 記録は隔離の manifest とは別の型（record_type="compress"）・別の場所（compress/<日時>/compress-log.json）に置く。
  purge はこの記録を受け付けない。

流れ:
    prepare()     ユーザーが選んだ対象を事前検証する（全体ハッシュ・実体 ID・状態）。何も変更しない
    確認          confirm.run_compress()（CLI）／ GUI のウィザード。事前検証の結果（targets）に対して承認する
    run()         承認された targets だけを、1件ずつ開いたハンドルで再検証してから圧縮する
    uncompress()  記録をもとに、成功したものだけを展開して元に戻す
"""
from __future__ import annotations

import hashlib
import json
import os
import stat
from datetime import datetime, timezone
from pathlib import Path

from .actions import (QUARANTINE_DIR, MTIME_TOLERANCE, PlanError, _no_links_in_path, _norm, _within, _write_json,
                      item_key, plan_digest, validate_plan)
from .fscompress import Backend, attr_reason, same_path
from .hasher import full_hash

LOG_NAME = "compress-log.json"
LOG_VERSION = 1
RECORD_TYPE = "compress"
COMPRESS_DIR = "compress"  # <隔離フォルダ>/compress/<日時>/compress-log.json
UNDO_MARGIN = 64 * 1024 * 1024  # 展開に必要な空き容量に足す余裕


def compress_items(plan: dict) -> list[dict]:
    """承認済みの圧縮の提案を、1ファイル1行の形にする。矛盾のある plan は PlanError。"""
    validate_plan(plan)
    root = Path(plan["root"])
    items = []
    for p in plan["proposals"]:
        if not p.get("approved") or p.get("kind") != "compress":
            continue
        for f in p["files"]:
            try:
                rel = str(Path(f["path"]).relative_to(root))
            except ValueError:
                rel = f["path"]
            items.append({
                "key": item_key(p["id"], "compress", f["path"]), "id": p["id"], "path": f["path"], "rel": rel,
                "size": f["size"], "mtime": f["mtime"], "dev": f.get("dev"), "ino": f.get("ino"),
                "est_ratio": f.get("est_ratio"), "est_saved": int(f["size"] * (1 - (f.get("est_ratio") or 1))),
                "method": p["method"], "method_label": p.get("method_label", p["method"]),
                "reason": p["reason"], "risk": p.get("risk", "low"),
            })
    return items


def targets_digest(targets: list[dict]) -> str:
    """事前検証した対象（パス・実体 ID・ハッシュ）のダイジェスト。承認をこれに結び付ける。"""
    data = json.dumps([{k: t[k] for k in ("key", "path", "dev", "ino", "size", "hash")} for t in targets],
                      sort_keys=True, ensure_ascii=False).encode()
    return hashlib.sha256(data).hexdigest()


# ---------------------------------------------------------------- 検査

def _check_path(path: Path, root: Path) -> str | None:
    if not _within(path, root):
        return "走査ルートの外にある"
    if not _no_links_in_path(path):
        return "パスの途中にリンク（シンボリックリンクやジャンクション）がある"
    return None


def _check_handle(h, entry: dict, root: Path, backend: Backend) -> str | None:
    """開いたハンドルで、記録と同じ実体・状態かを確かめる。問題がなければ None。"""
    st = h.stat()
    if not stat.S_ISREG(st.st_mode):
        return "通常のファイルではない"
    if entry.get("ino") and (st.st_dev, st.st_ino) != (entry.get("dev"), entry.get("ino")):
        return "走査したときと別の実体に置き換わっている"
    if st.st_nlink != 1:
        return "ハードリンクが複数ある"
    if st.st_size != entry["size"]:
        return "サイズが変わっている"
    if abs(st.st_mtime - entry["mtime"]) > MTIME_TOLERANCE:
        return "更新日時が変わっている"
    fp = h.final_path()
    if fp is not None and (not same_path(fp, entry["path"]) or not _within(fp, root)):
        return "開いた実体のパスが、走査ルートの中の元のパスと一致しない"
    why = backend.probe(Path(entry["path"]), st)
    if why:
        return why
    return None


# ---------------------------------------------------------------- 事前検証

def prepare(plan: dict, backend: Backend, only: set[str] | None = None,
            expected_digest: str | None = None) -> dict:
    """選んだ対象を事前検証する（全体ハッシュ・実体 ID・状態）。何も変更しない。

    返り値: {"targets": [...], "skipped": [...], "digest": targets_digest, "plan_digest": ...}
    """
    if expected_digest is not None and plan_digest(plan) != expected_digest:
        raise PlanError("確認を始めてから plan が変わっています。もう一度確認し直してください")
    root = Path(plan["root"])
    why_backend = backend.unsupported_reason(root)
    if why_backend:
        raise PlanError(f"この環境では圧縮を実行できません: {why_backend}")
    targets, skipped = [], []
    for it in compress_items(plan):
        if only is not None and it["key"] not in only:
            continue
        p = Path(it["path"])
        why = _check_path(p, root)
        state = None
        if why is None:
            try:
                with backend.open(p) as h:
                    why = _check_handle(h, it, root, backend)
                    if why is None:
                        state = h.is_compressed()
                        if state is None:
                            why = "圧縮状態を確かめられない"
                        elif state:
                            why = "既に圧縮されている"
                        else:
                            it = {**it, "hash": h.hash(), "allocated_before": backend.allocated(p)}
            except OSError as e:
                why = f"開けない（使用中、または権限がない）: {e}"
        if why:
            skipped.append({"key": it["key"], "path": it["path"], "rel": it["rel"], "why": why})
        else:
            targets.append(it)
    return {"targets": targets, "skipped": skipped, "digest": targets_digest(targets),
            "plan_digest": plan_digest(plan)}


# ---------------------------------------------------------------- 記録

def _new_logdir(root: Path, base: Path | None = None) -> Path:
    qbase = (Path(base) if base else root / QUARANTINE_DIR) / COMPRESS_DIR
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    d, n = qbase / stamp, 1
    while d.exists():
        d, n = qbase / f"{stamp}-{n}", n + 1
    return d


def load_log(path: Path) -> dict:
    with open(path, encoding="utf-8") as f:
        m = json.load(f)
    if m.get("record_type") != RECORD_TYPE or m.get("version") != LOG_VERSION:
        raise PlanError("圧縮の記録（compress-log.json）ではありません")
    return m


def logs(root: Path, base: Path | None = None) -> list[Path]:
    qbase = (Path(base) if base else Path(root) / QUARANTINE_DIR) / COMPRESS_DIR
    return sorted(qbase.glob(f"*/{LOG_NAME}"), reverse=True)


# ---------------------------------------------------------------- 実行

def run(plan: dict, backend: Backend, targets: list[dict], digest: str,
        expected_plan_digest: str | None = None, log_base: Path | None = None, out=print) -> dict:
    """事前検証して承認された targets だけを圧縮する。

    - targets のダイジェストが承認したときと違えば、何もしない（PlanError）。
    - 記録を先に書く。書けなければ何も始めない。
    - 1件ごとに、開いたハンドルで実体 ID・状態・全体ハッシュを確かめてから、その同じハンドルに圧縮を指示する。
    - 圧縮のあとに状態とハッシュと更新日時を確かめる。確かめられなければ成功にしない。
    - 失敗・中断・ハッシュの不一致があれば、以降を止める。
    """
    if targets_digest(targets) != digest:
        raise PlanError("確認した対象と、実行しようとしている対象が一致しません。もう一度確認し直してください")
    if expected_plan_digest is not None and plan_digest(plan) != expected_plan_digest:
        raise PlanError("確認を始めてから plan が変わっています。もう一度確認し直してください")
    root = Path(plan["root"])
    allowed = {it["key"]: it for it in compress_items(plan)}  # 承認済みの圧縮の提案にあるものだけ
    for t in targets:
        a = allowed.get(t["key"])
        if a is None or not same_path(a["path"], t["path"]) or (a["dev"], a["ino"]) != (t["dev"], t["ino"]):
            raise PlanError(f"承認済みの圧縮の提案にない対象が含まれています: {t.get('path')}")
    why_backend = backend.unsupported_reason(root)
    if why_backend:
        raise PlanError(f"この環境では圧縮を実行できません: {why_backend}")

    ldir = _new_logdir(root, log_base)
    lpath = ldir / LOG_NAME
    log = {
        "version": LOG_VERSION, "record_type": RECORD_TYPE, "root": str(root), "dir": str(ldir),
        "backend": backend.name, "created_at": datetime.now(timezone.utc).isoformat(),
        "status": "in_progress", "files": [],
    }
    ldir.mkdir(parents=True, exist_ok=False)
    _write_json(lpath, log)  # 書けなければここで例外になり、何も変更しない
    log["log_path"] = str(lpath)

    def save():
        _write_json(lpath, log)

    def stop(rec, status, why):
        rec["status"], rec["why"] = status, why
        log["status"] = "stopped"
        save()
        out(f"中止 {rec['path']}: {why}（以降の処理は行っていません）")

    for t in targets:
        path = Path(t["path"])
        rec = {
            "record_type": RECORD_TYPE, "key": t["key"], "id": t["id"], "path": t["path"],
            "method": t["method"], "size": t["size"], "mtime": t["mtime"], "dev": t["dev"], "ino": t["ino"],
            "hash": t["hash"], "compressed_before": False, "allocated_before": t.get("allocated_before"),
            "status": "pending",
        }
        log["files"].append(rec)
        save()  # 変更する前に「これから圧縮する」ことを記録する
        why = _check_path(path, root)
        if why:
            rec["status"], rec["why"] = "unchanged", why
            save()
            out(f"スキップ {t['path']}: {why}")
            continue
        try:
            h = backend.open(path)
        except OSError as e:
            rec["status"], rec["why"] = "unchanged", f"開けない（使用中、または権限がない）: {e}"
            save()
            out(f"スキップ {t['path']}: {rec['why']}")
            continue
        try:
            with h:
                why = _check_handle(h, t, root, backend)
                if why is None and h.is_compressed() is not False:
                    why = "圧縮状態を確かめられない、または既に圧縮されている"
                if why is None and h.hash() != t["hash"]:
                    stop(rec, "unchanged", "確認したときと内容が違う（ハッシュが一致しない）")
                    break
                if why:
                    rec["status"], rec["why"] = "unchanged", why
                    save()
                    out(f"スキップ {t['path']}: {why}")
                    continue
                before = h.stat()
                h.freeze_times()
                rec["status"] = "compressing"
                save()
                try:
                    h.set_compressed(True)
                except OSError as e:
                    state = h.is_compressed()
                    if state is False:
                        stop(rec, "unchanged", f"圧縮できなかった（ファイルは変わっていません）: {e}")
                    else:
                        stop(rec, "needs_check", f"圧縮の途中で失敗し、状態が分からない: {e}")
                    break
                state = h.is_compressed()
                after = h.stat()
                problems = []
                if state is not True:
                    problems.append("圧縮されたことを確かめられない")
                if h.hash() != t["hash"]:
                    problems.append("圧縮の前後で内容のハッシュが一致しない")
                if (after.st_dev, after.st_ino, after.st_size) != (before.st_dev, before.st_ino, before.st_size):
                    problems.append("実体 ID かサイズが変わった")
                if abs(after.st_mtime - before.st_mtime) > MTIME_TOLERANCE:
                    problems.append("更新日時が変わった")
                if problems:
                    stop(rec, "needs_check", "、".join(problems))
                    break
            rec["allocated_after"] = backend.allocated(path)
            rec["status"] = "done"
            rec["at"] = datetime.now(timezone.utc).isoformat()
            save()
            out(f"圧縮 {t['path']}")
        except BaseException as e:  # 中断（Ctrl+C）や想定外の失敗。状態が分からないので要確認にする
            if rec["status"] in {"pending", "compressing"}:
                rec["status"] = "needs_check" if rec["status"] == "compressing" else "unchanged"
            rec["why"] = f"中断または想定外の失敗: {e!r}"
            log["status"] = "stopped"
            save()
            raise
    if log["status"] == "in_progress":
        log["status"] = "complete"
    save()
    out(f"記録: {lpath}")
    return log


def summary(log: dict) -> dict:
    by = {}
    for r in log.get("files", []):
        by[r["status"]] = by.get(r["status"], 0) + 1
    done = [r for r in log.get("files", []) if r["status"] == "done"]
    measured = [r for r in done if r.get("allocated_before") is not None and r.get("allocated_after") is not None]
    return {
        "done": by.get("done", 0), "unchanged": by.get("unchanged", 0), "needs_check": by.get("needs_check", 0),
        "pending": by.get("pending", 0) + by.get("compressing", 0), "restored": by.get("restored", 0),
        # 実測（ファイル単位のディスク上のサイズの変化）。測れなかったものは数えない
        "measured_files": len(measured),
        "measured_saved": sum(r["allocated_before"] - r["allocated_after"] for r in measured),
    }


# ---------------------------------------------------------------- 元に戻す（展開）

def uncompress(log_path: Path, backend: Backend, only: set[str] | None = None,
               dry_run: bool = False, out=print) -> int:
    """記録をもとに、圧縮に成功したもの（done）だけを展開して元に戻す。

    実体 ID・全体ハッシュ・圧縮状態を確かめてから、開いた同じハンドルで展開する。
    状態を確かめられないもの、done 以外のものは自動では戻さない。展開に必要な空き容量も確かめる。
    """
    log_path = Path(log_path)
    log = load_log(log_path)
    if log_path.name != LOG_NAME or not same_path(log.get("dir", ""), log_path.parent):
        raise PlanError("記録の場所が、記録に書かれた場所と一致しません")
    root = Path(log["root"])
    n = 0
    for rec in log["files"]:
        if only is not None and rec["key"] not in only:
            continue
        if rec["status"] != "done":
            if rec["status"] not in {"restored", "unchanged"}:
                out(f"要確認: 状態が「{rec['status']}」のため自動では戻しません {rec['path']}")
            continue
        path = Path(rec["path"])
        why = _check_path(path, root)
        if why:
            out(f"スキップ {rec['path']}: {why}")
            continue
        try:
            h = backend.open(path)
        except OSError as e:
            out(f"スキップ {rec['path']}: 開けない（使用中、または権限がない）: {e}")
            continue
        with h:
            st = h.stat()
            if (st.st_dev, st.st_ino) != (rec["dev"], rec["ino"]) or not stat.S_ISREG(st.st_mode):
                out(f"スキップ {rec['path']}: 圧縮したときと別の実体になっている")
                continue
            if h.is_compressed() is not True:
                out(f"スキップ {rec['path']}: 圧縮されていることを確かめられない")
                continue
            if h.hash() != rec["hash"]:
                out(f"要確認 {rec['path']}: 圧縮したあとに内容が変わっているため、自動では戻しません")
                continue
            free = backend.free_space(path.parent)
            alloc = backend.allocated(path) or 0
            if free is None or free < rec["size"] - alloc + UNDO_MARGIN:
                out(f"スキップ {rec['path']}: 展開に必要な空き容量が足りない、または確かめられない")
                continue
            out(f"{'(dry-run) ' if dry_run else ''}展開 {rec['path']}")
            if dry_run:
                n += 1
                continue
            before = h.stat()
            h.freeze_times()
            rec["status"] = "uncompressing"
            _write_json(log_path, log)
            try:
                h.set_compressed(False)
            except OSError as e:
                rec["status"] = "done" if h.is_compressed() is True else "needs_check"
                rec["why"] = f"展開に失敗: {e}"
                _write_json(log_path, log)
                out(f"中止 {rec['path']}: {rec['why']}")
                break
            problems = []
            if h.is_compressed() is not False:
                problems.append("展開されたことを確かめられない")
            if h.hash() != rec["hash"]:
                problems.append("展開の前後で内容のハッシュが一致しない")
            if abs(h.stat().st_mtime - before.st_mtime) > MTIME_TOLERANCE:
                problems.append("更新日時が変わった")
            if problems:
                rec["status"], rec["why"] = "needs_check", "、".join(problems)
                _write_json(log_path, log)
                out(f"中止 {rec['path']}: {rec['why']}")
                break
        rec["status"] = "restored"
        rec["restored_at"] = datetime.now(timezone.utc).isoformat()
        _write_json(log_path, log)
        n += 1
    return n


def check_log(log_path: Path, backend: Backend) -> list[dict]:
    """記録の各ファイルの、今の状態を読み取りだけで確かめる（中断や再起動のあとに使う）。"""
    log = load_log(log_path)
    root = Path(log["root"])
    out = []
    for rec in log["files"]:
        path = Path(rec["path"])
        now = {"path": rec["path"], "status": rec["status"], "why": rec.get("why")}
        why = _check_path(path, root)
        if why:
            now["current"] = why
        else:
            try:
                st = os.stat(path, follow_symlinks=False)
                now["same_file"] = (st.st_dev, st.st_ino) == (rec["dev"], rec["ino"])
                attrs = getattr(st, "st_file_attributes", None)
                now["compressed"] = None if attrs is None else bool(attrs & 0x800)
                now["attr_note"] = attr_reason(attrs or 0)
                now["hash_ok"] = full_hash(path) == rec["hash"]
                now["allocated"] = backend.allocated(path)
            except OSError as e:
                now["current"] = f"読めない: {e}"
        out.append(now)
    return out


def is_compress_log(path: Path) -> bool:
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f).get("record_type") == RECORD_TYPE
    except (OSError, ValueError):
        return False


__all__ = ["compress_items", "prepare", "run", "uncompress", "check_log", "load_log", "logs", "summary",
           "targets_digest", "LOG_NAME", "RECORD_TYPE", "_norm"]
