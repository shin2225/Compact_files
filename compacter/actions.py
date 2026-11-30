# SPDX-License-Identifier: MIT
# Copyright (c) 2026 shin2225
"""apply / undo / purge。

- apply : 承認された提案を再検証し、隔離フォルダへ「移動」する（undo で戻せる）。
- undo  : manifest をもとに、隔離したファイルを元の場所へ戻す。
- purge : 隔離済みのファイルを完全に削除する。ファイルを消せるのはこれだけ。

安全のための約束（レビュー Issue #1 の P0 を反映）:
- 実行できる「種類と操作」の組み合わせは ALLOWED_ACTIONS だけ。未知・欠落・矛盾があれば、何も変更する前に拒否する。
- 確認のキーは「提案 ID・操作・パス」（item_key）。plan のダイジェストで、確認中に plan が変わっていないかを確かめる。
- 走査時の実体 ID（dev, inode）、サイズ、mtime、パスの途中にリンクがないことを確かめてから動かす。
  移動は同じドライブ内の rename だけで行い、移動の直後にも実体 ID を確かめる。
- manifest は処理の前に作り、1件ごとに状態（pending → done / error / reverted）を書き込む。書けなければ始めない。
- purge は、この形式の manifest の、完了した quarantine / link の記録だけを受け付ける。
  隔離先フォルダの中にあること、リンクを経由しないこと、隔離時と同じ実体とハッシュであることを、削除の直前に確かめる。

ここにある関数は確認のやり取りを行わない。確認は confirm.py が担当し、確認を通った item_key だけをここに渡す。
"""
from __future__ import annotations

import errno
import hashlib
import json
import os
import stat
from datetime import datetime, timezone
from pathlib import Path

from .hasher import full_hash, same_bytes

MTIME_TOLERANCE = 2.0  # FAT/exFAT の mtime は 2 秒単位のため
MANIFEST_VERSION = 2
QUARANTINE_DIR = ".compacter_quarantine"

# 実行できる (kind, action) の組み合わせ。これ以外は拒否する
ALLOWED_ACTIONS = {("junk", "quarantine"), ("duplicate", "quarantine"), ("duplicate", "link")}


class PlanError(ValueError):
    """plan の内容に問題があり、何も変更せずに中止したことを表す。"""


# ---------------------------------------------------------------- 共通の検査

def item_key(pid: str, action: str, path: str) -> str:
    return f"{pid}|{action}|{path}"


def plan_digest(plan: dict) -> str:
    """plan の内容のダイジェスト。確認を始めてから実行するまでに plan が変わっていないかを確かめる。"""
    data = json.dumps(plan, sort_keys=True, ensure_ascii=False).encode()
    return hashlib.sha256(data).hexdigest()


def _norm(p: str | Path) -> str:
    return os.path.normcase(os.path.abspath(str(p)))


def _within(path: str | Path, base: str | Path) -> bool:
    p, b = _norm(path), _norm(base).rstrip(os.sep) + os.sep
    return p.startswith(b)


def _no_links_in_path(path: str | Path) -> bool:
    """パスの途中（親を含む）にシンボリックリンクやジャンクションがないか。"""
    return _norm(os.path.realpath(path)) == _norm(path)


def _identity(st: os.stat_result) -> tuple[int, int]:
    return (st.st_dev, st.st_ino)


def _identity_matches(entry: dict, st: os.stat_result, dev_key="dev", ino_key="ino") -> bool:
    ino = entry.get(ino_key)
    if not ino:  # inode が取れない環境（記録が 0 / なし）では、他の検査に任せる
        return True
    return (st.st_dev, st.st_ino) == (entry.get(dev_key), ino)


def _unchanged(entry: dict, root: Path | None = None) -> str | None:
    """問題がなければ None、あれば理由を返す。"""
    p = Path(entry["path"])
    if root is not None and not _within(p, root):
        return "走査ルートの外にある"
    try:
        st = os.lstat(p)
    except FileNotFoundError:
        return "ファイルが見つからない"
    if not stat.S_ISREG(st.st_mode):
        return "通常のファイルではなくなっている"
    if not _no_links_in_path(p):
        return "パスの途中にリンク（シンボリックリンクやジャンクション）がある"
    if not _identity_matches(entry, st):
        return "走査したときと別の実体に置き換わっている"
    if st.st_size != entry["size"]:
        return "サイズが変わっている"
    if abs(st.st_mtime - entry["mtime"]) > MTIME_TOLERANCE:
        return "更新日時が変わっている"
    return None


def _keep_ok(keep: dict, root: Path | None = None) -> str | None:
    why = _unchanged(keep, root)
    if why is None and full_hash(Path(keep["path"])) != keep["hash"]:
        why = "内容が変わっている"
    return why


def validate_plan(plan: dict) -> None:
    """承認済みの提案に、実行してはいけない矛盾がないかを確かめる。問題があれば PlanError。"""
    seen: dict[str, str] = {}
    keeps: set[str] = set()
    approved = [p for p in plan.get("proposals", []) if p.get("approved")]
    for p in approved:
        kind, action, pid = p.get("kind"), p.get("action"), p.get("id")
        if not pid or (kind, action) not in ALLOWED_ACTIONS:
            raise PlanError(f"[{pid}] 実行できない種類と操作の組み合わせ: {kind} / {action}")
        if not p.get("remove"):
            raise PlanError(f"[{pid}] 対象のファイルがない")
        if p.get("obvious") and kind != "junk":
            raise PlanError(f"[{pid}] 「明らかに不要」は不要ファイルにしか付けられない")
        if kind == "duplicate":
            keep = p.get("keep")
            if not keep or not keep.get("hash") or not keep.get("path"):
                raise PlanError(f"[{pid}] 重複なのに残すファイルの情報がない")
            keeps.add(_norm(keep["path"]))
        elif p.get("keep"):
            raise PlanError(f"[{pid}] 不要ファイルに残すファイルが指定されている")
        for r in p["remove"]:
            if kind == "duplicate" and r.get("hash") != p["keep"]["hash"]:
                raise PlanError(f"[{pid}] 残すファイルとハッシュが一致しない: {r.get('path')}")
            n = _norm(r["path"])
            if n in seen:
                raise PlanError(f"同じファイルが複数の提案に含まれている（{seen[n]} と {pid}）: {r['path']}")
            seen[n] = pid
            if p.get("keep") and n == _norm(p["keep"]["path"]):
                raise PlanError(f"[{pid}] 消すファイルと残すファイルが同じ: {r['path']}")
    clash = keeps & set(seen)
    if clash:
        raise PlanError(f"ある提案で残すファイルが、別の提案で消す対象になっている: {sorted(clash)[0]}")


def verify(p: dict, root: Path | None = None, byte_compare: bool = False) -> dict[str, str | None]:
    """remove の各パスについて、処理してよい（None）か、スキップする理由かを返す。"""
    results: dict[str, str | None] = {}
    keep = p.get("keep")
    keep_problem = _keep_ok(keep, root) if keep else None
    for r in p["remove"]:
        if keep_problem:
            results[r["path"]] = f"残すファイルに問題あり: {keep_problem}"
            continue
        why = _unchanged(r, root)
        if why is None and keep:
            if full_hash(Path(r["path"])) != r["hash"]:
                why = "内容が変わっている"
            elif os.path.samefile(r["path"], keep["path"]):
                why = "残すファイルと同じ実体（ハードリンク）"
            elif byte_compare and not same_bytes(Path(r["path"]), Path(keep["path"])):
                why = "1バイトずつの比較で一致しない"
        results[r["path"]] = why
    return results


# ---------------------------------------------------------------- manifest

def _write_json(path: Path, data: dict) -> None:
    tmp = path.with_name(path.name + ".tmp-write")
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)


def load_manifest(path: Path) -> dict:
    with open(path, encoding="utf-8") as f:
        return json.load(f)


def _new_qdir(base: Path) -> Path:
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    qdir, n = base / stamp, 1
    while qdir.exists():
        qdir, n = base / f"{stamp}-{n}", n + 1
    return qdir


def _quarantine_target(path: Path, root: Path, qdir: Path) -> Path:
    target = qdir / path.relative_to(root)
    n = 1
    while target.exists():
        target = target.with_name(f"{target.stem}.{n}{target.suffix}")
        n += 1
    return target


# ---------------------------------------------------------------- apply

def apply_plan(
    plan: dict,
    quarantine: Path | None = None,
    byte_compare: bool = False,
    dry_run: bool = False,
    only: set[str] | None = None,
    expected_digest: str | None = None,
    out=print,
) -> dict:
    """承認済み（かつ only の item_key に含まれる）ファイルを隔離フォルダへ移動する。

    plan に矛盾があれば PlanError を出し、何も変更しない。
    """
    if expected_digest is not None and plan_digest(plan) != expected_digest:
        raise PlanError("確認を始めてから plan が変わっています。もう一度確認し直してください")
    validate_plan(plan)
    root = Path(plan["root"])
    qbase = Path(quarantine) if quarantine else root / QUARANTINE_DIR
    qdir = _new_qdir(qbase)
    mpath = qdir / "manifest.json"
    manifest = {
        "version": MANIFEST_VERSION, "root": str(root), "quarantine": str(qdir),
        "created_at": datetime.now(timezone.utc).isoformat(), "dry_run": dry_run,
        "status": "in_progress", "moved": [], "skipped": [], "purged": [],
    }
    root_dev = os.stat(root).st_dev

    def save():
        if not dry_run:
            _write_json(mpath, manifest)

    todo = []
    for p in (x for x in plan["proposals"] if x.get("approved")):
        for path_s, why in verify(p, root, byte_compare).items():
            if only is not None and item_key(p["id"], p["action"], path_s) not in only:
                continue
            if why is None and _within(path_s, qbase):
                why = "隔離フォルダの中にある"
            if why:
                manifest["skipped"].append({"id": p["id"], "path": path_s, "why": why})
                out(f"スキップ [{p['id']}] {path_s}: {why}")
            else:
                todo.append((p, path_s))

    if not todo:
        manifest["status"] = "nothing"
        return manifest

    if not dry_run:
        # 先に manifest を書けることを確かめる。書けなければ何も始めない
        qdir.mkdir(parents=True, exist_ok=False)
        if os.stat(qdir).st_dev != root_dev:
            raise PlanError("隔離フォルダが走査ルートと別のドライブにあります。同じドライブ内を指定してください")
        save()
        manifest["manifest_path"] = str(mpath)

    for p, path_s in todo:
        path = Path(path_s)
        action = p["action"]
        src = next(r for r in p["remove"] if r["path"] == path_s)
        target = _quarantine_target(path, root, qdir)
        label = "隔離してハードリンクに置き換え" if action == "link" else "隔離"
        out(f"{'(dry-run) ' if dry_run else ''}{label} {path_s} -> {target}")
        rec = {
            "id": p["id"], "kind": p["kind"], "action": action, "from": path_s, "to": str(target),
            "size": src["size"], "mtime": src["mtime"], "hash": src.get("hash"),
            "dev": src.get("dev"), "ino": src.get("ino"),
            "reason": p["reason"], "risk": p["risk"], "keep": p.get("keep"),
            "keep_orig_mode": None, "obvious": p.get("obvious", False), "status": "pending",
        }
        manifest["moved"].append(rec)
        if dry_run:
            rec["status"] = "dry-run"
            continue
        save()  # 動かす前に「これから動かす」ことを記録する
        try:
            st = os.lstat(path)
            if not _identity_matches(src, st) or not stat.S_ISREG(st.st_mode):
                raise RuntimeError("移動の直前に別の実体へ置き換わった")
            target.parent.mkdir(parents=True, exist_ok=True)
            os.rename(path, target)  # 同じドライブ内の rename だけを使う（コピーと削除はしない）
            tst = os.lstat(target)
            if _identity(tst) != _identity(st):
                rec["status"] = "needs_check"
                save()
                raise RuntimeError("移動の直後に実体が一致しない。手動で確認してください")
            rec["to_dev"], rec["to_ino"] = _identity(tst)
            if rec["hash"] is None:
                rec["hash"] = full_hash(target)  # 不要ファイルは隔離時のハッシュを記録する（purge で照合）
            if action == "link":
                keep_p = Path(p["keep"]["path"])
                orig_mode = stat.S_IMODE(os.stat(keep_p).st_mode)
                try:
                    os.link(keep_p, path)
                    # 長期保存なので、うっかり書き換えて両方が変わらないよう読み取り専用にする
                    os.chmod(keep_p, orig_mode & ~(stat.S_IWUSR | stat.S_IWGRP | stat.S_IWOTH))
                    rec["keep_orig_mode"] = orig_mode
                except OSError as e:
                    if path.exists():
                        os.remove(path)  # 途中までできたハードリンクだけを外す
                    os.rename(target, path)
                    rec["status"] = "reverted"
                    rec["why"] = f"ハードリンクを作れないため元に戻した: {e}"
                    out(f"スキップ [{p['id']}] {path_s}: {rec['why']}")
                    save()
                    continue
            rec["status"] = "done"
            save()
        except OSError as e:
            if rec["status"] == "pending":
                rec["status"] = "error"
            rec["why"] = ("隔離先が別のドライブ" if e.errno == errno.EXDEV else str(e))
            manifest["status"] = "stopped"
            save()
            out(f"中止 [{p['id']}] {path_s}: {rec['why']}（以降の処理は行っていません）")
            break
        except RuntimeError as e:
            if rec["status"] == "pending":
                rec["status"] = "error"
            rec["why"] = str(e)
            manifest["status"] = "stopped"
            save()
            out(f"中止 [{p['id']}] {path_s}: {e}（以降の処理は行っていません）")
            break
    if manifest["status"] == "in_progress":
        manifest["status"] = "complete"
    save()
    if not dry_run:
        out(f"manifest: {mpath}")
    return manifest


# ---------------------------------------------------------------- undo

def undo(manifest_path: Path, dry_run: bool = False, out=print) -> int:
    m = load_manifest(manifest_path)
    qdir = Path(manifest_path).parent
    if m.get("purged"):
        out(f"注意: 完全に削除済みの {len(m['purged'])} 件は復元できません。")
    purged = {x["to"] for x in m.get("purged", [])}
    restored = 0
    for item in m.get("moved", []):
        if item["to"] in purged or item.get("status") in {"reverted", "dry-run"}:
            continue
        if item.get("status") not in {None, "done"}:
            out(f"要確認: 状態が「{item.get('status')}」のため自動では戻しません {item['from']}")
            continue
        src, dst = Path(item["to"]), Path(item["from"])
        if not _within(src, qdir) or not src.exists() or not _no_links_in_path(src):
            out(f"スキップ: 隔離先にない、または隔離フォルダの外を指している {src}")
            continue
        if item.get("to_ino") and not _identity_matches(item, os.lstat(src), "to_dev", "to_ino"):
            out(f"スキップ: 隔離したときと別の実体になっている {src}")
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
            os.rename(src, dst)
            item["status"] = "restored"
            _write_json(Path(manifest_path), m)
        restored += 1
    return restored


# ---------------------------------------------------------------- purge

def purge_candidates(m: dict, manifest_path: Path) -> tuple[list[dict], list[dict]]:
    """(削除してよい項目, 削除しない項目と理由) を返す。"""
    qdir = Path(manifest_path).parent
    purged = {x["to"] for x in m.get("purged", [])}
    items = [x for x in m.get("moved", []) if x["to"] not in purged]

    def refuse_all(why):
        return [], [{**x, "why": why} for x in items if x.get("status") != "restored"]

    if m.get("version") != MANIFEST_VERSION:
        return refuse_all("旧形式の記録のため、自動では削除しません（中身を確認して手動で扱ってください）")
    if _norm(m.get("quarantine", "")) != _norm(qdir) or not _no_links_in_path(qdir):
        return refuse_all("記録された隔離フォルダと、manifest の場所が一致しません")

    ok, ng = [], []
    for item in items:
        if item.get("status") in {"restored", "reverted", "dry-run"}:
            continue
        q = Path(item["to"])
        why = None
        if item.get("status") != "done" or (item.get("kind"), item.get("action")) not in ALLOWED_ACTIONS:
            why = f"完了した隔離の記録ではない（状態: {item.get('status')}）"
        elif not item.get("hash") or not item.get("to_ino"):
            why = "隔離したときの実体やハッシュの記録がないため、同じファイルか確かめられない"
        elif not _within(q, qdir) or not _no_links_in_path(q):
            why = "隔離フォルダの外を指しているか、パスの途中にリンクがある"
        elif not q.exists():
            why = "隔離先にファイルがない（復元済み、または移動された）"
        else:
            st = os.lstat(q)
            if not stat.S_ISREG(st.st_mode):
                why = "通常のファイルではない"
            elif not _identity_matches(item, st, "to_dev", "to_ino"):
                why = "隔離したときと別の実体になっている"
            elif full_hash(q) != item["hash"]:
                why = "隔離中のファイルの内容が変わっている"
            elif item.get("keep"):
                # 重複の場合: 残すファイルがまだあり、内容も同じであることが削除の条件
                kp = _keep_ok(item["keep"])
                if kp:
                    why = f"残すファイルに問題があるため、これが唯一のコピーかもしれない（{kp}）"
                elif os.path.samefile(q, item["keep"]["path"]):
                    why = "残すファイルと同じ実体になっている"
        (ng if why else ok).append({**item, "why": why} if why else item)
    return ok, ng


def purge(manifest_path: Path, only: set[str], out=print) -> int:
    """確認を通った隔離済みファイル（only = 隔離先パスの集合）を完全に削除する。"""
    m = load_manifest(manifest_path)
    ok, _ = purge_candidates(m, manifest_path)  # 確認中に状況が変わっていないか、もう一度確かめる
    n = 0
    for item in ok:
        if item["to"] not in only:
            continue
        q = Path(item["to"])
        st = os.lstat(q)
        if not _identity_matches(item, st, "to_dev", "to_ino"):  # 削除の直前にもう一度
            out(f"スキップ: 削除の直前に別の実体になった {q}")
            continue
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
        _write_json(Path(manifest_path), m)
        n += 1
    return n
