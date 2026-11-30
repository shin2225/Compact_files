"""review: 提案ごとに「何が・なぜ消えるか」と「何が残るか」を表示し、個別に承認する（TUI）。

承認結果は plan に approved として書き戻すだけで、ファイルは変更しない。
GUI はこのモジュールの describe() を使えば同じ表示内容で作れる。
"""
from __future__ import annotations

from pathlib import Path
from typing import Callable

RISK_LABEL = {"low": "低", "medium": "中", "high": "高"}
KIND_LABEL = {"duplicate": "重複", "junk": "不要ファイル"}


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


def describe(p: dict, root: str) -> str:
    lines = [
        f"[{p['id']}] {KIND_LABEL.get(p['kind'], p['kind'])}"
        f"  リスク: {RISK_LABEL.get(p['risk'], p['risk'])}  削減: {human(p['bytes_saved'])}",
    ]
    for i, r in enumerate(p["remove"]):
        head = "  消えるもの:" if i == 0 else "            "
        lines.append(f"{head} {_rel(r['path'], root)}  ({human(r['size'])})")
    lines.append(f"  理由      : {p['reason']}")
    if p["keep"]:
        lines.append(f"  残るもの  : {_rel(p['keep']['path'], root)}")
    else:
        lines.append("  残るもの  : なし（このファイルは隔離されます。undo で元に戻せます）")
    return "\n".join(lines)


def summary(plan: dict) -> str:
    props = plan["proposals"]
    approved = [p for p in props if p.get("approved")]
    return (
        f"提案 {len(props)} 件 / 承認 {len(approved)} 件 / "
        f"承認分の削減 {human(sum(p['bytes_saved'] for p in approved))}"
    )


def interactive_review(
    plan: dict,
    ask: Callable[[str], str] = input,
    out: Callable[[str], None] = print,
    risk_filter: set[str] | None = None,
) -> dict:
    root = plan["root"]
    targets = [p for p in plan["proposals"] if risk_filter is None or p["risk"] in risk_filter]
    out(f"走査ルート: {root}")
    out(f"確認する提案: {len(targets)} 件（y=承認 / n=却下 / a=残りすべて承認 / s=残りすべて却下 / q=中断）\n")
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
