"""compacter.toml を編集するローカルの Web 画面（標準ライブラリのみ）。

    python -m compacter gui [--config compacter.toml] [--port 0] [--no-browser]

- 127.0.0.1 だけで待ち受け、起動ごとのランダムなトークンがないと操作できない。
- この画面が変更するのは設定ファイルだけで、整理の対象のファイルには一切触れない。
"""
from __future__ import annotations

import json
import os
import secrets
import threading
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from .config import (DEFAULT_SETTINGS, LEVEL_HELP, MODE_HELP, MODE_LABEL, MODES, Config,
                     dumps, load_config, save_config)
from .suggest import suggest_mode

SETTING_HELP = {
    "cold_days": "recommended モードで「あまり使っていない」とみなす日数",
    "min_dup_size": "これより小さい重複は提案しない（バイト）",
    "large_top": "大きいファイルの一覧に出す件数",
}


def list_dirs(path: str | None) -> dict:
    if not path:
        if os.name == "nt":
            import string
            drives = [f"{d}:\\" for d in string.ascii_uppercase if os.path.exists(f"{d}:\\")]
            return {"path": "", "parent": None, "dirs": drives}
        path = str(Path.home())
    p = Path(path).expanduser().resolve()
    dirs = []
    try:
        for e in sorted(os.scandir(p), key=lambda e: e.name.lower()):
            try:
                if e.is_dir(follow_symlinks=False) and not e.name.startswith("."):
                    dirs.append(e.path)
            except OSError:
                pass
    except OSError as e:
        return {"path": str(p), "parent": str(p.parent), "dirs": [], "error": str(e)}
    parent = None if p.parent == p else str(p.parent)
    if parent is None and os.name == "nt":
        parent = ""
    return {"path": str(p), "parent": parent, "dirs": dirs}


def make_handler(config_path: Path, token: str):
    class H(BaseHTTPRequestHandler):
        def log_message(self, *a):  # 標準出力を静かにする
            pass

        def _ok_request(self) -> bool:
            host = (self.headers.get("Host") or "").split(":")[0]
            if host not in {"127.0.0.1", "localhost"}:
                return False
            q = parse_qs(urlparse(self.path).query)
            return secrets.compare_digest(q.get("t", [""])[0], token)

        def _send(self, code: int, body: bytes, ctype: str):
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.end_headers()
            self.wfile.write(body)

        def _json(self, obj, code=200):
            self._send(code, json.dumps(obj, ensure_ascii=False).encode(), "application/json; charset=utf-8")

        def _body(self) -> dict:
            n = int(self.headers.get("Content-Length") or 0)
            return json.loads(self.rfile.read(n) or b"{}")

        def do_GET(self):
            if not self._ok_request():
                return self._send(403, "トークンが違います。起動時に表示された URL を開いてください。".encode(),
                                  "text/plain; charset=utf-8")
            u = urlparse(self.path)
            if u.path == "/":
                return self._send(200, PAGE.encode(), "text/html; charset=utf-8")
            if u.path == "/api/config":
                cfg = load_config(config_path)
                return self._json({
                    "config_path": str(config_path), "exists": config_path.exists(),
                    "config": cfg.to_dict(), "toml": dumps(cfg),
                    "meta": {"modes": MODES, "mode_label": MODE_LABEL, "mode_help": MODE_HELP,
                             "level_help": LEVEL_HELP, "setting_help": SETTING_HELP,
                             "default_settings": DEFAULT_SETTINGS},
                })
            if u.path == "/api/dirs":
                q = parse_qs(u.query)
                return self._json(list_dirs(q.get("path", [None])[0]))
            self._send(404, b"not found", "text/plain")

        def do_POST(self):
            if not self._ok_request():
                return self._json({"error": "トークンが違います"}, 403)
            u = urlparse(self.path)
            try:
                body = self._body()
                if u.path == "/api/preview":
                    return self._json({"toml": dumps(Config.from_dict(body))})
                if u.path == "/api/save":
                    cfg = Config.from_dict(body)
                    save_config(cfg, config_path)
                    return self._json({"saved": str(config_path), "toml": dumps(cfg)})
                if u.path == "/api/suggest":
                    cold = int(body.get("cold_days") or DEFAULT_SETTINGS["cold_days"])
                    return self._json(suggest_mode(Path(body["path"]), cold_days=cold))
            except (ValueError, KeyError, OSError) as e:
                return self._json({"error": str(e)}, 400)
            self._json({"error": "not found"}, 404)

    return H


def serve(config_path: Path, port: int = 0, open_browser: bool = True) -> None:
    config_path = Path(config_path).resolve()
    token = secrets.token_urlsafe(16)
    httpd = ThreadingHTTPServer(("127.0.0.1", port), make_handler(config_path, token))
    url = f"http://127.0.0.1:{httpd.server_address[1]}/?t={token}"
    print(f"設定画面: {url}")
    print(f"設定ファイル: {config_path}")
    print("終了するには Ctrl+C を押してください。")
    if open_browser:
        threading.Timer(0.5, lambda: webbrowser.open(url)).start()
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print("\n終了しました。")
    finally:
        httpd.server_close()


PAGE = r"""<!doctype html>
<html lang="ja">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Compacter 設定</title>
<style>
/* 左に設定の編集、右に保存される compacter.toml のプレビュー。狭い画面では縦に並ぶ */
:root {
  --bg: #f5f6f4; --surface: #ffffff; --fg: #1d2421; --muted: #5e6b65; --line: #d9dfdb;
  --accent: #2f6f5e; --accent-fg: #ffffff; --accent-soft: #e3efea;
  --active: #3d6fb0; --recommended: #2f6f5e; --archive: #8a5a2b;
  --warn: #a4471f; --code-bg: #eef1ee;
  --font-ui: "Segoe UI", "Hiragino Sans", "Noto Sans JP", "Yu Gothic UI", system-ui, sans-serif;
  --font-mono: "Cascadia Mono", "Consolas", "SFMono-Regular", "Noto Sans Mono", monospace;
  color-scheme: light;
}
@media (prefers-color-scheme: dark) { :root:not([data-theme="light"]) {
  --bg: #151a18; --surface: #1d2422; --fg: #e4ebe7; --muted: #9aa8a1; --line: #33403b;
  --accent: #6cbfa6; --accent-fg: #0f1513; --accent-soft: #233a33;
  --active: #8db4ea; --recommended: #6cbfa6; --archive: #d9a46a;
  --warn: #f0916a; --code-bg: #111614; color-scheme: dark; } }
:root[data-theme="dark"] {
  --bg: #151a18; --surface: #1d2422; --fg: #e4ebe7; --muted: #9aa8a1; --line: #33403b;
  --accent: #6cbfa6; --accent-fg: #0f1513; --accent-soft: #233a33;
  --active: #8db4ea; --recommended: #6cbfa6; --archive: #d9a46a;
  --warn: #f0916a; --code-bg: #111614; color-scheme: dark; }
* { box-sizing: border-box; }
body { margin: 0; background: var(--bg); color: var(--fg); font: 14px/1.6 var(--font-ui); }
header { padding-block: 18px; padding-inline: max(16px, 3vw); border-bottom: 1px solid var(--line);
  display: flex; flex-wrap: wrap; gap: 8px 16px; align-items: baseline; justify-content: space-between; }
h1 { font-size: 18px; margin: 0; letter-spacing: .02em; }
h2 { font-size: 15px; margin: 0 0 4px; }
.path { font-family: var(--font-mono); font-size: 12px; color: var(--muted); overflow-wrap: anywhere; }
main { display: grid; grid-template-columns: minmax(0, 1.6fr) minmax(0, 1fr); gap: 20px;
  padding-block: 20px 96px; padding-inline: max(16px, 3vw); }
@media (max-width: 900px) { main { grid-template-columns: minmax(0, 1fr); } }
section { display: flex; flex-direction: column; gap: 12px; min-width: 0; }
.panel { background: var(--surface); border: 1px solid var(--line); border-radius: 8px; padding: 16px;
  display: flex; flex-direction: column; gap: 12px; min-width: 0; }
.hint { color: var(--muted); font-size: 13px; margin: 0; }
.modes { display: grid; grid-template-columns: repeat(3, minmax(0, 1fr)); gap: 8px; }
@media (max-width: 560px) { .modes { grid-template-columns: minmax(0, 1fr); } }
.mode { border: 1.5px solid var(--line); border-radius: 6px; padding: 8px 10px; cursor: pointer;
  display: flex; flex-direction: column; gap: 2px; background: var(--surface); text-align: left;
  color: var(--fg); font: inherit; }
.mode b { font-size: 13px; }
.mode span { font-size: 12px; color: var(--muted); line-height: 1.45; }
.mode[aria-pressed="true"] { border-color: var(--mc); background: color-mix(in srgb, var(--mc) 10%, var(--surface)); }
.mode[data-m="active"] { --mc: var(--active); }
.mode[data-m="recommended"] { --mc: var(--recommended); }
.mode[data-m="archive"] { --mc: var(--archive); }
.mode:focus-visible, button:focus-visible, input:focus-visible, select:focus-visible {
  outline: 2px solid var(--accent); outline-offset: 2px; }
.folder { border: 1px solid var(--line); border-left: 4px solid var(--mc, var(--line)); border-radius: 6px;
  padding: 12px; display: flex; flex-direction: column; gap: 10px; }
.folder[data-m="active"] { --mc: var(--active); }
.folder[data-m="recommended"] { --mc: var(--recommended); }
.folder[data-m="archive"] { --mc: var(--archive); }
.row { display: flex; flex-wrap: wrap; gap: 8px; align-items: center; }
.row > input[type=text] { flex: 1 1 240px; min-width: 0; }
input, select { font: inherit; color: var(--fg); background: var(--bg); border: 1px solid var(--line);
  border-radius: 5px; padding: 6px 8px; }
input.mono { font-family: var(--font-mono); font-size: 13px; }
label.field { display: flex; flex-direction: column; gap: 4px; font-size: 13px; }
label.field small { color: var(--muted); }
.settings { display: grid; grid-template-columns: repeat(auto-fit, minmax(180px, 1fr)); gap: 12px; }
button { font: inherit; border-radius: 5px; padding: 6px 12px; cursor: pointer; border: 1px solid var(--line);
  background: var(--surface); color: var(--fg); }
button.primary { background: var(--accent); color: var(--accent-fg); border-color: var(--accent); font-weight: 600; }
button.ghost { background: transparent; }
button.danger { color: var(--warn); border-color: transparent; background: transparent; }
.suggest { background: var(--accent-soft); border-radius: 5px; padding: 8px 10px; font-size: 13px;
  display: flex; flex-wrap: wrap; gap: 6px 12px; align-items: center; }
.suggest ul { margin: 0; padding-left: 18px; color: var(--muted); flex-basis: 100%; }
pre { margin: 0; background: var(--code-bg); border: 1px solid var(--line); border-radius: 6px; padding: 12px;
  font: 12.5px/1.55 var(--font-mono); overflow-x: auto; white-space: pre; }
.sticky { position: sticky; top: 12px; }
.bar { position: fixed; left: 0; right: 0; bottom: 0; background: var(--surface); border-top: 1px solid var(--line);
  padding-block: 10px calc(10px + env(safe-area-inset-bottom, 0px));
  padding-inline: max(16px, 3vw); display: flex; gap: 12px; align-items: center; justify-content: flex-end; flex-wrap: wrap; }
#status { margin-right: auto; color: var(--muted); font-size: 13px; }
#status.err { color: var(--warn); }
dialog { border: 1px solid var(--line); border-radius: 8px; background: var(--surface); color: var(--fg);
  width: min(560px, calc(100vw - 32px)); padding: 16px; }
dialog::backdrop { background: rgb(0 0 0 / .35); }
.dirlist { max-height: 50vh; overflow: auto; border: 1px solid var(--line); border-radius: 5px; margin: 8px 0; }
.dirlist button { display: block; width: 100%; text-align: left; border: 0; border-bottom: 1px solid var(--line);
  border-radius: 0; font-family: var(--font-mono); font-size: 13px; overflow-wrap: anywhere; }
.empty { color: var(--muted); font-size: 13px; padding: 12px; border: 1px dashed var(--line); border-radius: 6px; }
@media (prefers-reduced-motion: no-preference) { .mode, button { transition: background .12s, border-color .12s; } }
</style>
</head>
<body>
<header>
  <h1>Compacter 設定</h1>
  <div class="path" id="cfgpath"></div>
</header>
<main>
  <section>
    <div class="panel">
      <h2>設定していないフォルダのモード</h2>
      <p class="hint">下の一覧にないフォルダは、ここで選んだモードで扱います。迷ったら active（一番慎重）にしておくと安全です。</p>
      <div class="modes" id="defaultModes" role="group" aria-label="既定のモード"></div>
    </div>

    <div class="panel">
      <div class="row" style="justify-content: space-between">
        <h2>フォルダごとのモード</h2>
        <button class="primary" id="addFolder" type="button">フォルダを追加</button>
      </div>
      <p class="hint">深い階層の設定が優先されます。「推定」を押すと、更新日時の分布からモードを提案します（自動では切り替えません）。</p>
      <div id="folders"></div>
    </div>

    <div class="panel">
      <h2>細かい設定</h2>
      <div class="settings" id="settings"></div>
    </div>
  </section>

  <section>
    <div class="panel sticky">
      <h2>保存される内容（compacter.toml）</h2>
      <p class="hint">この画面で変わるのは設定ファイルだけです。整理の対象のファイルには触れません。</p>
      <pre id="toml"></pre>
    </div>
  </section>
</main>

<div class="bar">
  <span id="status" role="status">読み込み中…</span>
  <button class="ghost" id="reload" type="button">保存せずに読み直す</button>
  <button class="primary" id="save" type="button">保存</button>
</div>

<dialog id="picker">
  <h2>フォルダを選ぶ</h2>
  <div class="path" id="pickPath"></div>
  <div class="dirlist" id="pickList"></div>
  <div class="row" style="justify-content: flex-end">
    <button class="ghost" id="pickCancel" type="button">キャンセル</button>
    <button class="primary" id="pickOk" type="button">このフォルダを選ぶ</button>
  </div>
</dialog>

<script>
const T = new URLSearchParams(location.search).get("t");
const api = (p, body) => fetch(p + (p.includes("?") ? "&" : "?") + "t=" + encodeURIComponent(T),
  body === undefined ? {} : {method: "POST", headers: {"Content-Type": "application/json"}, body: JSON.stringify(body)})
  .then(async r => { const j = await r.json(); if (!r.ok) throw new Error(j.error || r.status); return j; });

let META = null, state = null, dirty = false, uid = 0;
const $ = s => document.querySelector(s);
const el = (tag, attrs = {}, ...kids) => {
  const e = document.createElement(tag);
  for (const [k, v] of Object.entries(attrs)) {
    if (k.startsWith("on")) e.addEventListener(k.slice(2), v);
    else if (v !== false && v != null) e.setAttribute(k, v === true ? "" : v);
  }
  for (const k of kids.flat()) if (k != null) e.append(k);
  return e;
};
function setStatus(msg, err = false) { const s = $("#status"); s.textContent = msg; s.className = err ? "err" : ""; }

function modeButtons(current, onPick, idPrefix) {
  return META.modes.map(m => el("button", {
    type: "button", class: "mode", "data-m": m, id: idPrefix + "-" + m,
    "aria-pressed": String(m === current), onclick: () => onPick(m),
  }, el("b", {}, META.mode_label[m]), el("span", {}, META.mode_help[m])));
}

function changed() { dirty = true; setStatus("未保存の変更があります"); render(); preview(); }

function render() {
  const dm = $("#defaultModes"); dm.replaceChildren(...modeButtons(state.default_mode, m => { state.default_mode = m; changed(); }, "def"));
  const box = $("#folders");
  if (!state.folders.length) {
    box.replaceChildren(el("div", {class: "empty"}, "まだフォルダがありません。「フォルダを追加」から、よく使うフォルダやバックアップのフォルダを登録してください。"));
  } else {
    box.replaceChildren(...state.folders.map((f, i) => folderCard(f, i)));
  }
  const st = $("#settings");
  st.replaceChildren(...Object.keys(META.default_settings).map(k => el("label", {class: "field", for: "set-" + k},
    k, el("input", {type: "number", min: "0", id: "set-" + k, value: state.settings[k],
      onchange: e => { state.settings[k] = parseInt(e.target.value || "0", 10); changed(); }}),
    el("small", {}, META.setting_help[k] || ""))));
}

function folderCard(f, i) {
  f._id ??= ++uid;
  const id = "f" + f._id;
  const levelSel = el("select", {id: id + "-level", disabled: f.mode !== "archive",
    onchange: e => { f.level = parseInt(e.target.value, 10); changed(); }},
    ...Object.entries(META.level_help).map(([lv, help]) => el("option", {
      value: lv, selected: String(f.level) === lv, disabled: lv !== "1"}, `レベル ${lv}: ${help}`)));
  const card = el("div", {class: "folder", "data-m": f.mode},
    el("div", {class: "row"},
      el("input", {type: "text", class: "mono", id: id + "-path", value: f.path, placeholder: "例: D:\\Backup または /home/me/Documents",
        "aria-label": "フォルダのパス", onchange: e => { f.path = e.target.value; f._suggest = null; changed(); }}),
      el("button", {type: "button", onclick: () => pick(f)}, "参照"),
      el("button", {type: "button", onclick: () => suggest(f)}, "推定"),
      el("button", {type: "button", class: "danger", onclick: () => { state.folders.splice(i, 1); changed(); }}, "一覧から外す")),
    el("div", {class: "modes", role: "group", "aria-label": "モード"},
      ...modeButtons(f.mode, m => { f.mode = m; if (m !== "archive") f.level = 1; changed(); }, id)),
    f.mode === "archive" ? el("label", {class: "field", for: id + "-level"}, "archive の強さ", levelSel,
      el("small", {}, "既定はレベル1（壊れにくさ優先）。2と3はまだ実装していません。")) : null,
    el("label", {class: "field", for: id + "-note"}, "メモ",
      el("input", {type: "text", id: id + "-note", value: f.note || "", placeholder: "例: 外付けディスクのバックアップ",
        onchange: e => { f.note = e.target.value; changed(); }})),
    f._suggest ? el("div", {class: "suggest"},
      el("span", {}, "推定: ", el("b", {}, META.mode_label[f._suggest.mode])),
      f._suggest.mode !== f.mode ? el("button", {type: "button", onclick: () => { f.mode = f._suggest.mode; changed(); }}, "このモードにする") : el("span", {}, "（今の設定と同じです）"),
      el("ul", {}, ...f._suggest.reasons.map(r => el("li", {}, r)))) : null,
  );
  return card;
}

function plain() {
  return {default_mode: state.default_mode, settings: state.settings,
    folders: state.folders.filter(f => f.path.trim()).map(({path, mode, level, note}) => ({path, mode, level, note}))};
}
let pv = 0;
async function preview() {
  const n = ++pv;
  try { const r = await api("/api/preview", plain()); if (n === pv) $("#toml").textContent = r.toml; }
  catch (e) { setStatus("設定に問題があります: " + e.message, true); }
}

async function suggest(f) {
  if (!f.path.trim()) return setStatus("先にフォルダのパスを入力してください", true);
  setStatus("推定しています（フォルダを読み取るだけで、変更はしません）…");
  try { f._suggest = await api("/api/suggest", {path: f.path, cold_days: state.settings.cold_days}); setStatus("推定しました"); render(); }
  catch (e) { setStatus("推定できませんでした: " + e.message, true); }
}

let pickTarget = null, pickCur = null;
async function openDir(p) {
  try {
    const r = await api("/api/dirs?path=" + encodeURIComponent(p ?? ""));
    pickCur = r.path;
    $("#pickPath").textContent = r.path || "ドライブを選んでください";
    const items = [];
    if (r.parent !== null && r.parent !== undefined) items.push(el("button", {type: "button", onclick: () => openDir(r.parent)}, ".. （ひとつ上へ）"));
    for (const d of r.dirs) items.push(el("button", {type: "button", onclick: () => openDir(d)}, d));
    if (r.error) items.push(el("div", {class: "empty"}, "開けません: " + r.error));
    $("#pickList").replaceChildren(...items);
  } catch (e) { setStatus(e.message, true); }
}
function pick(f) { pickTarget = f; $("#picker").showModal(); openDir(f.path || null); }
$("#pickCancel").onclick = () => $("#picker").close();
$("#pickOk").onclick = () => { if (pickCur) { pickTarget.path = pickCur; pickTarget._suggest = null; changed(); } $("#picker").close(); };

$("#addFolder").onclick = () => { state.folders.push({path: "", mode: "recommended", level: 1, note: ""}); changed(); };
$("#save").onclick = async () => {
  try { const r = await api("/api/save", plain()); $("#toml").textContent = r.toml; dirty = false; $("#cfgpath").textContent = r.saved; setStatus("保存しました: " + r.saved); }
  catch (e) { setStatus("保存できませんでした: " + e.message, true); }
};
$("#reload").onclick = () => load();
window.addEventListener("beforeunload", e => { if (dirty) { e.preventDefault(); e.returnValue = ""; } });

async function load() {
  try {
    const r = await api("/api/config");
    META = r.meta; state = r.config; dirty = false;
    $("#cfgpath").textContent = r.config_path + (r.exists ? "" : "（まだありません。保存すると作成されます）");
    $("#toml").textContent = r.toml;
    render(); setStatus(r.exists ? "読み込みました" : "新しい設定です");
  } catch (e) { setStatus("読み込めませんでした: " + e.message, true); }
}
load();
</script>
</body>
</html>
"""
