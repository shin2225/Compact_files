# SPDX-License-Identifier: MIT
# Copyright (c) 2026 shin2225
"""破壊的な操作の前の、多段の確認フロー。

基本はすべて「提案」で、この確認を通ったものだけが実行される。
確認は何回聞いてもよい、という方針で、段階ごとに中止できる。

    ステップ1  バックアップの確認（取っていなければ方法を案内して中止）
    ステップ2  消えるもの・理由・残るもの をすべて一覧表示
    ステップ3  リスクが中以上のもの、または残るものがないものを 1件ずつ確認
    ステップ4  件数の入力
    ステップ5  確認文字列の入力（完全削除のときだけ）
"""
from __future__ import annotations

from pathlib import Path
from typing import Callable

from .actions import QUARANTINE_ACTIONS, item_key, validate_plan
from .review import RISK_LABEL, human

Ask = Callable[[str], str]
Out = Callable[[str], None]

BACKUP_ADVICE = """\
  バックアップの例:
    - 外付けドライブやクラウドストレージへ対象フォルダをコピーする
    - Windows: 「ファイル履歴」（別のドライブに保存する設定にする）
      ※ システムの復元ポイントは個人のファイルを戻すものではないので、バックアップの代わりになりません
    - Linux  : rsync -a <対象> <バックアップ先>/ 、btrfs/ZFS のスナップショット
    - macOS  : Time Machine
  バックアップを取ってから、もう一度実行してください。"""


def _bar(out: Out, title: str) -> None:
    out("")
    out("=" * 70)
    out(f"  {title}")
    out("=" * 70)


def render_item(i: int, it: dict) -> list[str]:
    risk = RISK_LABEL.get(it.get("risk", ""), it.get("risk", "?"))
    lines = [
        f"  {i:>3}. 消えるもの : {it['path']}  ({human(it.get('size', 0))})",
        f"       理由       : {it.get('reason', '')}",
        f"       リスク     : {risk}",
    ]
    if it.get("keep") and it.get("action") == "link":
        lines.append(f"       代わりに残る: 同じ場所に {it['keep']} へのハードリンク（中身は同じ）")
    elif it.get("keep"):
        lines.append(f"       代わりに残る: {it['keep']}")
    elif it.get("obvious"):
        lines.append("       代わりに残る: なし（明らかに不要なもの。必要になれば多くは自動で再生成される）")
    else:
        lines.append("       代わりに残る: なし（このファイルの内容は他に残りません）")
    return lines


def needs_individual(it: dict) -> bool:
    """1件ずつ確認するもの: リスクが中以上、または代わりに残るものがない（明らかに不要なものを除く）。"""
    if it.get("risk") in {"medium", "high"}:
        return True
    return not it.get("keep") and not it.get("obvious")


def run(
    items: list[dict],
    action: str,
    reversible: bool,
    ask: Ask = input,
    out: Out = print,
    phrase: "str | Callable[[int], str] | None" = None,
) -> list[dict]:
    """確認を通った items を返す。中止なら空リスト。

    phrase は GitHub のリポジトリ削除のような確認文字列。件数を受け取る関数を渡すと、
    ステップ3で対象を外したあとの実際の件数から確認文字列を作る。"""
    if not items:
        out("対象がありません。")
        return []

    # ステップ1: バックアップ
    _bar(out, f"ステップ1: バックアップの確認")
    if reversible:
        out("  この操作は隔離フォルダへの移動です。undo で元に戻せますが、")
        out("  念のため、大切なデータのバックアップを取っておくことをおすすめします。")
    else:
        out("  !!! この操作はファイルを完全に削除します。元に戻せません。 !!!")
        out("  ゴミ箱にも入りません。必ずバックアップを取ってから進めてください。")
    if ask("  バックアップは取ってありますか? [yes/no] ").strip().lower() not in {"yes", "y"}:
        out(BACKUP_ADVICE)
        out("中止しました。何も変更していません。")
        return []

    # ステップ2: 全件の一覧
    total = sum(it.get("size", 0) for it in items)
    _bar(out, f"ステップ2: {action}の対象 {len(items)} 件（合計 {human(total)}）")
    for i, it in enumerate(items, 1):
        for line in render_item(i, it):
            out(line)
    if ask(f"\n  上の {len(items)} 件を{action}します。一覧を確認しましたか? [yes/no] ").strip().lower() not in {"yes", "y"}:
        out("中止しました。何も変更していません。")
        return []

    # ステップ3: 注意が必要なものを1件ずつ確認
    flagged = [it for it in items if needs_individual(it)]
    selected = list(items)
    if flagged:
        _bar(out, f"ステップ3: 注意が必要な {len(flagged)} 件を1件ずつ確認")
        out("  リスクが中以上のもの、または代わりに残るものがないもの（明らかに不要なものを除く）です。")
        for i, it in enumerate(flagged, 1):
            out("")
            for line in render_item(i, it):
                out(line)
            ans = ask(f"  これを{action}しますか? [yes={action}する / no=対象から外す / quit=全体を中止] ").strip().lower()
            if ans in {"quit", "q"}:
                out("中止しました。何も変更していません。")
                return []
            if ans not in {"yes", "y"}:
                selected.remove(it)
                out("  → 対象から外しました。")
    else:
        _bar(out, "ステップ3: 注意が必要なものはありません")

    if not selected:
        out("対象がすべて外されたため、何もしません。")
        return []

    # ステップ4: 件数の入力
    total = sum(it.get("size", 0) for it in selected)
    _bar(out, f"ステップ4: 最終確認（{len(selected)} 件 / {human(total)}）")
    if ask(f"  {action}する件数を数字で入力してください（{len(selected)}）: ").strip() != str(len(selected)):
        out("件数が一致しないため中止しました。何も変更していません。")
        return []

    # ステップ5: 確認文字列（元に戻せない操作のみ）
    if phrase:
        text = phrase(len(selected)) if callable(phrase) else phrase
        _bar(out, "ステップ5: 元に戻せない操作の最終確認")
        out(f"  {len(selected)} 件のファイルを完全に削除します。この後は取り消せません。")
        out("  続けるには、次の文字列を正確に入力してください（コピー＆ペーストではなく手で打つことを推奨）:")
        out("")
        out(f"      {text}")
        out("")
        if ask("  > ").strip() != text:
            out("確認文字列が一致しないため中止しました。何も変更していません。")
            return []
    return selected


def items_from_plan(plan: dict) -> list[dict]:
    """plan の承認済み提案を、確認フロー用の1ファイル1行の形にする。
    矛盾のある plan は、確認を始める前に PlanError で拒否する。"""
    validate_plan(plan)
    root = Path(plan["root"])

    def rel(p: str) -> str:
        try:
            return str(Path(p).relative_to(root))
        except ValueError:
            return p

    items = []
    for p in plan["proposals"]:
        # 隔離・リンクだけ。圧縮の提案は別の確認フロー（run_compress）で扱う
        if not p.get("approved") or p.get("action") not in QUARANTINE_ACTIONS:
            continue
        for r in p["remove"]:
            items.append({
                "key": item_key(p["id"], p["action"], r["path"]),
                "id": p["id"], "path": rel(r["path"]), "abs_path": r["path"], "size": r["size"],
                "reason": p["reason"], "risk": p["risk"],
                "keep": rel(p["keep"]["path"]) if p.get("keep") else None,
                "action": p["action"], "obvious": bool(p.get("obvious")) and p["kind"] == "junk",
            })
    return items


def purge_phrase(root: str | Path, n: int) -> str:
    """完全削除の確認文字列（GitHub のリポジトリ削除と同じ考え方）。CLI と GUI で共通。"""
    return f"delete {Path(root).name}/{n}"


def items_from_manifest(m: dict, ok: list[dict]) -> list[dict]:
    """purge の候補（purge_candidates の ok）を、確認フロー用の形にする。"""
    root = Path(m["root"])

    def rel(p: str) -> str:
        try:
            return str(Path(p).relative_to(root))
        except ValueError:
            return p

    from .actions import purge_key
    return [{
        "key": purge_key(it),
        "path": f"{rel(it['from'])}（現在は隔離中: {it['to']}）", "rel": rel(it["from"]), "to": it["to"],
        "size": it.get("size", 0), "reason": it.get("reason", ""), "risk": it.get("risk", "high"),
        "keep": rel(it["keep"]["path"]) if it.get("keep") else None,
        "action": it.get("action", "quarantine"), "obvious": it.get("obvious", False),
    } for it in ok]


def validate_web_confirmation(items: list[dict], key: str, req: dict, phrase: str | None) -> list[dict]:
    """GUI から送られた確認内容をサーバー側で検証する（画面の操作だけを信用しない）。

    req: {"selected": [...], "backup": true, "list_checked": true,
          "flagged_confirmed": [...], "count": "N", "phrase": "..."}
    検証を通った items を返す。通らなければ ValueError。
    """
    by_key = {it[key]: it for it in items}
    selected_keys = req.get("selected") or []
    if not selected_keys:
        raise ValueError("対象が選ばれていません")
    unknown = [k for k in selected_keys if k not in by_key]
    if unknown:
        raise ValueError(f"承認されていない対象が含まれています: {unknown[0]}")
    selected = [by_key[k] for k in dict.fromkeys(selected_keys)]
    if req.get("backup") is not True:
        raise ValueError("ステップ1: バックアップの確認が済んでいません")
    if req.get("list_checked") is not True:
        raise ValueError("ステップ2: 一覧の確認が済んでいません")
    confirmed = set(req.get("flagged_confirmed") or [])
    missing = [it[key] for it in selected if needs_individual(it) and it[key] not in confirmed]
    if missing:
        raise ValueError(f"ステップ3: 1件ずつの確認が済んでいないものがあります: {missing[0]}")
    if str(req.get("count", "")).strip() != str(len(selected)):
        raise ValueError("ステップ4: 件数が一致しません")
    if phrase is not None and str(req.get("phrase", "")).strip() != phrase:
        raise ValueError("ステップ5: 確認文字列が一致しません")
    return selected


# ---------------------------------------------------------------- 圧縮（隔離・完全削除とは別の操作）

COMPRESS_NOTES = [
    "圧縮したファイルは、読み書きのたびに CPU を使います（よく使うファイルには向きません）。",
    "ファイルの中身・名前・場所は変わりません。展開（元に戻す）もできます。",
    "圧縮したファイルは、NTFS 以外の環境へコピーすると、ふつうの（圧縮されていない）ファイルになります。",
]


def compress_flagged(it: dict) -> bool:
    """圧縮で1件ずつ確認するもの: リスクが低でないもの。"""
    return it.get("risk") != "low"


def render_compress(i: int, it: dict) -> list[str]:
    return [
        f"  {i:>3}. 圧縮するもの: {it['rel']}  ({human(it['size'])}, 約 {human(it.get('est_saved', 0))} 減の見込み)",
        f"       方式        : {it.get('method_label', it.get('method'))}",
        f"       理由        : {it.get('reason', '')}",
        f"       変わらないもの: 中身・名前・場所（ディスク上のサイズだけが変わります）",
    ]


def run_compress(items: list[dict], ask: Ask = input, out: Out = print) -> list[dict]:
    """圧縮の確認。対象がすべてリスク低なら「バックアップ → 一覧 → 件数」で十分とする（3.9）。
    リスクが低でないものがあれば、件数の前に1件ずつ確認する。確認を通った items を返す。"""
    if not items:
        out("対象がありません。")
        return []
    _bar(out, "ステップ1: バックアップの確認（圧縮）")
    out("  この操作はファイルシステムの透過圧縮です。ファイルを消したり移したりはしません。")
    for n in COMPRESS_NOTES:
        out(f"  - {n}")
    out("  念のため、復元できるバックアップがあることを確かめてから進めてください。")
    if ask("  復元できるバックアップはありますか? [yes/no] ").strip().lower() not in {"yes", "y"}:
        out(BACKUP_ADVICE)
        out("中止しました。何も変更していません。")
        return []

    total = sum(it.get("size", 0) for it in items)
    saved = sum(it.get("est_saved", 0) for it in items)
    _bar(out, f"ステップ2: 圧縮の対象 {len(items)} 件（合計 {human(total)}、約 {human(saved)} 減の見込み）")
    for i, it in enumerate(items, 1):
        for line in render_compress(i, it):
            out(line)
    if ask(f"\n  上の {len(items)} 件を圧縮します。一覧を確認しましたか? [yes/no] ").strip().lower() not in {"yes", "y"}:
        out("中止しました。何も変更していません。")
        return []

    selected = list(items)
    flagged = [it for it in items if compress_flagged(it)]
    if flagged:
        _bar(out, f"ステップ3: 注意が必要な {len(flagged)} 件を1件ずつ確認")
        for i, it in enumerate(flagged, 1):
            for line in render_compress(i, it):
                out(line)
            ans = ask("  これを圧縮しますか? [yes / no=対象から外す / quit=全体を中止] ").strip().lower()
            if ans in {"quit", "q"}:
                out("中止しました。何も変更していません。")
                return []
            if ans not in {"yes", "y"}:
                selected.remove(it)
        if not selected:
            out("対象がすべて外されたため、何もしません。")
            return []

    _bar(out, f"最終確認（{len(selected)} 件）")
    if ask(f"  圧縮する件数を数字で入力してください（{len(selected)}）: ").strip() != str(len(selected)):
        out("件数が一致しないため中止しました。何も変更していません。")
        return []
    return selected


def validate_compress_confirmation(targets: list[dict], req: dict) -> list[dict]:
    """GUI から送られた圧縮の確認内容をサーバー側で検証する。通らなければ ValueError。"""
    by_key = {t["key"]: t for t in targets}
    keys = req.get("selected") or []
    if not keys:
        raise ValueError("対象が選ばれていません")
    unknown = [k for k in keys if k not in by_key]
    if unknown:
        raise ValueError(f"事前検証していない対象が含まれています: {unknown[0]}")
    selected = [by_key[k] for k in dict.fromkeys(keys)]
    if req.get("backup") is not True:
        raise ValueError("ステップ1: バックアップの確認が済んでいません")
    if req.get("list_checked") is not True:
        raise ValueError("ステップ2: 一覧の確認が済んでいません")
    confirmed = set(req.get("flagged_confirmed") or [])
    missing = [t["key"] for t in selected if compress_flagged(t) and t["key"] not in confirmed]
    if missing:
        raise ValueError(f"1件ずつの確認が済んでいないものがあります: {missing[0]}")
    if str(req.get("count", "")).strip() != str(len(selected)):
        raise ValueError("件数が一致しません")
    return selected
