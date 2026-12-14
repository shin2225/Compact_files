# SPDX-License-Identifier: MIT
# Copyright (c) 2026 shin2225
"""plan.json の確認・承認と、隔離 / 元に戻す / 完全削除をブラウザで行う画面（標準ライブラリのみ）。

    python -m compacter review plan.json --gui

- 提案ごとに「何が・なぜ消えるか / 代わりに何が残るか」を表示し、承認・却下する。
- 隔離と完全削除は、ポップアップのウィザードで CLI と同じ多段の確認を通す。
  確認の内容はサーバー側でも検証し（confirm.validate_web_confirmation）、画面の操作だけを信用しない。
- 完全削除は、隔離済みのファイルに対してだけ行える（2段階方式）。
"""
from __future__ import annotations

from pathlib import Path

from . import compressor, confirm, webbase
from .actions import (PlanError, apply_plan, load_manifest, manifest_digest, plan_digest, purge,
                      purge_candidates, undo)
from .plan import load_plan, save_plan
from .review import INFO_LABEL, KIND_LABEL, RISK_LABEL
from .webbase import TokenHandler

QUARANTINE_DIR = ".compacter_quarantine"


def _rel(p: str, root: Path) -> str:
    try:
        return str(Path(p).relative_to(root))
    except ValueError:
        return p


def manifests(root: Path) -> list[dict]:
    qroot = root / QUARANTINE_DIR
    out = []
    for mp in sorted(qroot.glob("*/manifest.json"), reverse=True):
        try:
            m = load_manifest(mp)
        except (OSError, ValueError):
            continue
        ok, ng = purge_candidates(m, mp)
        purged = {x["to"] for x in m.get("purged", [])}
        restorable = [x for x in m.get("moved", []) if x["to"] not in purged and Path(x["to"]).exists()]
        out.append({
            "manifest": str(mp), "digest": manifest_digest(mp), "name": mp.parent.name, "created_at": m.get("created_at"),
            "moved": len(m.get("moved", [])), "purged": len(purged), "restorable": len(restorable),
            "purge_items": confirm.items_from_manifest(m, ok),
            "purge_refused": [{"path": _rel(x["from"], root), "why": x["why"]} for x in ng],
        })
    return out


def compress_logs(root: Path) -> list[dict]:
    out = []
    for lp in compressor.logs(root):
        try:
            log = compressor.load_log(lp)
        except (OSError, ValueError):
            continue
        out.append({"log": str(lp), "name": lp.parent.name, "created_at": log.get("created_at"),
                    "status": log.get("status"), "summary": compressor.summary(log),
                    "files": [{"path": _rel(r["path"], root), "status": r["status"], "why": r.get("why", "")}
                              for r in log["files"]]})
    return out


class ReviewHandler(TokenHandler):
    plan_path: Path = Path("plan.json")
    backend = None  # テストで差し替えられるように。None なら環境に合わせて選ぶ
    prepared: dict = {}  # 圧縮の事前検証の結果（ダイジェスト → 対象）。承認はこれに結び付ける

    def _backend(self, root: Path):
        if self.backend is not None:
            return self.backend
        from .fscompress import get_backend
        return get_backend(root)

    def _plan(self) -> dict:
        return load_plan(self.plan_path)

    def _manifest_path(self, plan: dict, given: str) -> Path:
        """画面から渡された manifest が、このルートの隔離フォルダのものか確かめる。"""
        allowed = {m["manifest"] for m in manifests(Path(plan["root"]))}
        if given not in allowed:
            raise ValueError("この走査ルートの隔離フォルダにある manifest ではありません")
        return Path(given)

    def do_GET(self):
        if not self.ok_request():
            return self.forbidden()
        try:
            if self.route == "/":
                return self.html(PAGE)
            if self.route == "/api/plan":
                plan = self._plan()
                try:
                    items, plan_error = confirm.items_from_plan(plan), None
                except PlanError as e:
                    items, plan_error = [], str(e)
                for it in items:
                    it["flagged"] = confirm.needs_individual(it)
                try:
                    citems = compressor.compress_items(plan) if not plan_error else []
                except PlanError:
                    citems = []
                return self.json({
                    "compress_items": citems, "compress_backend": plan["stats"].get("compress_backend"),
                    "compress_notes": confirm.COMPRESS_NOTES,
                    "plan_path": str(self.plan_path), "root": plan["root"], "root_name": Path(plan["root"]).name,
                    "stats": plan["stats"], "proposals": plan["proposals"], "info": plan.get("info", []),
                    "large_files": plan.get("large_files", []), "approved_items": items,
                    "plan_digest": plan_digest(plan), "plan_error": plan_error,
                    "labels": {"kind": KIND_LABEL, "risk": RISK_LABEL, "info": INFO_LABEL},
                })
            if self.route == "/api/manifests":
                plan = self._plan()
                ms = manifests(Path(plan["root"]))
                for m in ms:
                    for it in m["purge_items"]:
                        it["flagged"] = confirm.needs_individual(it)
                return self.json({"root_name": Path(plan["root"]).name, "manifests": ms})
            if self.route == "/api/compress/logs":
                plan = self._plan()
                root = Path(plan["root"])
                return self.json({"logs": compress_logs(root)})
        except (ValueError, OSError) as e:
            return self.json({"error": str(e)}, 400)
        self.send(404, b"not found", "text/plain")

    def do_POST(self):
        if not self.ok_request():
            return self.json({"error": "トークンが違います"}, 403)
        try:
            body = self.body()
            plan = self._plan()
            root = Path(plan["root"])

            if self.route == "/api/approve":
                ids = set(body.get("ids") or [])
                for p in plan["proposals"]:
                    if p["id"] in ids:
                        p["approved"] = bool(body.get("approved"))
                save_plan(plan, self.plan_path)
                return self.json({"ok": True})

            if self.route == "/api/apply/preview":
                # 実行前の検証だけ（dry-run）。何も変更しない
                only = set(body.get("selected") or [])
                m = apply_plan(plan, dry_run=True, only=only, expected_digest=body.get("plan_digest"),
                               out=lambda _: None)
                keys = {(s["id"], s["path"]): s for s in m["skipped"]}
                skipped = [{"path": _rel(it["abs_path"], root), "key": it["key"], "why": keys[(it["id"], it["abs_path"])]["why"]}
                           for it in confirm.items_from_plan(plan) if (it["id"], it["abs_path"]) in keys]
                return self.json({"skipped": skipped})

            if self.route == "/api/apply":
                if body.get("plan_digest") != plan_digest(plan):
                    raise PlanError("確認を始めてから plan が変わっています（別の画面で承認を変えた可能性があります）。"
                                    "もう一度最初から確認してください")
                items = confirm.items_from_plan(plan)
                selected = confirm.validate_web_confirmation(items, "key", body, phrase=None)
                logs: list[str] = []
                m = apply_plan(plan, only={it["key"] for it in selected}, expected_digest=body["plan_digest"],
                               out=logs.append)
                done = [x for x in m["moved"] if x["status"] == "done"]
                problems = [{"path": _rel(x["from"], root), "status": x["status"], "why": x.get("why", "")}
                            for x in m["moved"] if x["status"] != "done"]
                return self.json({"moved": len(done), "skipped": m["skipped"], "problems": problems,
                                  "status": m["status"], "manifest": m.get("manifest_path"), "log": logs})

            if self.route == "/api/compress/preview":
                # 事前検証（全体ハッシュ・実体 ID・状態）。何も変更しない
                prep = compressor.prepare(plan, self._backend(root), only=set(body.get("selected") or []),
                                          expected_digest=body.get("plan_digest"))
                type(self).prepared[prep["digest"]] = (prep["plan_digest"], prep["targets"])
                for t in prep["targets"]:
                    t["flagged"] = confirm.compress_flagged(t)
                return self.json({"targets": prep["targets"], "skipped": prep["skipped"], "digest": prep["digest"]})

            if self.route == "/api/compress":
                entry = type(self).prepared.get(body.get("digest") or "")
                if entry is None:
                    raise PlanError("事前検証の結果が見つかりません。もう一度最初から確認してください")
                pdig, targets = entry
                if body.get("plan_digest") != pdig or pdig != plan_digest(plan):
                    raise PlanError("確認を始めてから plan が変わっています。もう一度最初から確認してください")
                selected = confirm.validate_compress_confirmation(targets, body)
                keys = {t["key"] for t in selected}
                subset = [t for t in targets if t["key"] in keys]
                logs: list[str] = []
                log = compressor.run(plan, self._backend(root), subset, compressor.targets_digest(subset),
                                     expected_plan_digest=pdig, out=logs.append)
                type(self).prepared.pop(body["digest"], None)
                sm = compressor.summary(log)
                sm["not_started"] = len(subset) - len(log["files"])
                return self.json({"summary": sm, "status": log["status"], "log_path": log.get("log_path"),
                                  "problems": [{"path": _rel(r["path"], root), "status": r["status"],
                                                "why": r.get("why", "")} for r in log["files"] if r["status"] != "done"],
                                  "log": logs})

            if self.route == "/api/uncompress":
                allowed = {x["log"] for x in compress_logs(root)}
                lp = body.get("log", "")
                if lp not in allowed:
                    raise ValueError("この走査ルートの圧縮の記録ではありません")
                if body.get("confirmed") is not True:
                    raise ValueError("確認が済んでいません")
                logs = []
                n = compressor.uncompress(Path(lp), self._backend(root), out=logs.append)
                return self.json({"restored": n, "log": logs})

            if self.route == "/api/undo":
                mp = self._manifest_path(plan, body.get("manifest", ""))
                if body.get("confirmed") is not True:
                    raise ValueError("確認が済んでいません")
                logs = []
                n = undo(mp, out=logs.append)
                return self.json({"restored": n, "log": logs})

            if self.route == "/api/purge":
                mp = self._manifest_path(plan, body.get("manifest", ""))
                if body.get("digest") != manifest_digest(mp):
                    raise PlanError("確認を始めてから記録（manifest）が変わっています。もう一度最初から確認してください")
                m = load_manifest(mp)
                ok, _ = purge_candidates(m, mp)
                items = confirm.items_from_manifest(m, ok)
                n_sel = len(set(body.get("selected") or []))
                selected = confirm.validate_web_confirmation(
                    items, "key", body, phrase=confirm.purge_phrase(m["root"], n_sel))
                logs = []
                n = purge(mp, only={it["key"] for it in selected}, expected_digest=body["digest"], out=logs.append)
                return self.json({"purged": n, "log": logs})
        except (ValueError, KeyError, OSError) as e:
            return self.json({"error": str(e)}, 400)
        self.json({"error": "not found"}, 404)


def serve(plan_path: Path, port: int = 0, open_browser: bool = True) -> None:
    plan_path = Path(plan_path).resolve()
    load_plan(plan_path)  # 読めることを先に確かめる
    handler = type("R", (ReviewHandler,), {"plan_path": plan_path})
    webbase.serve(handler, port, open_browser, "確認画面", [f"plan: {plan_path}"])


_PAGE = r"""<!doctype html>
<html lang="ja">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Compacter 整理の確認</title>
<style>
%%CSS%%
/* review 画面用の追加トークン（意味の色: リスク低・中・高） */
:root { --ok: #2f7a4b; --ok-soft: #e2f1e7; --mid: #9a6a00; --mid-soft: #f7edd2; --high: #b23b2a; --high-soft: #f8e1dc; }
@media (prefers-color-scheme: dark) { :root:not([data-theme="light"]) {
  --ok: #7fd39d; --ok-soft: #1f3528; --mid: #e8c060; --mid-soft: #3a3120; --high: #f2917f; --high-soft: #44241f; } }
:root[data-theme="dark"] { --ok: #7fd39d; --ok-soft: #1f3528; --mid: #e8c060; --mid-soft: #3a3120; --high: #f2917f; --high-soft: #44241f; }
main.single { display: flex; flex-direction: column; gap: 16px; max-width: 1100px; margin: 0 auto; }
.stats { display: flex; flex-wrap: wrap; gap: 8px 24px; font-size: 13px; color: var(--muted); }
.stats b { color: var(--fg); font-size: 16px; font-variant-numeric: tabular-nums; }
.tabs { display: flex; gap: 4px; flex-wrap: wrap; border-bottom: 1px solid var(--line); }
.tabs button { border: 0; border-bottom: 2px solid transparent; border-radius: 0; background: transparent; padding: 8px 12px; }
.tabs button[aria-selected="true"] { border-bottom-color: var(--accent); font-weight: 600; }
.toolbar { display: flex; flex-wrap: wrap; gap: 8px; align-items: center; }
.chip { border-radius: 999px; padding: 4px 12px; font-size: 13px; }
.chip[aria-pressed="true"] { background: var(--accent-soft); border-color: var(--accent); }
.card { background: var(--surface); border: 1px solid var(--line); border-radius: 8px; padding: 14px 16px;
  display: grid; grid-template-columns: minmax(0, 1fr) auto; gap: 10px 16px; align-items: start; }
.card.approved { border-color: var(--accent); box-shadow: inset 4px 0 0 var(--accent); }
.card .head { display: flex; flex-wrap: wrap; gap: 6px 10px; align-items: center; font-size: 13px; }
.card .head b { font-size: 14px; }
.pill { border-radius: 999px; padding: 1px 8px; font-size: 12px; border: 1px solid var(--line); color: var(--muted); }
.pill.low { color: var(--ok); background: var(--ok-soft); border-color: transparent; }
.pill.medium { color: var(--mid); background: var(--mid-soft); border-color: transparent; }
.pill.high { color: var(--high); background: var(--high-soft); border-color: transparent; }
.pill.obvious { color: var(--accent); background: var(--accent-soft); border-color: transparent; }
dl.what { display: grid; grid-template-columns: max-content minmax(0, 1fr); gap: 4px 12px; margin: 8px 0 0; font-size: 13px; }
dl.what dt { color: var(--muted); }
dl.what dd { margin: 0; overflow-wrap: anywhere; }
dl.what .gone { color: var(--high); }
dl.what .stay { color: var(--ok); }
.mono { font-family: var(--font-mono); font-size: 12.5px; }
.num { font-variant-numeric: tabular-nums; text-align: right; white-space: nowrap; }
.tablewrap { overflow-x: auto; border: 1px solid var(--line); border-radius: 8px; background: var(--surface); }
table { border-collapse: collapse; width: 100%; font-size: 13px; }
th, td { padding: 8px 10px; border-bottom: 1px solid var(--line); text-align: left; vertical-align: top; }
th { color: var(--muted); font-weight: 600; }
td.path { overflow-wrap: anywhere; min-width: 200px; }
dialog { width: min(760px, calc(100vw - 32px)); max-height: calc(100vh - 48px); padding: 0; }
dialog .dhead { padding: 16px 20px 8px; border-bottom: 1px solid var(--line); display: flex; flex-direction: column; gap: 8px; }
dialog .dbody { padding: 16px 20px; display: flex; flex-direction: column; gap: 12px; overflow: auto; max-height: calc(100vh - 260px); }
dialog .dfoot { padding: 12px 20px 16px; border-top: 1px solid var(--line); display: flex; gap: 8px; justify-content: flex-end; flex-wrap: wrap; }
.steps { display: flex; gap: 4px; flex-wrap: wrap; }
.steps span { font-size: 12px; padding: 2px 8px; border-radius: 999px; border: 1px solid var(--line); color: var(--muted); }
.steps span.now { border-color: var(--accent); color: var(--accent); font-weight: 600; }
.steps span.done { background: var(--accent-soft); color: var(--fg); border-color: transparent; }
.danger-box { border: 1.5px solid var(--high); background: var(--high-soft); color: var(--fg); border-radius: 6px; padding: 10px 12px; }
.danger-box b { color: var(--high); }
.note-box { background: var(--accent-soft); border-radius: 6px; padding: 10px 12px; }
.phrase { font: 600 16px/1.4 var(--font-mono); padding: 8px 12px; border: 1px dashed var(--high); border-radius: 6px;
  user-select: none; -webkit-user-select: none; align-self: flex-start; }
.decide { display: flex; gap: 8px; flex-wrap: wrap; }
.decide button[aria-pressed="true"].yes { background: var(--high); color: #fff; border-color: var(--high); }
.decide button[aria-pressed="true"].no { background: var(--accent-soft); border-color: var(--accent); }
button.big-danger { background: var(--high); color: #fff; border-color: var(--high); font-weight: 600; }
button:disabled { opacity: .45; cursor: not-allowed; }
.empty { padding: 20px; }
ul.log { margin: 0; padding-left: 18px; font-family: var(--font-mono); font-size: 12px; overflow-wrap: anywhere; }
</style>
</head>
<body>
<header>
  <h1>Compacter 整理の確認 <span class="alpha" title="alpha 版です。仕様や記録の形式が変わることがあります。実行前に必ずバックアップを取ってください。">alpha</span></h1>
  <div class="path" id="rootpath"></div>
</header>
<main class="single">
  <div class="stats" id="stats"></div>
  <div class="note-box">ここで「承認」しても、まだ何も変わりません。承認したものは「隔離する」でまとめて隔離フォルダへ移します（元に戻せます）。完全に削除できるのは、隔離済みのものだけです。圧縮は隔離とは別の操作で、「圧縮を実行する」から行います（ファイルは消えも移りもしません）。</div>
  <div class="hint" id="backendNote"></div>
  <div class="tabs" role="tablist">
    <button role="tab" data-tab="proposals" aria-selected="true" type="button">提案</button>
    <button role="tab" data-tab="large" aria-selected="false" type="button">大きいファイル</button>
    <button role="tab" data-tab="info" aria-selected="false" type="button">実行しない情報</button>
    <button role="tab" data-tab="quarantine" aria-selected="false" type="button">隔離フォルダ</button>
    <button role="tab" data-tab="clogs" aria-selected="false" type="button">圧縮の記録</button>
  </div>
  <section id="tab-proposals">
    <div class="toolbar" id="filters"></div>
    <div id="cards" style="display:flex;flex-direction:column;gap:10px"></div>
  </section>
  <section id="tab-large" hidden></section>
  <section id="tab-info" hidden></section>
  <section id="tab-quarantine" hidden></section>
  <section id="tab-clogs" hidden></section>
</main>
<div class="bar">
  <span id="status" role="status">読み込み中…</span>
  <button id="compressBtn" type="button">承認した圧縮を実行する…</button>
  <button class="primary" id="applyBtn" type="button">承認したものを隔離する…</button>
</div>

<dialog id="dlg" aria-labelledby="dlgTitle">
  <div class="dhead"><h2 id="dlgTitle"></h2><div class="steps" id="dlgSteps"></div></div>
  <div class="dbody" id="dlgBody"></div>
  <div class="dfoot" id="dlgFoot"></div>
</dialog>

<script>
%%JS%%
let PLAN = null, FILTER = "all", TAB = "proposals";
const rel = p => p.startsWith(PLAN.root) ? p.slice(PLAN.root.length).replace(/^[\\/]/, "") : p;
const riskPill = r => el("span", {class: "pill " + r}, "リスク " + (PLAN.labels.risk[r] || r));

async function load() {
  try {
    PLAN = await api("/api/plan");
    $("#rootpath").textContent = PLAN.root;
    render();
  } catch (e) { setStatus("読み込めませんでした: " + e.message, true); }
}

function render() {
  const s = PLAN.stats, approved = PLAN.proposals.filter(p => p.approved);
  const obv = PLAN.proposals.filter(p => p.obvious && !p.approved);
  $("#stats").replaceChildren(
    el("span", {}, "走査 ", el("b", {}, s.files_scanned.toLocaleString()), " ファイル（", human(s.total_size), "）"),
    el("span", {}, "提案 ", el("b", {}, String(PLAN.proposals.length)), " 件"),
    el("span", {}, "承認 ", el("b", {}, String(approved.length)), " 件 / ", el("b", {}, human(approved.filter(p => p.kind !== "compress").reduce((a, p) => a + p.bytes_saved, 0))),
      approved.some(p => p.kind === "compress") ? `（ほかに圧縮で約 ${human(approved.filter(p => p.kind === "compress").reduce((a, p) => a + p.bytes_saved, 0))} 減の見込み）` : ""),
    s.bytes_saved_compress_est ? el("span", {}, "圧縮の見込み 約 ", el("b", {}, human(s.bytes_saved_compress_est)), "（推定）") : null);
  const cb = PLAN.compress_backend;
  $("#backendNote").textContent = !cb ? "" : cb.available ? `圧縮の方式: ${cb.label}` : `この環境では圧縮を実行しません: ${cb.reason}`;
  $("#compressBtn").disabled = !PLAN.compress_items.length || !!PLAN.plan_error;
  $("#compressBtn").textContent = PLAN.compress_items.length ? `承認した圧縮 ${PLAN.compress_items.length} ファイルを実行する…` : "承認した圧縮を実行する…";
  if (PLAN.plan_error) setStatus("plan に問題があるため、隔離は実行できません: " + PLAN.plan_error, true);
  else setStatus(`承認 ${PLAN.approved_items.length} ファイル（${human(PLAN.approved_items.reduce((a, i) => a + i.size, 0))}）`);
  $("#applyBtn").disabled = !PLAN.approved_items.length || !!PLAN.plan_error;

  const kinds = [["all", "すべて"], ["duplicate", "重複"], ["junk", "不要ファイル"], ["compress", "圧縮"], ["obvious", "明らかに不要"], ["approved", "承認済み"]];
  $("#filters").replaceChildren(
    ...kinds.map(([k, label]) => el("button", {type: "button", class: "chip", "aria-pressed": String(FILTER === k),
      onclick: () => { FILTER = k; render(); }}, label)),
    el("span", {style: "flex:1"}),
    obv.length ? el("button", {type: "button", class: "primary", onclick: () => bulkObvious(obv)},
      `明らかに不要なもの ${obv.length} 件（${human(obv.reduce((a, p) => a + p.bytes_saved, 0))}）をまとめて承認…`) : null);

  const list = PLAN.proposals.filter(p => FILTER === "all" || (FILTER === "obvious" ? p.obvious : FILTER === "approved" ? p.approved : p.kind === FILTER));
  $("#cards").replaceChildren(...(list.length ? list.map(card) : [el("div", {class: "empty"}, "該当する提案はありません。")]));

  $("#tab-large").replaceChildren(el("div", {class: "tablewrap"}, el("table", {},
    el("thead", {}, el("tr", {}, el("th", {class: "num"}, "サイズ"), el("th", {}, "パス"), el("th", {}, "モード"), el("th", {}, "印"))),
    el("tbody", {}, ...PLAN.large_files.map(f => el("tr", {},
      el("td", {class: "num"}, human(f.size)), el("td", {class: "path mono"}, rel(f.path)), el("td", {}, f.mode),
      el("td", {}, ...f.flags.map(x => el("span", {class: "pill", style: "margin-right:4px"}, x)))))))));

  $("#tab-info").replaceChildren(...(PLAN.info.length ? PLAN.info.map(x => x.kind === "compress-skip" ? el("div", {class: "card"},
    el("div", {}, el("div", {class: "head"}, el("b", {}, PLAN.labels.info[x.kind] || x.kind), el("span", {class: "pill"}, `${x.count} ファイル`), el("span", {class: "pill"}, "モード " + x.mode)),
      el("dl", {class: "what"}, el("dt", {}, "理由"), el("dd", {}, x.reason),
        el("dt", {}, "例"), el("dd", {class: "mono"}, x.examples.map(rel).join("\n") + (x.count > x.examples.length ? `\n…ほか ${x.count - x.examples.length} ファイル` : ""))))) : el("div", {class: "card"},
    el("div", {}, el("div", {class: "head"}, el("b", {}, PLAN.labels.info[x.kind] || x.kind),
        x.kind === "compress" ? el("span", {class: "pill"}, "約 " + human(x.bytes_saved_est) + " 減") : el("span", {class: "pill"}, human(x.size) + " × " + x.files.length)),
      el("dl", {class: "what"},
        el("dt", {}, x.kind === "compress" ? "フォルダ" : "ファイル"),
        el("dd", {class: "mono"}, x.kind === "compress" ? rel(x.dir) : x.files.map(rel).join("\n")),
        el("dt", {}, "理由"), el("dd", {}, x.reason),
        x.method ? [el("dt", {}, "方式の目安"), el("dd", {}, x.method)] : null)))) : [el("div", {class: "empty"}, "情報はありません。")]));
  for (const dd of document.querySelectorAll("#tab-info dd.mono")) dd.style.whiteSpace = "pre-wrap";
}

function compressCard(p) {
  return el("div", {class: "card" + (p.approved ? " approved" : "")},
    el("div", {},
      el("div", {class: "head"}, el("b", {}, "圧縮"), riskPill(p.risk), el("span", {class: "pill"}, "モード " + p.mode),
        el("span", {class: "pill"}, p.method_label || p.method), el("span", {class: "pill"}, "見積もり段階"),
        el("span", {class: "num"}, "削減の見込み 約 " + human(p.bytes_saved))),
      el("dl", {class: "what"},
        el("dt", {}, "フォルダ"), el("dd", {class: "mono"}, `${rel(p.dir) || "."}（${p.files.length} ファイル）`),
        el("dt", {}, "圧縮するもの"), el("dd", {class: "mono", style: "white-space:pre-wrap"},
          p.files.slice(0, 8).map(f => `${rel(f.path)}（${human(f.size)}、約 ${Math.round(100 * (1 - f.est_ratio))}% 減）`).join("\n")
          + (p.files.length > 8 ? `\n…ほか ${p.files.length - 8} ファイル` : "")),
        el("dt", {}, "理由"), el("dd", {}, p.reason),
        el("dt", {}, "変わらないもの"), el("dd", {class: "stay"}, "中身・名前・場所（ディスク上のサイズだけが変わります。展開して元に戻せます）"))),
    el("button", {type: "button", class: p.approved ? "" : "primary", onclick: () => setApproved([p.id], !p.approved)},
      p.approved ? "承認を取り消す" : "承認する"));
}

function card(p) {
  if (p.kind === "compress") return compressCard(p);
  const keepText = p.keep ? (p.action === "link" ? `同じ場所に ${rel(p.keep.path)} へのハードリンク（中身は同じ）` : rel(p.keep.path))
    : (p.obvious ? "なし（明らかに不要なもの。多くは必要になれば再生成される）" : "なし（このファイルの内容は他に残りません）");
  return el("div", {class: "card" + (p.approved ? " approved" : "")},
    el("div", {},
      el("div", {class: "head"}, el("b", {}, PLAN.labels.kind[p.kind] || p.kind), riskPill(p.risk),
        el("span", {class: "pill"}, "モード " + p.mode), p.obvious ? el("span", {class: "pill obvious"}, "明らかに不要") : null,
        el("span", {class: "num"}, "削減 " + human(p.bytes_saved))),
      el("dl", {class: "what"},
        el("dt", {}, "消えるもの"), el("dd", {class: "mono gone"}, p.remove.map(r => rel(r.path)).join("\n")),
        el("dt", {}, "理由"), el("dd", {}, p.reason),
        el("dt", {}, "代わりに残る"), el("dd", {class: "stay"}, keepText))),
    el("button", {type: "button", class: p.approved ? "" : "primary", onclick: () => setApproved([p.id], !p.approved)},
      p.approved ? "承認を取り消す" : "承認する"));
}

async function setApproved(ids, approved) {
  try { await api("/api/approve", {ids, approved}); await load(); }
  catch (e) { setStatus("保存できませんでした: " + e.message, true); }
}

// ---------- ダイアログ（ポップアップ） ----------
const dlg = $("#dlg");
function openDialog(title) { $("#dlgTitle").textContent = title; if (!dlg.open) dlg.showModal(); }
function frame(steps, now, body, foot) {
  $("#dlgSteps").replaceChildren(...steps.map((s, i) => el("span", {class: i < now ? "done" : i === now ? "now" : ""}, `${i + 1}. ${s}`)));
  $("#dlgBody").replaceChildren(...body); $("#dlgFoot").replaceChildren(...foot);
}
const cancelBtn = () => el("button", {type: "button", class: "ghost", onclick: () => dlg.close()}, "中止する（何も変更しません）");

function bulkObvious(items) {
  openDialog("明らかに不要なものをまとめて承認");
  const groups = {};
  for (const p of items) (groups[p.rule] ??= []).push(p);
  frame(["内容の確認"], 0, [
    el("p", {class: "hint"}, "リスクが低く、最近使われていない不要ファイルです。承認しても、まだ何も変わりません。"),
    ...Object.entries(groups).sort((a, b) => b[1].length - a[1].length).map(([rule, ps]) => el("div", {class: "card", style: "grid-template-columns:minmax(0,1fr)"},
      el("div", {class: "head"}, el("b", {}, rule), el("span", {class: "pill"}, `${ps.length} 件 / ${human(ps.reduce((a, p) => a + p.bytes_saved, 0))}`)),
      el("dl", {class: "what"}, el("dt", {}, "理由"), el("dd", {}, ps[0].reason),
        el("dt", {}, "消えるもの"), el("dd", {class: "mono gone", style: "white-space:pre-wrap"}, ps.map(p => rel(p.remove[0].path)).join("\n")))))],
    [cancelBtn(), el("button", {type: "button", class: "primary", onclick: async () => { await setApproved(items.map(p => p.id), true); dlg.close(); }},
      `${items.length} 件を承認する`)]);
}

// 隔離・完全削除のウィザード。手順は CLI（confirm.py）と同じで、サーバー側でも検証する
function wizard({title, items, keyName, reversible, phraseFor, preview, submit, actionLabel}) {
  const steps = ["バックアップ", "一覧の確認", "1件ずつ確認", "件数の入力"].concat(phraseFor ? ["確認文字列"] : []);
  const st = {backup: false, list_checked: false, decisions: {}, excluded: new Set(), skipped: []};
  openDialog(title);

  const selected = () => items.filter(it => !st.excluded.has(it[keyName]));

  function itemRows(list) {
    return el("div", {class: "tablewrap"}, el("table", {},
      el("thead", {}, el("tr", {}, el("th", {}, "消えるもの"), el("th", {}, "理由"), el("th", {}, "リスク"), el("th", {}, "代わりに残る"))),
      el("tbody", {}, ...list.map(it => el("tr", {},
        el("td", {class: "path mono"}, it.rel || it.path, el("div", {class: "hint"}, human(it.size))),
        el("td", {}, it.reason), el("td", {}, riskPill(it.risk)),
        el("td", {}, it.keep ? (it.action === "link" ? `${it.keep} へのハードリンク` : it.keep) : (it.obvious ? "なし（明らかに不要）" : "なし（他に残りません）")))))));
  }

  function step1() {
    frame(steps, 0, [
      reversible
        ? el("div", {class: "note-box"}, "この操作は隔離フォルダへの移動です。元に戻せますが、念のため大切なデータのバックアップを取っておくことをおすすめします。")
        : el("div", {class: "danger-box"}, el("b", {}, "この操作はファイルを完全に削除します。元に戻せません。"), el("br"), "ゴミ箱にも入りません。必ずバックアップを取ってから進めてください。"),
      el("p", {}, "対象フォルダのバックアップは取ってありますか？"),
      el("div", {id: "backupAdvice"})],
      [cancelBtn(),
       el("button", {type: "button", onclick: () => $("#backupAdvice").replaceChildren(el("div", {class: "note-box"},
         el("b", {}, "先にバックアップを取りましょう。"), el("ul", {},
           el("li", {}, "外付けドライブやクラウドストレージへ対象フォルダをコピーする"),
           el("li", {}, "Windows: 「ファイル履歴」（別のドライブに保存する設定にする）。システムの復元ポイントは個人のファイルを戻すものではないので、代わりになりません"),
           el("li", {}, "Linux: rsync -a <対象> <バックアップ先>/ 、btrfs / ZFS のスナップショット"),
           el("li", {}, "macOS: Time Machine")), "取り終えたら、もう一度この画面を開いてください。"))}, "まだ取っていない"),
       el("button", {type: "button", class: "primary", onclick: () => { st.backup = true; step2(); }}, "バックアップを取ってある")]);
  }

  async function step2() {
    frame(steps, 1, [el("p", {class: "hint"}, "実行前の検証をしています…")], [cancelBtn()]);
    if (preview) {
      try { st.skipped = (await preview(items.map(it => it[keyName]))).skipped || []; } catch (e) { st.skipped = []; }
      for (const s of st.skipped) st.excluded.add(s.key);
    }
    const list = selected();
    const total = list.reduce((a, it) => a + it.size, 0);
    const chk = el("input", {type: "checkbox", id: "listChecked"});
    const next = el("button", {type: "button", class: "primary", disabled: true, onclick: () => { st.list_checked = true; step3(); }}, "次へ");
    chk.addEventListener("change", () => next.disabled = !chk.checked || !list.length);
    frame(steps, 1, [
      el("p", {}, `${actionLabel}の対象 `, el("b", {}, `${list.length} 件（${human(total)}）`), "。消えるもの・理由・代わりに残るものを確認してください。"),
      st.skipped.length ? el("div", {class: "danger-box"}, el("b", {}, `${st.skipped.length} 件は実行前の検証で外しました`),
        el("ul", {}, ...st.skipped.map(s => el("li", {}, `${s.path}: ${s.why}`)))) : null,
      list.length ? itemRows(list) : el("div", {class: "empty"}, "実行できる対象がありません。"),
      el("label", {for: "listChecked", style: "display:flex;gap:8px;align-items:center"}, chk, "上の一覧をすべて確認しました")],
      [cancelBtn(), next]);
  }

  function step3() {
    const fl = selected().filter(it => it.flagged);
    if (!fl.length) return step4(true);
    const next = el("button", {type: "button", class: "primary", disabled: true, onclick: () => step4(false)}, "次へ");
    const refresh = () => { next.disabled = !fl.every(it => st.decisions[it[keyName]]); };
    frame(steps, 2, [
      el("p", {}, "注意が必要なもの（リスクが中以上、または代わりに残るものがないもの）です。1件ずつ決めてください。"),
      ...fl.map(it => {
        const k = it[keyName];
        const yes = el("button", {type: "button", class: "yes", "aria-pressed": String(st.decisions[k] === "yes")}, `${actionLabel}する`);
        const no = el("button", {type: "button", class: "no", "aria-pressed": String(st.decisions[k] === "no")}, "対象から外す");
        const set = v => { st.decisions[k] = v; yes.setAttribute("aria-pressed", String(v === "yes")); no.setAttribute("aria-pressed", String(v === "no")); refresh(); };
        yes.onclick = () => set("yes"); no.onclick = () => set("no");
        return el("div", {class: "card", style: "grid-template-columns:minmax(0,1fr)"},
          el("dl", {class: "what"},
            el("dt", {}, "消えるもの"), el("dd", {class: "mono gone"}, `${it.rel || it.path}（${human(it.size)}）`),
            el("dt", {}, "理由"), el("dd", {}, it.reason),
            el("dt", {}, "リスク"), el("dd", {}, riskPill(it.risk)),
            el("dt", {}, "代わりに残る"), el("dd", {class: "stay"}, it.keep || "なし（このファイルの内容は他に残りません）")),
          el("div", {class: "decide"}, yes, no));
      })],
      [cancelBtn(), next]);
    refresh();
  }

  function step4(noFlagged) {
    for (const [k, v] of Object.entries(st.decisions)) if (v === "no") st.excluded.add(k);
    const list = selected();
    if (!list.length) { frame(steps, 3, [el("div", {class: "empty"}, "対象がすべて外されたため、何もしません。")], [el("button", {type: "button", onclick: () => dlg.close()}, "閉じる")]); return; }
    const input = el("input", {type: "text", inputmode: "numeric", id: "countInput", autocomplete: "off", style: "max-width:10em"});
    const last = !phraseFor;
    const next = el("button", {type: "button", class: last ? "big-danger" : "primary", disabled: true,
      onclick: () => last ? run(input.value) : step5(input.value)}, last ? `${list.length} 件を${actionLabel}する` : "次へ");
    input.addEventListener("input", () => next.disabled = input.value.trim() !== String(list.length));
    frame(steps, 3, [
      noFlagged ? el("p", {class: "hint"}, "注意が必要なものはありませんでした。") : null,
      el("p", {}, `最終確認: `, el("b", {}, `${list.length} 件 / ${human(list.reduce((a, it) => a + it.size, 0))}`), ` を${actionLabel}します。`),
      el("label", {class: "field", for: "countInput"}, `${actionLabel}する件数を数字で入力してください（${list.length}）`, input)],
      [cancelBtn(), next]);
    input.focus();
  }

  function step5(count) {
    const list = selected(), phrase = phraseFor(list.length);
    const input = el("input", {type: "text", id: "phraseInput", autocomplete: "off", spellcheck: "false", class: "mono"});
    const go = el("button", {type: "button", class: "big-danger", disabled: true, onclick: () => run(count, input.value)}, `${list.length} 件を完全に削除する`);
    input.addEventListener("input", () => go.disabled = input.value.trim() !== phrase);
    input.addEventListener("paste", e => { e.preventDefault(); setStatus("確認文字列は貼り付けではなく、手で入力してください", true); });
    frame(steps, 4, [
      el("div", {class: "danger-box"}, el("b", {}, `${list.length} 件のファイルを完全に削除します。この後は取り消せません。`)),
      el("p", {}, "続けるには、次の文字列を正確に入力してください。"),
      el("div", {class: "phrase"}, phrase),
      el("label", {class: "field", for: "phraseInput"}, "確認文字列", input)],
      [cancelBtn(), go]);
    input.focus();
  }

  async function run(count, phrase) {
    const list = selected();
    const req = {selected: list.map(it => it[keyName]), backup: st.backup, list_checked: st.list_checked,
      flagged_confirmed: list.filter(it => it.flagged).map(it => it[keyName]), count, phrase};
    frame(steps, steps.length, [el("p", {}, "実行しています…")], []);
    try {
      const r = await submit(req);
      frame(steps, steps.length, [el("div", {class: "note-box"}, el("b", {}, r.summary)),
        r.extra || null, r.log && r.log.length ? el("ul", {class: "log"}, ...r.log.map(x => el("li", {}, x))) : null],
        [el("button", {type: "button", class: "primary", onclick: () => { dlg.close(); load(); loadQuarantine(); }}, "閉じる")]);
    } catch (e) {
      frame(steps, steps.length, [el("div", {class: "danger-box"}, el("b", {}, "実行しませんでした: "), e.message)],
        [el("button", {type: "button", onclick: () => dlg.close()}, "閉じる")]);
    }
  }
  step1();
}

let DIGEST = null;
$("#applyBtn").onclick = () => { DIGEST = PLAN.plan_digest; wizard({
  title: "承認したものを隔離する", items: PLAN.approved_items.map(it => ({...it, rel: rel(it.abs_path)})), keyName: "key",
  reversible: true, actionLabel: "隔離", phraseFor: null,
  preview: sel => api("/api/apply/preview", {selected: sel, plan_digest: DIGEST}),
  submit: async req => { const r = await api("/api/apply", {...req, plan_digest: DIGEST});
    const extra = r.problems.length ? el("div", {class: "danger-box"}, el("b", {}, `途中で止めました（状態: ${r.status}）。以降のファイルは処理していません。`),
      el("ul", {}, ...r.problems.map(x => el("li", {}, `${x.path}: ${x.status} ${x.why}`)))) : null;
    return {summary: `${r.moved} 件を隔離しました（スキップ ${r.skipped.length} 件）。まだ消えてはいません。「隔離フォルダ」タブから元に戻すか、完全に削除できます。`, extra, log: r.log}; },
}); };

// ---------- 隔離フォルダ ----------
let QM = null;
async function loadQuarantine() {
  try { QM = await api("/api/manifests"); } catch (e) { return setStatus(e.message, true); }
  const box = $("#tab-quarantine");
  if (!QM.manifests.length) return box.replaceChildren(el("div", {class: "empty"}, "隔離したものはまだありません。"));
  box.replaceChildren(...QM.manifests.map(m => el("div", {class: "card"},
    el("div", {},
      el("div", {class: "head"}, el("b", {}, m.name), el("span", {class: "pill"}, `隔離 ${m.moved} 件`),
        el("span", {class: "pill"}, `元に戻せる ${m.restorable} 件`), m.purged ? el("span", {class: "pill high"}, `完全削除済み ${m.purged} 件`) : null),
      el("dl", {class: "what"}, el("dt", {}, "manifest"), el("dd", {class: "mono"}, m.manifest),
        m.purge_refused.length ? [el("dt", {}, "削除しないもの"), el("dd", {}, ...m.purge_refused.map(x => el("div", {}, `${x.path}: ${x.why}`)))] : null)),
    el("div", {style: "display:flex;flex-direction:column;gap:8px"},
      el("button", {type: "button", disabled: !m.restorable, onclick: () => undoDialog(m)}, "元に戻す…"),
      el("button", {type: "button", class: "danger", disabled: !m.purge_items.length, onclick: () => purgeWizard(m)}, "完全に削除…")))));
}

function undoDialog(m) {
  openDialog("隔離したものを元に戻す");
  frame(["確認"], 0, [el("p", {}, `${m.restorable} 件を元の場所に戻します。元の場所に同じ名前のファイルがあるものは戻しません。`)],
    [cancelBtn(), el("button", {type: "button", class: "primary", onclick: async () => {
      try { const r = await api("/api/undo", {manifest: m.manifest, confirmed: true});
        frame(["確認"], 1, [el("div", {class: "note-box"}, `${r.restored} 件を元に戻しました。`), el("ul", {class: "log"}, ...r.log.map(x => el("li", {}, x)))],
          [el("button", {type: "button", class: "primary", onclick: () => { dlg.close(); loadQuarantine(); }}, "閉じる")]);
      } catch (e) { setStatus(e.message, true); }
    }}, "元に戻す")]);
}

function purgeWizard(m) {
  wizard({title: "隔離したものを完全に削除する", items: m.purge_items, keyName: "key", reversible: false, actionLabel: "完全削除",
    phraseFor: n => `delete ${QM.root_name}/${n}`, preview: null,
    submit: async req => { const r = await api("/api/purge", {...req, manifest: m.manifest, digest: m.digest});
      return {summary: `${r.purged} 件を完全に削除しました。`, log: r.log}; }});
}

// ---------- 圧縮（隔離・完全削除とは別の操作。バックアップ → 事前検証と一覧 → [1件ずつ] → 件数） ----------
function compressWizard() {
  const digestAtOpen = PLAN.plan_digest;
  const steps = ["バックアップ", "事前検証と一覧", "1件ずつ確認", "件数の入力"];
  const st = {backup: false, list_checked: false, targets: [], digest: null, excluded: new Set(), decisions: {}};
  openDialog("承認した圧縮を実行する");
  const selected = () => st.targets.filter(t => !st.excluded.has(t.key) && st.decisions[t.key] !== "no");

  function step1() {
    frame(steps, 0, [
      el("div", {class: "note-box"}, el("b", {}, "この操作はファイルシステムの透過圧縮です。ファイルを消したり移したりはしません。"),
        el("ul", {}, ...PLAN.compress_notes.map(n => el("li", {}, n)))),
      el("p", {}, "念のため、復元できるバックアップはありますか？"), el("div", {id: "backupAdvice"})],
      [cancelBtn(),
       el("button", {type: "button", onclick: () => $("#backupAdvice").replaceChildren(el("div", {class: "note-box"},
         "先にバックアップを取ってから、もう一度この画面を開いてください（外付けドライブやクラウドへのコピー、Windows の「ファイル履歴」など）。"))}, "まだない"),
       el("button", {type: "button", class: "primary", onclick: () => { st.backup = true; step2(); }}, "ある")]);
  }

  async function step2() {
    frame(steps, 1, [el("p", {class: "hint"}, "事前検証（全体ハッシュ・実体 ID・圧縮状態の確認）をしています…")], [cancelBtn()]);
    let r;
    try { r = await api("/api/compress/preview", {selected: PLAN.compress_items.map(it => it.key), plan_digest: digestAtOpen}); }
    catch (e) { frame(steps, 1, [el("div", {class: "danger-box"}, el("b", {}, "実行できません: "), e.message)], [el("button", {type: "button", onclick: () => dlg.close()}, "閉じる")]); return; }
    st.targets = r.targets; st.digest = r.digest;
    const sum = el("p", {});
    const chk = el("input", {type: "checkbox", id: "clistChecked"});
    const next = el("button", {type: "button", class: "primary", disabled: true, onclick: () => { st.list_checked = true; step3(); }}, "次へ");
    const refresh = () => {
      const list = selected();
      sum.replaceChildren("圧縮の対象 ", el("b", {}, `${list.length} 件（${human(list.reduce((a, t) => a + t.size, 0))}、約 ${human(list.reduce((a, t) => a + t.est_saved, 0))} 減の見込み）`),
        "。すべて事前検証済みです。外したいものはチェックを外してください。");
      next.disabled = !chk.checked || !list.length;
    };
    chk.addEventListener("change", refresh);
    const rows = st.targets.map(t => {
      const box = el("input", {type: "checkbox", checked: true, "aria-label": "対象にする: " + t.rel});
      box.addEventListener("change", () => { box.checked ? st.excluded.delete(t.key) : st.excluded.add(t.key); refresh(); });
      return el("tr", {}, el("td", {}, box), el("td", {class: "path mono"}, t.rel),
        el("td", {class: "num"}, human(t.size)), el("td", {class: "num"}, "約 " + human(t.est_saved)), el("td", {}, t.method_label || t.method));
    });
    frame(steps, 1, [sum,
      r.skipped.length ? el("div", {class: "danger-box"}, el("b", {}, `${r.skipped.length} 件は事前検証で外しました`),
        el("ul", {}, ...r.skipped.map(x => el("li", {}, `${x.rel}: ${x.why}`)))) : null,
      st.targets.length ? el("div", {class: "tablewrap"}, el("table", {},
        el("thead", {}, el("tr", {}, el("th", {}, "対象"), el("th", {}, "圧縮するもの"), el("th", {class: "num"}, "サイズ"), el("th", {class: "num"}, "削減の見込み"), el("th", {}, "方式"))),
        el("tbody", {}, ...rows))) : el("div", {class: "empty"}, "圧縮できる対象がありません。"),
      el("label", {for: "clistChecked", style: "display:flex;gap:8px;align-items:center"}, chk, "上の一覧をすべて確認しました")],
      [cancelBtn(), next]);
    refresh();
  }

  function step3() {
    const fl = selected().filter(t => t.flagged);
    if (!fl.length) return step4();
    const next = el("button", {type: "button", class: "primary", disabled: true, onclick: step4}, "次へ");
    const refresh = () => { next.disabled = !fl.every(t => st.decisions[t.key]); };
    frame(steps, 2, [el("p", {}, "リスクが低でないものです。1件ずつ決めてください。"),
      ...fl.map(t => {
        const yes = el("button", {type: "button", class: "yes"}, "圧縮する"), no = el("button", {type: "button", class: "no"}, "対象から外す");
        const set = v => { st.decisions[t.key] = v; yes.setAttribute("aria-pressed", String(v === "yes")); no.setAttribute("aria-pressed", String(v === "no")); refresh(); };
        yes.onclick = () => set("yes"); no.onclick = () => set("no");
        return el("div", {class: "card", style: "grid-template-columns:minmax(0,1fr)"}, el("div", {class: "mono"}, t.rel), el("div", {}, t.reason), el("div", {class: "decide"}, yes, no));
      })], [cancelBtn(), next]);
    refresh();
  }

  function step4() {
    const list = selected();
    if (!list.length) { frame(steps, 3, [el("div", {class: "empty"}, "対象がすべて外されたため、何もしません。")], [el("button", {type: "button", onclick: () => dlg.close()}, "閉じる")]); return; }
    const input = el("input", {type: "text", inputmode: "numeric", id: "ccountInput", autocomplete: "off", style: "max-width:10em"});
    const go = el("button", {type: "button", class: "primary", disabled: true, onclick: () => run(input.value)}, `${list.length} 件を圧縮する`);
    input.addEventListener("input", () => go.disabled = input.value.trim() !== String(list.length));
    frame(steps, 3, [el("p", {}, "最終確認: ", el("b", {}, `${list.length} 件 / ${human(list.reduce((a, t) => a + t.size, 0))}`), " を圧縮します。"),
      el("label", {class: "field", for: "ccountInput"}, `圧縮する件数を数字で入力してください（${list.length}）`, input)], [cancelBtn(), go]);
    input.focus();
  }

  async function run(count) {
    const list = selected();
    frame(steps, steps.length, [el("p", {}, "圧縮しています…（大きいファイルは時間がかかります）")], []);
    try {
      const r = await api("/api/compress", {digest: st.digest, plan_digest: digestAtOpen, selected: list.map(t => t.key),
        backup: st.backup, list_checked: st.list_checked, flagged_confirmed: list.filter(t => t.flagged).map(t => t.key), count});
      const s = r.summary;
      frame(steps, steps.length, [
        el("div", {class: r.status === "complete" ? "note-box" : "danger-box"}, el("b", {},
          `完了 ${s.done} 件 / 変更なし ${s.unchanged} 件 / 要確認 ${s.needs_check} 件 / 未処理 ${s.not_started} 件（状態: ${r.status}）`)),
        el("p", {}, s.measured_files ? `実測（ディスク上のサイズの変化、ファイル単位）: ${human(s.measured_saved)} 減（${s.measured_files} 件）` : "実測: 不明（この環境では測れませんでした）"),
        r.problems.length ? el("ul", {}, ...r.problems.map(x => el("li", {}, `${x.path}: ${x.status} ${x.why}`))) : null,
        el("p", {class: "hint"}, "元に戻す（展開する）には「圧縮の記録」タブを使います。")],
        [el("button", {type: "button", class: "primary", onclick: () => { dlg.close(); load(); }}, "閉じる")]);
    } catch (e) {
      frame(steps, steps.length, [el("div", {class: "danger-box"}, el("b", {}, "実行しませんでした: "), e.message)],
        [el("button", {type: "button", onclick: () => dlg.close()}, "閉じる")]);
    }
  }
  step1();
}
$("#compressBtn").onclick = compressWizard;

async function loadCompressLogs() {
  let r;
  try { r = await api("/api/compress/logs"); } catch (e) { return setStatus(e.message, true); }
  const box = $("#tab-clogs");
  if (!r.logs.length) return box.replaceChildren(el("div", {class: "empty"}, "圧縮の記録はまだありません。"));
  box.replaceChildren(...r.logs.map(l => el("div", {class: "card"},
    el("div", {},
      el("div", {class: "head"}, el("b", {}, l.name), el("span", {class: "pill"}, `状態 ${l.status}`),
        el("span", {class: "pill low"}, `完了 ${l.summary.done}`), l.summary.restored ? el("span", {class: "pill"}, `展開済み ${l.summary.restored}`) : null,
        l.summary.needs_check ? el("span", {class: "pill high"}, `要確認 ${l.summary.needs_check}`) : null),
      el("dl", {class: "what"}, el("dt", {}, "記録"), el("dd", {class: "mono"}, l.log),
        el("dt", {}, "ファイル"), el("dd", {class: "mono", style: "white-space:pre-wrap"}, l.files.map(f => `[${f.status}] ${f.path}${f.why ? " — " + f.why : ""}`).join("\n")))),
    el("button", {type: "button", disabled: !l.summary.done, onclick: () => uncompressDialog(l)}, "展開して元に戻す…"))));
}

function uncompressDialog(l) {
  openDialog("圧縮したものを展開して元に戻す");
  frame(["確認"], 0, [el("p", {}, `${l.summary.done} 件を展開して、圧縮する前の状態に戻します。中身・名前・場所は変わりません。展開には空き容量が必要です。`)],
    [cancelBtn(), el("button", {type: "button", class: "primary", onclick: async () => {
      try { const r = await api("/api/uncompress", {log: l.log, confirmed: true});
        frame(["確認"], 1, [el("div", {class: "note-box"}, `${r.restored} 件を展開しました。`), el("ul", {class: "log"}, ...r.log.map(x => el("li", {}, x)))],
          [el("button", {type: "button", class: "primary", onclick: () => { dlg.close(); loadCompressLogs(); }}, "閉じる")]);
      } catch (e) { setStatus(e.message, true); }
    }}, "展開する")]);
}

for (const b of document.querySelectorAll(".tabs button")) b.onclick = () => {
  TAB = b.dataset.tab;
  for (const x of document.querySelectorAll(".tabs button")) x.setAttribute("aria-selected", String(x === b));
  for (const t of ["proposals", "large", "info", "quarantine", "clogs"]) $("#tab-" + t).hidden = t !== TAB;
  if (TAB === "quarantine") loadQuarantine();
  if (TAB === "clogs") loadCompressLogs();
};
load();
</script>
</body>
</html>
"""
PAGE = _PAGE.replace("%%CSS%%", webbase.BASE_CSS).replace("%%JS%%", webbase.BASE_JS)
