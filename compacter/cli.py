"""コマンドライン: scan → review → apply（→ undo）。"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

from . import confirm
from .actions import apply_plan, load_manifest, purge, purge_candidates, undo
from .confirm import items_from_plan
from .plan import build_plan, load_plan, save_plan
from .review import describe, human, interactive_review, summary


def _fix_console_encoding() -> None:
    # Windows の古いコンソール（cp932 など）で日本語やパスが文字化けして落ちないようにする
    for s in (sys.stdout, sys.stderr):
        try:
            s.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, ValueError):
            pass


def cmd_scan(a) -> int:
    plan = build_plan(Path(a.root), prefer=[Path(p) for p in a.prefer],
                      include_junk=not a.no_junk, include_duplicates=not a.no_dup,
                      recent_hours=a.recent_hours, min_dup_size=a.min_size)
    save_plan(plan, Path(a.out))
    st = plan["stats"]
    print(f"走査: {st['files_scanned']} ファイル / 提案: {st['proposals']} 件 / "
          f"すべて承認した場合の削減: {human(st['bytes_saved_if_all'])}")
    if plan["errors"]:
        print(f"読めなかったもの: {len(plan['errors'])} 件（plan の errors を参照）")
    print(f"提案を保存しました: {a.out}（ファイルは変更していません）")
    print("ヒント: 整理を実行する前に、対象フォルダのバックアップを取っておくと安心です。")
    print(f"次: python -m compacter review {a.out}")
    return 0


def cmd_show(a) -> int:
    plan = load_plan(Path(a.plan))
    for p in plan["proposals"]:
        mark = "✔ " if p.get("approved") else "  "
        print(mark + describe(p, plan["root"]).replace("\n", "\n  ") + "\n")
    print(summary(plan))
    return 0


def cmd_review(a) -> int:
    plan = load_plan(Path(a.plan))
    risks = set(a.risk.split(",")) if a.risk else None
    try:
        interactive_review(plan, risk_filter=risks)
    finally:
        save_plan(plan, Path(a.plan))
    print(f"承認結果を保存しました: {a.plan}")
    print(f"次（確認だけ）: python -m compacter apply {a.plan} --dry-run")
    return 0


def cmd_apply(a) -> int:
    plan = load_plan(Path(a.plan))
    items = items_from_plan(plan)
    if not items:
        print("承認済みの提案がありません。先に review を実行してください。")
        return 1
    if a.dry_run:
        apply_plan(plan, quarantine=Path(a.quarantine) if a.quarantine else None,
                   byte_compare=a.byte_compare, dry_run=True)
        print("\n(dry-run) 何も変更していません。")
        return 0
    selected = confirm.run(items, action="隔離", reversible=True)
    if not selected:
        return 1
    m = apply_plan(plan, quarantine=Path(a.quarantine) if a.quarantine else None,
                   byte_compare=a.byte_compare, only={it["abs_path"] for it in selected})
    print(f"\n隔離: {len(m['moved'])} 件 / スキップ: {len(m['skipped'])} 件")
    if m.get("manifest_path"):
        print("ファイルはまだ消えていません。隔離フォルダに移しただけです。")
        print(f"  元に戻す : python -m compacter undo \"{m['manifest_path']}\"")
        print(f"  完全削除 : python -m compacter purge \"{m['manifest_path']}\"（しばらく様子を見てからを推奨）")
    return 0


def cmd_undo(a) -> int:
    n = undo(Path(a.manifest), dry_run=a.dry_run)
    print(f"復元: {n} 件")
    return 0


def cmd_purge(a) -> int:
    m = load_manifest(Path(a.manifest))
    ok, ng = purge_candidates(m)
    for it in ng:
        print(f"削除しません: {it['to']}\n  理由: {it['why']}")
    if not ok:
        print("完全に削除できる対象はありません。")
        return 1
    root = Path(m["root"])

    def rel(p):
        try:
            return str(Path(p).relative_to(root))
        except ValueError:
            return p

    items = [{
        "path": f"{rel(it['from'])}（現在は隔離中: {it['to']}）", "to": it["to"],
        "size": it.get("size", 0), "reason": it.get("reason", ""), "risk": it.get("risk", "high"),
        "keep": rel(it["keep"]["path"]) if it.get("keep") else None,
    } for it in ok]
    selected = confirm.run(items, action="完全削除", reversible=False,
                           phrase=lambda n: f"delete {root.name}/{n}")
    if not selected:
        return 1
    n = purge(Path(a.manifest), only={it["to"] for it in selected})
    print(f"\n完全に削除しました: {n} 件")
    return 0


def main(argv: list[str] | None = None) -> int:
    _fix_console_encoding()
    ap = argparse.ArgumentParser(prog="compacter", description="重複・不要ファイルの検出と、確認したうえでの整理")
    sub = ap.add_subparsers(dest="cmd", required=True)

    s = sub.add_parser("scan", help="走査して提案を作る（読み取りのみ）")
    s.add_argument("root")
    s.add_argument("-o", "--out", default="compacter-plan.json")
    s.add_argument("--prefer", action="append", default=[], help="重複時に優先して残すディレクトリ（複数指定可）")
    s.add_argument("--no-junk", action="store_true", help="不要ファイルの検出をしない")
    s.add_argument("--no-dup", action="store_true", help="重複の検出をしない")
    s.add_argument("--recent-hours", type=float, default=24.0, help="これより最近の更新はリスクを上げる")
    s.add_argument("--min-size", type=int, default=1, help="重複検出の対象にする最小サイズ（バイト）")
    s.set_defaults(func=cmd_scan)

    s = sub.add_parser("show", help="提案を一覧表示する")
    s.add_argument("plan")
    s.set_defaults(func=cmd_show)

    s = sub.add_parser("review", help="提案を1件ずつ確認して承認する")
    s.add_argument("plan")
    s.add_argument("--risk", help="確認するリスクを絞る（例: low,medium）")
    s.set_defaults(func=cmd_review)

    s = sub.add_parser("apply", help="承認済みの提案を再検証し、隔離フォルダへ移動する（undo で戻せる）")
    s.add_argument("plan")
    s.add_argument("--dry-run", action="store_true", help="何もせず、実行内容だけを表示する")
    s.add_argument("--quarantine", help="隔離先（既定: <root>/.compacter_quarantine）")
    s.add_argument("--byte-compare", action="store_true", help="重複を1バイトずつ比較して最終確認する")
    s.set_defaults(func=cmd_apply)

    s = sub.add_parser("undo", help="隔離したファイルを元に戻す")
    s.add_argument("manifest")
    s.add_argument("--dry-run", action="store_true")
    s.set_defaults(func=cmd_undo)

    s = sub.add_parser("purge", help="隔離済みのファイルを完全に削除する（元に戻せない。何段階も確認する）")
    s.add_argument("manifest")
    s.set_defaults(func=cmd_purge)

    a = ap.parse_args(argv)
    return a.func(a)
