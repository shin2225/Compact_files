# SPDX-License-Identifier: MIT
# Copyright (c) 2026 shin2225
"""compacter.toml の読み書きと、パスごとのモードの決定。

例:
    default_mode = "active"

    [settings]
    cold_days = 180        # recommended モードで「あまり使っていない」とみなす日数
    min_dup_size = 4096    # これより小さい重複は提案しない
    large_top = 30         # 大きいファイルの一覧に出す件数

    [[folder]]
    path = "D:/Backup"
    mode = "archive"
    level = 1
    note = "外付けディスクのバックアップ"
"""
from __future__ import annotations

import os
import tomllib
from dataclasses import dataclass, field
from pathlib import Path

MODES = ("active", "recommended", "archive")
MODE_LABEL = {
    "active": "active（よく使う）",
    "recommended": "recommended（おすすめ・中間）",
    "archive": "archive（長期保存・バックアップ）",
}
MODE_HELP = {
    "active": "提案だけ。圧縮はせず、重複は一覧を見せるのが中心。日常的に使うフォルダ向け",
    "recommended": "不要ファイルの一括処理と、しばらく使っていないファイルの軽い圧縮を提案。迷ったらこれ",
    "archive": "容量の効率を優先。重複は実体を共有し、強く圧縮する。ほとんど書き換えないバックアップ向け",
}
LEVEL_HELP = {
    1: "ファイルごとの圧縮と、重複の実体共有だけ（壊れにくさ優先・既定）",
    2: "1 に加えて、部分一致の差分保存（未実装）",
    3: "似たファイルをまとめたアーカイブ（効率最大・未実装）",
}

DEFAULT_SETTINGS = {"cold_days": 180, "min_dup_size": 4096, "large_top": 30}


@dataclass
class FolderRule:
    path: str
    mode: str = "active"
    level: int = 1
    note: str = ""

    def validate(self) -> None:
        if self.mode not in MODES:
            raise ValueError(f"不明なモード: {self.mode}（{', '.join(MODES)} のどれか）")
        if self.level not in LEVEL_HELP:
            raise ValueError(f"不明なレベル: {self.level}（1〜3）")


@dataclass
class Config:
    default_mode: str = "active"
    settings: dict = field(default_factory=lambda: dict(DEFAULT_SETTINGS))
    folders: list[FolderRule] = field(default_factory=list)

    def validate(self) -> None:
        if self.default_mode not in MODES:
            raise ValueError(f"不明な default_mode: {self.default_mode}")
        for f in self.folders:
            f.validate()

    def mode_for(self, path: Path) -> tuple[str, int, str | None]:
        """(mode, level, 一致したフォルダ) を返す。一番深く一致したルールを使う。"""
        target = _norm(path)
        best: FolderRule | None = None
        best_len = -1
        for f in self.folders:
            base = _norm(Path(f.path).expanduser())
            if target == base or target.startswith(base.rstrip(os.sep) + os.sep):
                if len(base) > best_len:
                    best, best_len = f, len(base)
        if best is None:
            return self.default_mode, 1, None
        return best.mode, best.level, best.path

    def to_dict(self) -> dict:
        return {
            "default_mode": self.default_mode,
            "settings": dict(self.settings),
            "folders": [vars(f).copy() for f in self.folders],
        }

    @classmethod
    def from_dict(cls, d: dict) -> "Config":
        settings = dict(DEFAULT_SETTINGS)
        settings.update({k: int(v) for k, v in (d.get("settings") or {}).items() if k in DEFAULT_SETTINGS})
        raw = d.get("folders") or d.get("folder") or []
        if not isinstance(raw, list) or not all(isinstance(f, dict) for f in raw):
            raise ValueError("設定ファイルの形式が違います。フォルダは [[folder]] の表で、path と mode を書いてください")
        folders = [
            FolderRule(path=str(f["path"]), mode=f.get("mode", "active"),
                       level=int(f.get("level", 1)), note=str(f.get("note", "")))
            for f in raw
            if str(f.get("path", "")).strip()
        ]
        c = cls(default_mode=d.get("default_mode", "active"), settings=settings, folders=folders)
        c.validate()
        return c


def _norm(p: Path) -> str:
    # Windows ではドライブ名と大文字・小文字を区別しない
    return os.path.normcase(os.path.abspath(str(p)))


def load_config(path: Path | None) -> Config:
    if path is None or not Path(path).exists():
        return Config()
    with open(path, "rb") as f:
        return Config.from_dict(tomllib.load(f))


def _q(s: str) -> str:
    return '"' + s.replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n") + '"'


def dumps(c: Config) -> str:
    c.validate()
    lines = [
        "# Compacter の設定ファイル。GUI（python -m compacter gui）からも編集できます。",
        "# mode: active（よく使う） / recommended（おすすめ・中間） / archive（長期保存）",
        "# 設定していないフォルダは default_mode になります。",
        f"default_mode = {_q(c.default_mode)}",
        "",
        "[settings]",
    ]
    lines += [f"{k} = {int(v)}" for k, v in c.settings.items()]
    for f in c.folders:
        lines += ["", "[[folder]]", f"path = {_q(f.path)}", f"mode = {_q(f.mode)}", f"level = {f.level}"]
        if f.note:
            lines.append(f"note = {_q(f.note)}")
    return "\n".join(lines) + "\n"


def save_config(c: Config, path: Path) -> None:
    text = dumps(c)
    tomllib.loads(text)  # 書いた内容を読み直せることを確かめる
    tmp = Path(path).with_suffix(".toml.tmp")
    tmp.write_text(text, encoding="utf-8")
    os.replace(tmp, path)
