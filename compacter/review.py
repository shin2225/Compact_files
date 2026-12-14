# SPDX-License-Identifier: MIT
# Copyright (c) 2026 shin2225
"""review: 提案ごとに「何が・なぜ消えるか」と「何が残るか」を表示し、個別に承認する（TUI）。

承認結果は plan に approved として書き戻すだけで、ファイルは変更しない。
GUI はこのモジュールの describe() を使えば同じ表示内容で作れる。
"""
from __future__ import annotations

from pathlib import Path
from typing import Callable

RISK_LABEL = {"low": "低", "medium": "中", "high": "高"}
KIND_LABEL = {"duplicate": "重複", "junk": "不要ファイル", "compress": "圧縮"}


def human(n: int) -> str:
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if n < 1024 or unit == "TB":
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024
    return str(n)


def _rel(path: str, root: str) -> str:
    try:
        return str(Path(path).relative_to(root))
    except ValueError:
        return path


def describe_compress(p: dict, root: str) -> str:
    lines = [
        f"[{p['id']}] 圧縮（{p.get('method_label', p.get('method'))}）  モード: {p.get('mode', '-')}"
        f"  リスク: {RISK_LABEL.get(p['risk'], p['risk'])}  削減の見込み: 約 {human(p['bytes_saved'])}（推定）",
        f"  フォルダ  : {_rel(p['dir'], root)}（{len(p['files'])} ファイル）",
    ]
    for f in p["files"][:10]:
        lines.append(f"    - {Path(f['path']).name}  ({human(f['size'])}, 約 {100 * (1 - f.get('est_ratio', 1)):.0f}% 減の見込み)")
    if len(p["files"]) > 10:
        lines.append(f"    …ほか {len(p['files']) - 10} ファイル")
    lines.append(f"  理由      : {p['reason']}")
    lines.append("  変わらない: 中身・名前・場所（ディスク上のサイズだけが変わる。展開して元に戻せる）")
    return "\n".join(lines)


def describe(p: dict, root: str) -> str:
    if p.get("kind") == "compress":
        return describe_compress(p, root)
    lines = [
        f"[{p['id']}] {KIND_LABEL.get(p['kind'], p['kind'])}"
        f"  モード: {p.get('mode', '-')}  リスク: {RISK_LABEL.get(p['risk'], p['risk'])}"
        f"  削減: {human(p['bytes_saved'])}" + ("  ★明らかに不要" if p.get("obvious") else ""),
    ]
    for i, r in enumerate(p["remove"]):
        head = "  消えるもの:" if i == 0 else "            "
        lines.append(f"{head} {_rel(r['path'], root)}  ({human(r['size'])})")
    lines.append(f"  理由      : {p['reason']}")
    if p["keep"] and p.get("action") == "link":
        lines.append(f"  残るもの  : 同じ場所に {_rel(p['keep']['path'], root)} へのハードリンク（中身は同じ）")
    elif p["keep"]:
        lines.append(f"  残るもの  : {_rel(p['keep']['path'], root)}")
    else:
        lines.append("  残るもの  : なし（このファイルは隔離されます。undo で元に戻せます）")
    return "\n".join(lines)


def summary(plan: dict) -> str:
    props = plan["proposals"]
    approved = [p for p in props if p.get("approved")]
    return (
        f"提案 {len(props)} 件 / 承認 {len(approved)} 件 / "
        f"承認分の削減 {human(sum(p['bytes_saved'] for p in approved if p['kind'] != 'compress'))}"
        + (f"（ほかに圧縮で約 {human(sum(p['bytes_saved'] for p in approved if p['kind'] == 'compress'))} 減の見込み）"
           if any(p["kind"] == "compress" for p in approved) else "")
    )


def interactive_review(
    plan: dict,
    ask: Callable[[str], str] = input,
    out: Callable[[str], None] = print,
    risk_filter: set[str] | None = None,
    skip_approved: bool = False,
) -> dict:
    root = plan["root"]
    targets = [p for p in plan["proposals"]
               if (risk_filter is None or p["risk"] in risk_filter)
               and not (skip_approved and p.get("approved"))]
    out(f"走査ルート: {root}")
    out(f"確認する提案: {len(targets)} 件・削減量の大きい順（y=承認 / n=却下 / a=残りすべて承認 / s=残りすべて却下 / q=中断）\n")
    approve_rest: bool | None = None
    for p in targets:
        out(describe(p, root))
        if approve_rest is not None:
            p["approved"] = approve_rest
            out(f"  → {'承認' if approve_rest else '却下'}（一括）\n")
            continue
        while True:
            ans = ask("  承認しますか? [y/n/a/s/q] ").strip().lower()
            if ans in {"y", "n", "a", "s", "q"}:
                break
        if ans == "q":
            out("中断しました。ここまでの判断は保存されます。")
            break
        if ans in {"a", "s"}:
            approve_rest = ans == "a"
            p["approved"] = approve_rest
        else:
            p["approved"] = ans == "y"
        out("")
    out(summary(plan))
    return plan


def bulk_obvious(
    plan: dict,
    ask: Callable[[str], str] = input,
    out: Callable[[str], None] = print,
) -> int:
    """明らかに不要なもの（リスク低の不要ファイル）を、種類ごとにまとめて見せて一括で承認する。"""
    items = [p for p in plan["proposals"]
             if p.get("obvious") and p.get("kind") == "junk" and not p.get("approved")]
    if not items:
        out("明らかに不要なものはありません。")
        return 0
    by_rule: dict[str, list[dict]] = {}
    for p in items:
        by_rule.setdefault(p.get("rule", "?"), []).append(p)
    out("明らかに不要なもの（リスク低・最近使われていない）:")
    for rule, ps in sorted(by_rule.items(), key=lambda kv: -sum(p["bytes_saved"] for p in kv[1])):
        out(f"\n  ■ {rule}: {len(ps)} 件 / {human(sum(p['bytes_saved'] for p in ps))}")
        out(f"    理由: {ps[0]['reason']}")
        for p in ps[:5]:
            out(f"    - {_rel(p['remove'][0]['path'], plan['root'])}")
        if len(ps) > 5:
            out(f"    …ほか {len(ps) - 5} 件（show で全件を確認できます）")
    total = sum(p["bytes_saved"] for p in items)
    ans = ask(f"\n  これら {len(items)} 件（{human(total)}）をまとめて承認しますか? [yes/no] ").strip().lower()
    if ans not in {"yes", "y"}:
        out("承認しませんでした。")
        return 0
    for p in items:
        p["approved"] = True
    out(f"{len(items)} 件を承認しました（まだ何も変更していません。apply で隔離されます）。")
    return len(items)


INFO_LABEL = {
    "duplicate-cross-mode": "モードをまたぐ重複（どちらも消さない）",
    "duplicate-keep-both": "まとめないほうがよい重複",
    "duplicate-other-volume": "別ドライブの重複",
    "duplicate-extra-data": "本文以外のデータがある重複（まとめない）",
    "compress": "圧縮の見積もり（この環境・モードでは実行しない）",
    "compress-skip": "圧縮しないファイル",
}


def describe_info(x: dict, root: str) -> str:
    head = f"[{INFO_LABEL.get(x['kind'], x['kind'])}]"
    if x["kind"] == "compress-skip":
        lines = [f"{head} {x['count']} ファイル  モード: {x['mode']}", f"  理由: {x['reason']}"]
        lines += [f"  - {_rel(f, root)}" for f in x["examples"][:5]]
        if x["count"] > 5:
            lines.append(f"  …ほか {x['count'] - 5} ファイル")
        return "\n".join(lines)
    if x["kind"] == "compress":
        return (f"{head} {_rel(x['dir'], root)}  モード: {x['mode']}\n"
                f"  {x['reason']}  約 {human(x['bytes_saved_est'])} 減 / 方式の目安: {x['method']}")
    lines = [f"{head} {human(x['size'])} × {len(x['files'])}"]
    lines += [f"  - {_rel(f, root)}" for f in x["files"]]
    lines.append(f"  {x['reason']}")
    return "\n".join(lines)


def describe_large(plan: dict) -> str:
    lines = ["大きいファイル（効果の大きいものから見るための一覧）:"]
    for i, f in enumerate(plan.get("large_files", []), 1):
        flags = f"  [{', '.join(f['flags'])}]" if f["flags"] else ""
        lines.append(f"  {i:>3}. {human(f['size']):>9}  {_rel(f['path'], plan['root'])}  ({f['mode']}){flags}")
    return "\n".join(lines)
