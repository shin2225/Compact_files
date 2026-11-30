# 作業指示書: 圧縮の実行（ファイルシステムの透過圧縮）

> 状態: **Codex のレビュー待ち**。レビューが終わるまで実装を始めないこと。
> 担当: Claude Code（Windows / Linux の実機で動かせる環境）

## 1. 目的

今の Compacter は、圧縮の**効果を見積もるだけ**です（`plan.json` の `info` に入る `kind: "compress"`）。
これを、**ファイルの中身を変えずに**ディスク上のサイズだけを減らす「透過圧縮」として実行できるようにします。

- 対象のモード: `recommended`（軽い圧縮）と `archive`（強い圧縮、レベル1）。`active` では提案しない（今と同じ）。
- 透過圧縮では、ユーザーから見たファイルの内容、パス、名前は変わらない。ここが重複の隔離や削除との大きな違い。

## 2. 今の実装（読む順番）

| ファイル | 内容 |
|---|---|
| `DESIGN.md` の 0・5・6 節 | 方針（検出 → 状況の判断 → 方法の提案）、モード、確認フロー |
| `compacter/compress.py` | `estimate_ratio()`（先頭 1 MB を zstd または zlib で試しに圧縮）、`ALREADY_COMPRESSED`、`algorithm_hint()` |
| `compacter/plan.py` | `build_plan()` の「圧縮の見積もり」部分。今は `info` にフォルダ単位で入れている |
| `compacter/actions.py` | `apply_plan()` / `undo()` / `purge()`、manifest の形式、実行直前の再検証 |
| `compacter/confirm.py` | 多段の確認フロー。`validate_web_confirmation()` はサーバー側での検証 |
| `compacter/review_gui.py` | review の GUI。承認、隔離のウィザード |

## 3. やること

### 3.1 提案にする
- `info` の `kind: "compress"` を、**実行できる提案**（`proposals` の `kind: "compress"`、`action: "compress"`）に移す。
  - 1提案 = 1フォルダ（今の見積もりの単位）とし、`files` に対象のファイルを列挙する（パス、サイズ、mtime、ハッシュ）。
  - `bytes_saved` は見積もりの値。**推定値であること**を表示ではっきりさせる（「約」を付ける）。
- リスクは `low` を基本にする。ただし、書き込みが多そうなファイル（最近更新されたもの、`*.log` で `cold_days` 未満のものなど）は除外するか、リスクを上げる。

### 3.2 バックエンド（OS とファイルシステムごと）

| 環境 | 方式（案） | 状態 |
|---|---|---|
| Windows・NTFS・recommended | `compact /c /exe:xpress8k <file>`（または `/c` の既定の LZNT1） | **要確認**: どちらがよいか |
| Windows・NTFS・archive | `compact /c /exe:lzx <file>` | 出典あり（下記）。書き込みのために開くと展開される性質がある |
| Linux・btrfs | `btrfs property set <file> compression zstd` を設定してから、`btrfs filesystem defragment -czstd <file>` で既存のデータを再圧縮する | **未確認**。コマンド、権限、他のファイルとの共有（reflink、スナップショット）への影響を確かめること |
| それ以外（ext4、XFS、FAT、exFAT など） | 対応しない。提案を作らないか、「このファイルシステムでは透過圧縮できない」と情報として表示する | ― |
| macOS（APFS） | 当面は対象外（できたらでよい） | ― |

- **ファイルシステムの判定**: Windows は `GetVolumeInformationW`（ctypes）など、Linux は `/proc/self/mountinfo` などで判定する。ファイルごとではなく、マウントポイントごとにキャッシュする。
- **外部コマンドは `subprocess.run([...], shell=False)`** で実行し、パスを引数としてそのまま渡す（シェルを通さない）。タイムアウトを設ける。
- **実際に減った量を測る**: Windows は `GetCompressedFileSizeW`、Linux は `st_blocks * 512`（btrfs では正確でない可能性がある。`compsize` コマンドがあれば使う。**要確認**）。

### 3.3 実行と再検証（actions.py）
- `apply_plan()` に `action == "compress"` を加える。**隔離はしない**（中身が変わらないため）。
- 実行の直前: サイズ、mtime、ハッシュが plan と同じか確かめる（今の `_unchanged()` と同じ考え方）。
- 実行の直後: **ハッシュを取り直し、変わっていないことを確かめる**。変わっていたら、その時点で処理を止めて報告する。
- mtime が変わらないことも確かめる（compact や defragment は mtime を変えない想定。**要確認**）。
- manifest には `"action": "compress"`、方式、圧縮前後のディスク上のサイズを記録する。

### 3.4 元に戻す（undo）
- Windows: `compact /u <file>`。Linux（btrfs）: `btrfs property set <file> compression none` のあと、展開して書き直す方法を確認する（**要確認**）。
- undo の前後でもハッシュが変わらないことを確かめる。
- 透過圧縮は purge（完全削除）の対象にしない。

### 3.5 確認フロー
- 中身が変わらない操作なので、隔離より確認を軽くしてよい: **バックアップの確認 → 一覧 → 件数**（1件ずつの確認と確認文字列はなし）。
- ただし、ステップ1では次の注意を必ず表示する。
  - 圧縮したファイルは、読み書きのときに CPU を使う
  - Windows の LZX は、書き込みのために開くと展開される
  - 古い OS や他の環境では開けないことがある（LZX は Windows 7 / 8.1 以前で開けないという情報がある）
- CLI（`confirm.run`）と GUI（`review_gui.py` のウィザード、`validate_web_confirmation`）の両方に入れる。

## 4. 受け入れ条件

- [ ] `recommended` と `archive` のフォルダで、圧縮の提案が `proposals` に出る。`active` では出ない
- [ ] 圧縮の前後と undo の前後で、すべての対象ファイルのハッシュと mtime が変わらない（テストで確かめる）
- [ ] 対応していないファイルシステムでは、提案を作らないか、理由付きの情報として表示する
- [ ] 外部コマンドはモック（`unittest.mock.patch("subprocess.run")`）で単体テストする。実機での確認手順を `docs/` に書く
- [ ] Windows（NTFS）と Linux（btrfs）の実機で、圧縮 → 確認 → undo を1回ずつ通した記録を PR に書く
- [ ] 既存のテストがすべて通る（`python -m unittest discover -s tests -t .`）
- [ ] 外部ライブラリを追加しない（標準ライブラリのみ。`compression.zstd` は任意のモジュールなので、ない場合の分岐を残す）

## 5. やらないこと

- 圧縮のために元のファイルを消したり、アーカイブ（zip、7z、tar.zst）に置き換えたりしない（archive レベル3の範囲。別の作業）
- `active` モードでは圧縮を提案しない
- 確認フローを省く経路を作らない

## 6. Codex にレビューしてほしい点

1. 透過圧縮を「中身が変わらない操作」とみなし、確認を軽くする判断は妥当か
2. Windows の recommended で使う方式（XPRESS8K か LZNT1 か）の選び方
3. btrfs の手順（property と defragment）の正しさと、reflink やスナップショットで共有しているデータへの影響（defragment で共有が外れて、かえって容量が増えることがないか）
4. ディスク上のサイズの測り方（`GetCompressedFileSizeW`、`st_blocks`、`compsize`）
5. 実行の前後でハッシュを取り直すコスト（大きいファイルで時間がかかる）と、その代わりになる方法があるか

## 参考

- Microsoft Learn: compact — `/exe` の方式（XPRESS4K / 8K / 16K / LZX）: https://learn.microsoft.com/windows-server/administration/windows-commands/compact
- Microsoft Learn: CompactOS — `/exe` で圧縮したファイルは書き込みのために開くと展開される: https://learn.microsoft.com/en-us/windows/iot/iot-enterprise/optimize/compactos
- LZX で圧縮したファイルは Windows 7 / 8.1 以前で開けない（第三者の解説）: https://winaero.com/ntfs-lzx-compress-algorithm-windows-10
- PEP 784（`compression.zstd`）: https://peps.python.org/pep-0784/
