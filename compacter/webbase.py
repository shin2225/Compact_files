# SPDX-License-Identifier: MIT
# Copyright (c) 2026 shin2225
"""ローカルの Web 画面（設定 GUI と review GUI）で共通に使う部品。標準ライブラリのみ。

- 127.0.0.1 だけで待ち受け、起動ごとのランダムなトークンがないと応答しない。
- Host ヘッダーも確かめ、DNS リバインディングで他のサイトから操作されないようにする。
"""
from __future__ import annotations

import json
import secrets
import threading
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse


class TokenHandler(BaseHTTPRequestHandler):
    token = ""

    def log_message(self, *a):  # 標準出力を静かにする
        pass

    def ok_request(self) -> bool:
        host = (self.headers.get("Host") or "").rsplit(":", 1)[0]
        if host not in {"127.0.0.1", "localhost"}:
            return False
        q = parse_qs(urlparse(self.path).query)
        return secrets.compare_digest(q.get("t", [""])[0], self.token)

    def send(self, code: int, body: bytes, ctype: str):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.end_headers()
        self.wfile.write(body)

    def json(self, obj, code=200):
        self.send(code, json.dumps(obj, ensure_ascii=False).encode(), "application/json; charset=utf-8")

    def html(self, page: str):
        self.send(200, page.encode(), "text/html; charset=utf-8")

    def forbidden(self):
        self.send(403, "トークンが違います。起動時に表示された URL を開いてください。".encode(),
                  "text/plain; charset=utf-8")

    def body(self) -> dict:
        n = int(self.headers.get("Content-Length") or 0)
        return json.loads(self.rfile.read(n) or b"{}")

    @property
    def route(self) -> str:
        return urlparse(self.path).path

    @property
    def query(self) -> dict:
        return {k: v[0] for k, v in parse_qs(urlparse(self.path).query).items()}


def serve(handler_cls: type[TokenHandler], port: int, open_browser: bool, title: str, extra: list[str]) -> None:
    token = secrets.token_urlsafe(16)
    handler = type("H", (handler_cls,), {"token": token})
    httpd = ThreadingHTTPServer(("127.0.0.1", port), handler)
    url = f"http://127.0.0.1:{httpd.server_address[1]}/?t={token}"
    print(f"{title}: {url}")
    for line in extra:
        print(line)
    print("終了するには Ctrl+C を押してください。")
    if open_browser:
        threading.Timer(0.5, lambda: webbrowser.open(url)).start()
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print("\n終了しました。")
    finally:
        httpd.server_close()


# 共通の見た目（色はトークンで定義し、ライト・ダークの両方に対応）
BASE_CSS = r"""[hidden] { display: none !important; }
.alpha { font-size: 11px; font-weight: 600; letter-spacing: .06em; text-transform: uppercase; vertical-align: middle;
  color: var(--warn); border: 1px solid var(--warn); border-radius: 4px; padding: 1px 6px; margin-left: 6px; }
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
"""

# 共通の JS（トークン付きの API 呼び出しと要素の生成）
BASE_JS = r"""
const T = new URLSearchParams(location.search).get("t");
const api = (p, body) => fetch(p + (p.includes("?") ? "&" : "?") + "t=" + encodeURIComponent(T),
  body === undefined ? {} : {method: "POST", headers: {"Content-Type": "application/json"}, body: JSON.stringify(body)})
  .then(async r => { const j = await r.json(); if (!r.ok) throw new Error(j.error || r.status); return j; });
const $ = s => document.querySelector(s);
// replaceChildren に null を渡すと "null" と表示されるため、null を除いてから渡す
const _replaceChildren = Element.prototype.replaceChildren;
Element.prototype.replaceChildren = function (...k) { return _replaceChildren.apply(this, k.flat().filter(x => x != null)); };
const el = (tag, attrs = {}, ...kids) => {
  const e = document.createElement(tag);
  for (const [k, v] of Object.entries(attrs)) {
    if (k.startsWith("on")) e.addEventListener(k.slice(2), v);
    else if (v !== false && v != null) e.setAttribute(k, v === true ? "" : v);
  }
  for (const k of kids.flat()) if (k != null) e.append(k);
  return e;
};
function human(n) {
  const u = ["B", "KB", "MB", "GB", "TB"]; let i = 0;
  while (n >= 1024 && i < u.length - 1) { n /= 1024; i++; }
  return i === 0 ? `${n} B` : `${n.toFixed(1)} ${u[i]}`;
}
function setStatus(msg, err = false) { const s = $("#status"); s.textContent = msg; s.className = err ? "err" : ""; }
"""
