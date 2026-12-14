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
- purge は、この形式の manifest の、完了した quarantine / link の記録（PURGEABLE_ACTIONS）だけを受け付ける。
  承認は「隔離先・実体 ID」と manifest のダイジェストに結び付ける。1件ごとに削除の直前に、隔離側（隔離フォルダの中、
  リンクを経由しない、同じ実体とハッシュ）と残すファイル（同じ実体と内容）の両方を検証し直す。
- 隔離フォルダは <日時>/data/ に隔離データ、<日時>/manifest.json に記録を置き、名前が衝突しないようにする（再レビュー P0-1）。
- ファイルの移動はすべて「移動先が既にあれば失敗する」方法で行い、別のファイルを上書きしない（再レビュー P0-2）。
- 本文以外のデータ（ADS / xattr）があるものは、ハードリンクでまとめず、自動で purge しない（再レビュー P0-3）。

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

import sys
import tempfile

from .extradata import extra_data
from .hasher import full_hash, same_bytes

MTIME_TOLERANCE = 2.0  # FAT/exFAT の mtime は 2 秒単位のため
MANIFEST_VERSION = 3
QUARANTINE_DIR = ".compacter_quarantine"
DATA_DIR = "data"  # 隔離データはこの下に置く。manifest などの管理用ファイルとは階層を分ける

# 提案として実行できる (kind, action) の組み合わせ。これ以外は拒否する
ALLOWED_ACTIONS = {("junk", "quarantine"), ("duplicate", "quarantine"), ("duplicate", "link"), ("compress", "compress")}
# 隔離フォルダへ移す操作（apply が扱うもの）。圧縮は apply では扱わない
QUARANTINE_ACTIONS = frozenset({"quarantine", "link"})
# 圧縮の提案で実行できる方式とモード（初回は NTFS の LZNT1 を recommended でだけ）
COMPRESS_METHODS = frozenset({"lznt1"})
COMPRESS_MODES = frozenset({"recommended"})
# purge が受け付ける「完了した隔離」の記録の種類。ALLOWED_ACTIONS とは独立させる
# （提案の種類を増やしても、purge で消せるものが勝手に増えないようにする）
PURGEABLE_ACTIONS = frozenset({("junk", "quarantine"), ("duplicate", "quarantine"), ("duplicate", "link")})
RECORD_TYPE = "quarantine"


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


def move_no_overwrite(src: Path, dst: Path) -> None:
    """移動先が既にあれば FileExistsError で失敗する移動（同じドライブ内のみ）。別のファイルを上書きしない。

    - Windows: os.rename は移動先があると失敗する（上書きしない）。
    - それ以外: os.link で移動先に新しい名前を作り（既にあれば失敗する）、元の名前を外す。
      ハードリンクを作れないファイルシステムでは、上書きしないことを保証できないので OSError にする。
    """
    if sys.platform == "win32":
        os.rename(src, dst)
        return
    os.link(src, dst, follow_symlinks=False)
    try:
        os.unlink(src)
    except OSError:
        os.unlink(dst)  # 元の名前を外せなければ、作った名前を外して元の状態に戻す
        raise


def manifest_digest(path: Path) -> str:
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def purge_key(item: dict) -> str:
    return f"{item['to']}|{item.get('to_dev')}|{item.get('to_ino')}"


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
        if kind == "compress":
            # 圧縮は remove / keep を持たない独立した操作。対象は files に入る
            if p.get("remove") or p.get("keep"):
                raise PlanError(f"[{pid}] 圧縮の提案に、消す・残すファイルが指定されている")
            if p.get("obvious"):
                raise PlanError(f"[{pid}] 「明らかに不要」は不要ファイルにしか付けられない")
            if p.get("method") not in COMPRESS_METHODS:
                raise PlanError(f"[{pid}] 実行できない圧縮方式: {p.get('method')}")
            if p.get("mode") not in COMPRESS_MODES:
                raise PlanError(f"[{pid}] このモードでは圧縮を実行しない: {p.get('mode')}")
            if not p.get("files"):
                raise PlanError(f"[{pid}] 対象のファイルがない")
            for f in p["files"]:
                if not f.get("path") or f.get("size") is None or f.get("mtime") is None:
                    raise PlanError(f"[{pid}] 対象のファイルの情報が足りない")
                n = _norm(f["path"])
                if n in seen:
                    raise PlanError(f"同じファイルが複数の提案に含まれている（{seen[n]} と {pid}）: {f['path']}")
                seen[n] = pid
            continue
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
        raise PlanError(f"ある提案で残すファイルが、別の提案の対象（消す・圧縮する）になっている: {sorted(clash)[0]}")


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
            elif p.get("action") == "link":
                extra = extra_data(Path(r["path"]))
                if extra:
                    why = f"本文以外のデータがあるため、ハードリンクでまとめない（{extra}）"
        results[r["path"]] = why
    return results


# ---------------------------------------------------------------- manifest

def _write_json(path: Path, data: dict) -> None:
    """一時ファイルを排他的に作って書き、置き換える（既存のファイルを開いて書き換えない）。"""
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    except BaseException:
        if os.path.exists(tmp):
            os.unlink(tmp)
        raise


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
    target = qdir / DATA_DIR / path.relative_to(root)
    n = 1
    while target.exists():
        target = target.with_name(f"{target.stem}.{n}{target.suffix}")
        n += 1
    return target


def _is_our_link(path: Path, keep_st: os.stat_result) -> bool:
    """path が、残すファイルへのハードリンク（今回作ったもの）かどうか。"""
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        return False
    return stat.S_ISREG(st.st_mode) and _identity(st) == _identity(keep_st)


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
        "version": MANIFEST_VERSION, "record_type": RECORD_TYPE, "root": str(root), "quarantine": str(qdir),
        "created_at": datetime.now(timezone.utc).isoformat(), "dry_run": dry_run,
        "status": "in_progress", "moved": [], "skipped": [], "purged": [],
    }
    root_dev = os.stat(root).st_dev

    def save():
        if not dry_run:
            _write_json(mpath, manifest)

    todo = []
    # 隔離フォルダへ移すのは quarantine / link だけ。圧縮の提案は apply では決して扱わない
    for p in (x for x in plan["proposals"] if x.get("approved") and x.get("action") in QUARANTINE_ACTIONS):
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
            "record_type": RECORD_TYPE, "id": p["id"], "kind": p["kind"], "action": action, "from": path_s, "to": str(target),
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
            move_no_overwrite(path, target)  # 同じドライブ内で、上書きしない移動だけを使う
            tst = os.lstat(target)
            if _identity(tst) != _identity(st):
                rec["status"] = "needs_check"
                save()
                raise RuntimeError("移動の直後に実体が一致しない。手動で確認してください")
            rec["to_dev"], rec["to_ino"] = _identity(tst)
            if rec["hash"] is None:
                rec["hash"] = full_hash(target)  # 不要ファイルは隔離時のハッシュを記録する（purge で照合）
            rec["status"] = "moved"
            save()
            if action == "link":
                keep_p = Path(p["keep"]["path"])
                kst = os.lstat(keep_p)
                orig_mode = stat.S_IMODE(kst.st_mode)
                created = False
                try:
                    os.link(keep_p, path, follow_symlinks=False)  # 元の場所が既にあれば失敗する（上書きしない）
                    created = True
                    rec["link_dev"], rec["link_ino"] = _identity(kst)
                    # 長期保存なので、うっかり書き換えて両方が変わらないよう読み取り専用にする
                    os.chmod(keep_p, orig_mode & ~(stat.S_IWUSR | stat.S_IWGRP | stat.S_IWOTH))
                    rec["keep_orig_mode"] = orig_mode
                except OSError as e:
                    # 今回作ったと確かめられるハードリンクだけを外す。元の場所にある別のファイルには触れない
                    if created and _is_our_link(path, kst):
                        os.unlink(path)
                    try:
                        move_no_overwrite(target, path)
                        rec["status"] = "reverted"
                        rec["why"] = f"ハードリンクを作れないため元に戻した: {e}"
                    except OSError as e2:
                        rec["status"] = "needs_check"
                        rec["why"] = (f"ハードリンクを作れず（{e}）、元の場所にも戻せない（{e2}）。"
                                      f"隔離先 {target} と元の場所の両方を残しています")
                        save()
                        raise RuntimeError(rec["why"])
                    out(f"スキップ [{p['id']}] {path_s}: {rec['why']}")
                    save()
                    continue
            rec["status"] = "done"
            save()
        except OSError as e:
            if rec["status"] == "pending":
                rec["status"] = "error"
            elif rec["status"] == "moved":
                rec["status"] = "needs_check"
            rec["why"] = ("隔離先が別のドライブ" if e.errno == errno.EXDEV else str(e))
            manifest["status"] = "stopped"
            save()
            out(f"中止 [{p['id']}] {path_s}: {rec['why']}（以降の処理は行っていません）")
            break
        except RuntimeError as e:
            if rec["status"] in {"pending", "moved"}:
                rec["status"] = "error" if rec["status"] == "pending" else "needs_check"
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
    root = Path(m["root"])
    if m.get("purged"):
        out(f"注意: 完全に削除済みの {len(m['purged'])} 件は復元できません。")
    purged = {x["to"] for x in m.get("purged", [])}
    restored = 0

    def needs_check(item, why):
        out(f"要確認: {why} {item['from']}")
        if not dry_run:
            item["status"] = "needs_check"
            item["why"] = why
            _write_json(Path(manifest_path), m)

    for item in m.get("moved", []):
        if item["to"] in purged or item.get("status") in {"reverted", "dry-run", "restored"}:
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
        # 戻し先は、走査ルートの中で、パスの途中にリンクがない場所に限る
        if not _within(dst, root) or (dst.parent.exists() and not _no_links_in_path(dst.parent)):
            needs_check(item, "戻し先が走査ルートの外か、途中にリンクがある")
            continue
        keep = item.get("keep")
        our_link = False
        if dst.exists() and item.get("action") == "link" and item.get("link_ino"):
            # apply が作ったハードリンク（残すファイルと同じ実体）かどうかを実体 ID で確かめる
            our_link = _identity_matches(item, os.lstat(dst), "link_dev", "link_ino")
        if dst.exists() and not our_link:
            needs_check(item, "元の場所に別のファイルがあるため、両方を残しました")
            continue
        out(f"{'(dry-run) ' if dry_run else ''}復元 {src} -> {dst}")
        if dry_run:
            restored += 1
            continue
        if our_link:
            # apply が作ったハードリンク（残すファイルと同じ実体）だけを外す。中身は残すファイル側に残っている
            os.unlink(dst)
            if item.get("keep_orig_mode") is not None and keep:
                os.chmod(keep["path"], item["keep_orig_mode"])
        dst.parent.mkdir(parents=True, exist_ok=True)
        try:
            move_no_overwrite(src, dst)  # 確認と移動の間に作られたファイルも上書きしない
        except FileExistsError:
            needs_check(item, "戻す直前に元の場所にファイルが作られたため、両方を残しました")
            continue
        item["status"] = "restored"
        _write_json(Path(manifest_path), m)
        restored += 1
    return restored


# ---------------------------------------------------------------- purge

def _purge_check(item: dict, qdir: Path) -> str | None:
    """1件について、削除してよければ None、だめなら理由。削除の直前にも呼ぶ。"""
    q = Path(item["to"])
    if item.get("record_type") != RECORD_TYPE or (item.get("kind"), item.get("action")) not in PURGEABLE_ACTIONS:
        return "隔離の記録ではない（圧縮などの記録は完全削除の対象外）"
    if item.get("status") != "done":
        return f"完了した隔離の記録ではない（状態: {item.get('status')}）"
    if not item.get("hash") or not item.get("to_ino"):
        return "隔離したときの実体やハッシュの記録がないため、同じファイルか確かめられない"
    if not _within(q, qdir / DATA_DIR) or not _no_links_in_path(q):
        return "隔離フォルダの外を指しているか、パスの途中にリンクがある"
    if not q.exists():
        return "隔離先にファイルがない（復元済み、または移動された）"
    st = os.lstat(q)
    if not stat.S_ISREG(st.st_mode):
        return "通常のファイルではない"
    if not _identity_matches(item, st, "to_dev", "to_ino"):
        return "隔離したときと別の実体になっている"
    if full_hash(q) != item["hash"]:
        return "隔離中のファイルの内容が変わっている"
    if item.get("keep"):
        # 重複の場合: 残すファイルがまだあり、同じ実体で内容も同じであることが削除の条件
        kp = _keep_ok(item["keep"])
        if kp:
            return f"残すファイルに問題があるため、これが唯一のコピーかもしれない（{kp}）"
        if os.path.samefile(q, item["keep"]["path"]):
            return "残すファイルと同じ実体になっている"
        extra = extra_data(q)
        if extra:
            return f"本文以外のデータがあり、消すと失われるため自動では削除しない（{extra}）"
    return None


def purge_candidates(m: dict, manifest_path: Path) -> tuple[list[dict], list[dict]]:
    """(削除してよい項目, 削除しない項目と理由) を返す。"""
    qdir = Path(manifest_path).parent
    purged = {x["to"] for x in m.get("purged", [])}
    items = [x for x in m.get("moved", []) if x["to"] not in purged]

    def refuse_all(why):
        return [], [{**x, "why": why} for x in items if x.get("status") != "restored"]

    if m.get("record_type", RECORD_TYPE) != RECORD_TYPE or Path(manifest_path).name != "manifest.json":
        return refuse_all("隔離の記録ではありません（圧縮などの記録は完全削除の対象外）")
    if m.get("version") != MANIFEST_VERSION:
        return refuse_all("旧形式の記録のため、自動では削除しません（中身を確認して手動で扱ってください）")
    if _norm(m.get("quarantine", "")) != _norm(qdir) or not _no_links_in_path(qdir):
        return refuse_all("記録された隔離フォルダと、manifest の場所が一致しません")

    ok, ng = [], []
    for item in items:
        if item.get("status") in {"restored", "reverted", "dry-run"}:
            continue
        why = _purge_check(item, qdir)
        (ng if why else ok).append({**item, "why": why} if why else item)
    return ok, ng


def purge(manifest_path: Path, only: set[str], expected_digest: str | None = None, out=print) -> int:
    """確認を通った隔離済みファイル（only = purge_key の集合）を完全に削除する。

    expected_digest: 確認を始めたときの manifest のダイジェスト。違えば何もしない。
    """
    manifest_path = Path(manifest_path)
    if expected_digest is not None and manifest_digest(manifest_path) != expected_digest:
        raise PlanError("確認を始めてから記録（manifest）が変わっています。もう一度確認し直してください")
    m = load_manifest(manifest_path)
    if m.get("record_type", RECORD_TYPE) != RECORD_TYPE or manifest_path.name != "manifest.json":
        raise PlanError("隔離の記録（manifest.json）ではないため、完全削除は行いません")
    qdir = manifest_path.parent
    ok, _ = purge_candidates(m, manifest_path)
    n = 0
    for item in ok:
        if purge_key(item) not in only:
            continue
        q = Path(item["to"])
        why = _purge_check(item, qdir)  # 削除の直前に、隔離側と残すファイルの両方を検証し直す
        if why:
            out(f"スキップ: {why} {q}")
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
        _write_json(manifest_path, m)
        n += 1
    return n
