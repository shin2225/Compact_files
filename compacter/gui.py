# SPDX-License-Identifier: MIT
# Copyright (c) 2026 shin2225
"""compacter.toml を編集するローカルの Web 画面（標準ライブラリのみ）。

    python -m compacter gui [--config compacter.toml] [--port 0] [--no-browser]

- 127.0.0.1 だけで待ち受け、起動ごとのランダムなトークンがないと操作できない。
- この画面が変更するのは設定ファイルだけで、整理の対象のファイルには一切触れない。
"""
from __future__ import annotations

import os
from pathlib import Path

from . import webbase
from .webbase import TokenHandler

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


class ConfigHandler(TokenHandler):
    config_path: Path = Path("compacter.toml")

    def do_GET(self):
        if not self.ok_request():
            return self.forbidden()
        if self.route == "/":
            return self.html(PAGE)
        if self.route == "/api/config":
            cfg = load_config(self.config_path)
            return self.json({
                "config_path": str(self.config_path), "exists": self.config_path.exists(),
                "config": cfg.to_dict(), "toml": dumps(cfg),
                "meta": {"modes": MODES, "mode_label": MODE_LABEL, "mode_help": MODE_HELP,
                         "level_help": LEVEL_HELP, "setting_help": SETTING_HELP,
                         "default_settings": DEFAULT_SETTINGS},
            })
        if self.route == "/api/dirs":
            return self.json(list_dirs(self.query.get("path")))
        self.send(404, b"not found", "text/plain")

    def do_POST(self):
        if not self.ok_request():
            return self.json({"error": "トークンが違います"}, 403)
        try:
            body = self.body()
            if self.route == "/api/preview":
                return self.json({"toml": dumps(Config.from_dict(body))})
            if self.route == "/api/save":
                cfg = Config.from_dict(body)
                save_config(cfg, self.config_path)
                return self.json({"saved": str(self.config_path), "toml": dumps(cfg)})
            if self.route == "/api/suggest":
                cold = int(body.get("cold_days") or DEFAULT_SETTINGS["cold_days"])
                return self.json(suggest_mode(Path(body["path"]), cold_days=cold))
        except (ValueError, KeyError, OSError) as e:
            return self.json({"error": str(e)}, 400)
        self.json({"error": "not found"}, 404)


def serve(config_path: Path, port: int = 0, open_browser: bool = True) -> None:
    config_path = Path(config_path).resolve()
    handler = type("C", (ConfigHandler,), {"config_path": config_path})
    webbase.serve(handler, port, open_browser, "設定画面", [f"設定ファイル: {config_path}"])


_PAGE = r"""<!doctype html>
<html lang="ja">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Compacter 設定</title>
<style>
%%CSS%%</style>
</head>
<body>
<header>
  <h1>Compacter 設定 <span class="alpha" title="alpha 版です。仕様や記録の形式が変わることがあります。実行前に必ずバックアップを取ってください。">alpha</span></h1>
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
%%JS%%
let META = null, state = null, dirty = false, uid = 0;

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
PAGE = _PAGE.replace("%%CSS%%", webbase.BASE_CSS).replace("%%JS%%", webbase.BASE_JS)
