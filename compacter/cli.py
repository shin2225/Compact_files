# SPDX-License-Identifier: MIT
# Copyright (c) 2026 shin2225
"""コマンドライン: scan → review → apply（→ undo / purge）、compress（→ uncompress）。"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

from . import ALPHA_NOTICE, __version__, confirm
from .actions import (PlanError, apply_plan, load_manifest, manifest_digest, plan_digest, purge,
                      purge_candidates, undo)
from .confirm import items_from_plan
from .config import load_config
from .plan import build_plan, load_plan, save_plan
from .review import (bulk_obvious, describe, describe_info, describe_large, human,
                     interactive_review, summary)

DEFAULT_CONFIG = "compacter.toml"


def _config_path(a) -> Path | None:
    if getattr(a, "config", None):
        return Path(a.config)
    p = Path(DEFAULT_CONFIG)
    return p if p.exists() else None


def _fix_console_encoding() -> None:
    # Windows の古いコンソール（cp932 など）で日本語やパスが文字化けして落ちないようにする
    for s in (sys.stdout, sys.stderr):
        try:
            s.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, ValueError):
            pass


def cmd_scan(a) -> int:
    cpath = _config_path(a)
    try:
        cfg = load_config(cpath)
    except ValueError as e:  # tomllib.TOMLDecodeError も ValueError
        print(f"設定ファイル {cpath} を読めません: {e}")
        return 1
    plan = build_plan(Path(a.root), config=cfg, prefer=[Path(p) for p in a.prefer],
                      include_junk=not a.no_junk, include_duplicates=not a.no_dup,
                      include_compress=not a.no_compress,
                      recent_hours=a.recent_hours, min_dup_size=a.min_size)
    save_plan(plan, Path(a.out))
    st = plan["stats"]
    print(f"設定: {cpath or f'なし（すべて {cfg.default_mode} モード）'}")
    print(f"走査: {st['files_scanned']} ファイル（{human(st['total_size'])}） / 提案: {st['proposals']} 件 / "
          f"すべて承認した場合の削減: {human(st['bytes_saved_if_all'])}")
    obvious = [p for p in plan["proposals"] if p.get("obvious")]
    if obvious:
        print(f"  うち明らかに不要なもの: {len(obvious)} 件 / {human(sum(p['bytes_saved'] for p in obvious))}")
    ncmp = sum(1 for p in plan["proposals"] if p["kind"] == "compress")
    if st["bytes_saved_compress_est"]:
        print(f"圧縮の見積もり: 約 {human(st['bytes_saved_compress_est'])} 減（推定）"
              + (f" / 実行できる圧縮の提案: {ncmp} 件" if ncmp else ""))
    cb = st.get("compress_backend")
    if cb and not cb["available"]:
        print(f"  圧縮を実行しない理由: {cb['reason']}")
    if plan["errors"]:
        print(f"読めなかったもの: {len(plan['errors'])} 件（plan の errors を参照）")
    print()
    print(describe_large({**plan, "large_files": plan["large_files"][:10]}))
    print()
    print(f"提案を保存しました: {a.out}（ファイルは変更していません）")
    print("ヒント: 整理を実行する前に、対象フォルダのバックアップを取っておくと安心です。")
    print(f"次: python -m compacter review {a.out} --obvious   （明らかに不要なものを一括で承認してから残りを確認）")
    return 0


def cmd_show(a) -> int:
    plan = load_plan(Path(a.plan))
    if a.large:
        print(describe_large(plan))
        return 0
    print("■ 提案（削減量の大きい順）\n")
    for p in plan["proposals"]:
        mark = "✔ " if p.get("approved") else "  "
        print(mark + describe(p, plan["root"]).replace("\n", "\n  ") + "\n")
    if plan.get("info"):
        print("■ 情報（実行しないもの）\n")
        for x in plan["info"]:
            print(describe_info(x, plan["root"]) + "\n")
    print(summary(plan))
    return 0


def cmd_review(a) -> int:
    if a.gui:
        from .review_gui import serve
        serve(Path(a.plan), port=a.port, open_browser=not a.no_browser)
        return 0
    plan = load_plan(Path(a.plan))
    risks = set(a.risk.split(",")) if a.risk else None
    try:
        if a.obvious:
            bulk_obvious(plan)
            print()
        interactive_review(plan, risk_filter=risks, skip_approved=a.obvious)
    finally:
        save_plan(plan, Path(a.plan))
    print(f"承認結果を保存しました: {a.plan}")
    print(f"次（確認だけ）: python -m compacter apply {a.plan} --dry-run")
    return 0


def cmd_apply(a) -> int:
    plan_path = Path(a.plan)
    plan = load_plan(plan_path)
    digest = plan_digest(plan)  # 確認中に plan が書き換えられたら実行しない
    try:
        items = items_from_plan(plan)
    except PlanError as e:
        print(f"plan に問題があるため、何もせずに中止しました: {e}")
        return 1
    if not items:
        if any(p.get("approved") and p.get("kind") == "compress" for p in plan["proposals"]):
            print("承認済みの隔離の提案はありません（圧縮は compress コマンドで実行します）。")
        else:
            print("承認済みの提案がありません。先に review を実行してください。")
        return 1
    quarantine = Path(a.quarantine) if a.quarantine else None
    if a.dry_run:
        apply_plan(plan, quarantine=quarantine, byte_compare=a.byte_compare, dry_run=True)
        print("\n(dry-run) 何も変更していません。")
        return 0
    selected = confirm.run(items, action="隔離", reversible=True)
    if not selected:
        return 1
    try:
        m = apply_plan(load_plan(plan_path), quarantine=quarantine, byte_compare=a.byte_compare,
                       only={it["key"] for it in selected}, expected_digest=digest)
    except PlanError as e:
        print(f"何もせずに中止しました: {e}")
        return 1
    done = [x for x in m["moved"] if x["status"] == "done"]
    print(f"\n隔離: {len(done)} 件 / スキップ: {len(m['skipped'])} 件 / 状態: {m['status']}")
    problems = [x for x in m["moved"] if x["status"] not in {"done"}]
    for x in problems:
        print(f"  {x['status']}: {x['from']} {x.get('why', '')}")
    if m.get("manifest_path"):
        print("ファイルはまだ消えていません。隔離フォルダに移しただけです。")
        print(f"  元に戻す : python -m compacter undo \"{m['manifest_path']}\"")
        print(f"  完全削除 : python -m compacter purge \"{m['manifest_path']}\"（しばらく様子を見てからを推奨）")
    return 0 if m["status"] in {"complete", "nothing"} else 2


def cmd_undo(a) -> int:
    n = undo(Path(a.manifest), dry_run=a.dry_run)
    print(f"復元: {n} 件")
    return 0


def cmd_purge(a) -> int:
    mpath = Path(a.manifest)
    digest = manifest_digest(mpath)  # 確認中に記録が書き換えられたら実行しない
    m = load_manifest(mpath)
    ok, ng = purge_candidates(m, mpath)
    for it in ng:
        print(f"削除しません: {it['to']}\n  理由: {it['why']}")
    if not ok:
        print("完全に削除できる対象はありません。")
        return 1
    root = Path(m["root"])
    items = confirm.items_from_manifest(m, ok)
    selected = confirm.run(items, action="完全削除", reversible=False,
                           phrase=lambda n: confirm.purge_phrase(root, n))
    if not selected:
        return 1
    try:
        n = purge(mpath, only={it["key"] for it in selected}, expected_digest=digest)
    except PlanError as e:
        print(f"何もせずに中止しました: {e}")
        return 1
    print(f"\n完全に削除しました: {n} 件")
    return 0


def cmd_compress(a) -> int:
    from . import compressor
    from .fscompress import get_backend
    plan_path = Path(a.plan)
    plan = load_plan(plan_path)
    digest = plan_digest(plan)
    try:
        items = compressor.compress_items(plan)
    except PlanError as e:
        print(f"plan に問題があるため、何もせずに中止しました: {e}")
        return 1
    if not items:
        print("承認済みの圧縮の提案がありません。先に review で圧縮の提案を承認してください。")
        return 1
    import os
    # 走査ルートからの相対パスでも、カレントからのパス・絶対パスでも指定できる
    excluded = {confirm_norm(x) for x in a.exclude} | {confirm_norm(os.path.abspath(x)) for x in a.exclude}
    keys = {it["key"] for it in items if confirm_norm(it["path"]) not in excluded
            and confirm_norm(it["rel"]) not in excluded}
    if len(keys) < len(items):
        print(f"--exclude で {len(items) - len(keys)} 件を対象から外しました。")
    backend = get_backend(Path(plan["root"]))
    print("事前検証（全体ハッシュ・実体 ID・圧縮状態の確認）をしています…")
    try:
        prep = compressor.prepare(plan, backend, only=keys, expected_digest=digest)
    except PlanError as e:
        print(f"何もせずに中止しました: {e}")
        return 1
    for s_ in prep["skipped"]:
        print(f"対象外: {s_['rel']}: {s_['why']}")
    if a.dry_run:
        print(f"\n(dry-run) 圧縮できる対象: {len(prep['targets'])} 件。何も変更していません。")
        return 0
    selected = confirm.run_compress(prep["targets"], ask=input, out=print)
    if not selected:
        return 1
    targets = [t for t in prep["targets"] if t["key"] in {x["key"] for x in selected}]
    try:
        log = compressor.run(load_plan(plan_path), backend, targets, compressor.targets_digest(targets),
                             expected_plan_digest=digest)
    except PlanError as e:
        print(f"何もせずに中止しました: {e}")
        return 1
    sm = compressor.summary(log)
    print(f"\n完了 {sm['done']} 件 / 変更なし {sm['unchanged']} 件 / 要確認 {sm['needs_check']} 件 / "
          f"未処理 {len(targets) - len(log['files'])} 件 / 状態: {log['status']}")
    if sm["measured_files"]:
        print(f"実測（ディスク上のサイズの変化、ファイル単位）: {human(sm['measured_saved'])} 減（{sm['measured_files']} 件）")
    for r in log["files"]:
        if r["status"] not in {"done"}:
            print(f"  {r['status']}: {r['path']} {r.get('why', '')}")
    print(f"元に戻す（展開）: python -m compacter uncompress \"{log['log_path']}\"")
    return 0 if log["status"] == "complete" else 2


def confirm_norm(p: str) -> str:
    import os
    return os.path.normcase(os.path.normpath(p))


def cmd_uncompress(a) -> int:
    from . import compressor
    from .fscompress import get_backend
    log = compressor.load_log(Path(a.log))
    done = [r for r in log["files"] if r["status"] == "done"]
    if not done:
        print("展開できる（圧縮に成功した）記録がありません。")
        return 1
    print(f"{len(done)} 件を展開して、圧縮する前の状態に戻します（中身は変わりません）。")
    if not a.dry_run and input("  続けますか? [yes/no] ").strip().lower() not in {"yes", "y"}:
        print("中止しました。何も変更していません。")
        return 1
    n = compressor.uncompress(Path(a.log), get_backend(Path(log["root"])), dry_run=a.dry_run)
    print(f"展開: {n} 件")
    return 0


def cmd_compress_status(a) -> int:
    from . import compressor
    from .fscompress import get_backend
    log = compressor.load_log(Path(a.log))
    print(f"記録: {a.log}（状態: {log['status']}）")
    for x in compressor.check_log(Path(a.log), get_backend(Path(log["root"]))):
        cur = x.get("current") or (
            f"同じ実体: {x.get('same_file')} / 圧縮: {'不明' if x.get('compressed') is None else x['compressed']} / "
            f"内容が同じ: {x.get('hash_ok')} / ディスク上: {human(x['allocated']) if x.get('allocated') is not None else '不明'}")
        print(f"  [{x['status']}] {x['path']}\n      今: {cur}")
    return 0


def cmd_gui(a) -> int:
    from .gui import serve
    serve(Path(a.config or DEFAULT_CONFIG), port=a.port, open_browser=not a.no_browser)
    return 0


def cmd_suggest(a) -> int:
    from .suggest import suggest_mode
    cfg = load_config(_config_path(a))
    r = suggest_mode(Path(a.folder), cold_days=cfg.settings["cold_days"])
    print(f"{r['path']}\n  推定: {r['mode']}")
    for x in r["reasons"]:
        print(f"  - {x}")
    print("（提案です。設定するには gui を使うか、compacter.toml に書いてください）")
    return 0


def main(argv: list[str] | None = None) -> int:
    _fix_console_encoding()
    ap = argparse.ArgumentParser(prog="compacter", description=f"重複・不要ファイルの検出と、確認したうえでの整理（{__version__} / alpha 版）")
    ap.add_argument("--version", action="version", version=f"compacter {__version__}（alpha 版）")
    sub = ap.add_subparsers(dest="cmd", required=True)

    s = sub.add_parser("scan", help="走査して提案を作る（読み取りのみ）")
    s.add_argument("root")
    s.add_argument("-o", "--out", default="compacter-plan.json")
    s.add_argument("--prefer", action="append", default=[], help="重複時に優先して残すディレクトリ（複数指定可）")
    s.add_argument("--no-junk", action="store_true", help="不要ファイルの検出をしない")
    s.add_argument("--no-dup", action="store_true", help="重複の検出をしない")
    s.add_argument("--recent-hours", type=float, default=24.0, help="これより最近の更新はリスクを上げる")
    s.add_argument("--min-size", type=int, default=None, help="重複を提案する最小サイズ（バイト。既定は設定ファイルの値）")
    s.add_argument("--no-compress", action="store_true", help="圧縮の見積もりをしない")
    s.add_argument("-c", "--config", help=f"設定ファイル（既定: カレントの {DEFAULT_CONFIG} があれば使う）")
    s.set_defaults(func=cmd_scan)

    s = sub.add_parser("show", help="提案を一覧表示する")
    s.add_argument("plan")
    s.add_argument("--large", action="store_true", help="大きいファイルの一覧だけを表示する")
    s.set_defaults(func=cmd_show)

    s = sub.add_parser("review", help="提案を1件ずつ確認して承認する")
    s.add_argument("plan")
    s.add_argument("--risk", help="確認するリスクを絞る（例: low,medium）")
    s.add_argument("--obvious", action="store_true", help="明らかに不要なものを先に一括で承認する")
    s.add_argument("--gui", action="store_true", help="ブラウザの画面で確認する（隔離・元に戻す・完全削除もできる）")
    s.add_argument("--port", type=int, default=0)
    s.add_argument("--no-browser", action="store_true")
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

    s = sub.add_parser("compress", help="承認済みの圧縮の提案を、確認したうえで透過圧縮する（中身は変わらない）")
    s.add_argument("plan")
    s.add_argument("--exclude", action="append", default=[], help="対象から外すファイル（パス。複数指定可）")
    s.add_argument("--dry-run", action="store_true", help="事前検証だけをして、何も変更しない")
    s.set_defaults(func=cmd_compress)

    s = sub.add_parser("uncompress", help="圧縮の記録をもとに、展開して元に戻す")
    s.add_argument("log")
    s.add_argument("--dry-run", action="store_true")
    s.set_defaults(func=cmd_uncompress)

    s = sub.add_parser("compress-status", help="圧縮の記録と、各ファイルの今の状態を表示する（読み取りのみ）")
    s.add_argument("log")
    s.set_defaults(func=cmd_compress_status)

    s = sub.add_parser("gui", help="設定ファイル（compacter.toml）を画面で編集する")
    s.add_argument("-c", "--config", help=f"設定ファイル（既定: {DEFAULT_CONFIG}）")
    s.add_argument("--port", type=int, default=0, help="待ち受けるポート（既定: 空いているもの）")
    s.add_argument("--no-browser", action="store_true", help="ブラウザを自動で開かない")
    s.set_defaults(func=cmd_gui)

    s = sub.add_parser("suggest", help="フォルダの使われ方からモードを推定する")
    s.add_argument("folder")
    s.add_argument("-c", "--config")
    s.set_defaults(func=cmd_suggest)

    a = ap.parse_args(argv)
    if a.cmd in {"scan", "apply", "undo", "purge", "compress", "uncompress"}:
        print(ALPHA_NOTICE + "\n")
    return a.func(a)
