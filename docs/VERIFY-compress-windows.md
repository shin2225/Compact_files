# 実機での確認手順: Windows・NTFS の透過圧縮（LZNT1）

> 対象: Compacter 0.3.0a1（alpha）。圧縮の実行は、OS の API を置き換えたテストでしか確かめていません。
> この手順は、**使い捨てのデータ**と、**大切なデータのないテスト用のボリューム**（例: VHDX を作ってマウントしたドライブ）で行ってください。

## 0. 準備

- Windows 10 / 11、Python 3.11 以上。
- テスト用のボリュームを用意する（「ディスクの管理」→「操作」→「VHD の作成」で 1〜2 GB の VHDX を作り、NTFS・アロケーションユニット 4096 バイトでフォーマットする）。以下、このドライブを `T:` とします。
- リポジトリを取得して、そのフォルダで作業する。

## 1. 単体テスト（OS の API はモック）

```bash
python -m unittest discover -s tests -t .
```

すべて OK になることを確かめる。Windows では、本物の NTFS を使うテスト（`NtfsRealTest`）も実行されます。一時フォルダが NTFS でなければ、理由を表示してスキップします。

## 2. テスト用のデータを作る

PowerShell で、よく縮むファイル・縮まないファイル・対象外になるべきファイルを作る。

```powershell
New-Item -ItemType Directory T:\ctest\logs | Out-Null
1..20000 | ForEach-Object { "INFO $_ service started, everything is fine" } | Set-Content T:\ctest\logs\a.log
Copy-Item T:\ctest\logs\a.log T:\ctest\logs\b.log
Add-Content T:\ctest\logs\b.log "different"
$r = New-Object byte[] 2000000; (New-Object Random).NextBytes($r); [IO.File]::WriteAllBytes("T:\ctest\logs\random.bin", $r)
New-Item -ItemType HardLink -Path T:\ctest\logs\a-link.log -Target T:\ctest\logs\b.log | Out-Null
Get-ChildItem T:\ctest\logs | ForEach-Object { $_.LastWriteTime = (Get-Date).AddDays(-400) }
```

## 3. 走査と提案

`T:\ctest\compacter.toml` を作る。

```toml
default_mode = "active"

[[folder]]
path = 'T:\ctest\logs'
mode = "recommended"
```

```bash
python -m compacter scan T:\ctest -c T:\ctest\compacter.toml -o T:\plan.json
```

```bash
python -m compacter show T:\plan.json
```

期待すること:

- 「圧縮の見積もり」に「実行しない理由」が出ない（NTFS・4 KB クラスタなので実行できる）。
- 圧縮の提案に `a.log` だけが入る。`b.log` と `a-link.log` は「ハードリンクが複数ある」、`random.bin` はほとんど縮まないため提案されない。

## 4. 承認と事前検証

```bash
python -m compacter review T:\plan.json
```

圧縮の提案だけを `y` で承認する。

```bash
python -m compacter compress T:\plan.json --dry-run
```

## 5. 圧縮する

圧縮の前の状態を控えておく。

```powershell
Get-Item T:\ctest\logs\a.log | Format-List FullName, Length, LastWriteTime, Attributes
compact T:\ctest\logs\a.log
Get-FileHash -Algorithm SHA256 T:\ctest\logs\a.log
```

```bash
python -m compacter compress T:\plan.json
```

確認の質問に `yes` → `yes` → 件数の順に答える。

期待すること:

- 「完了 1 件」と、実測（ディスク上のサイズの変化）が表示される。
- `compact T:\ctest\logs\a.log` で「圧縮済み」になっている。`Attributes` に `Compressed` が付く。
- `Length`、`LastWriteTime`、`Get-FileHash` の値が圧縮の前と同じ。
- エクスプローラーのプロパティで「ディスク上のサイズ」が小さくなっている。
- `T:\ctest\.compacter_quarantine\compress\<日時>\compress-log.json` ができ、`status` が `done`。

## 6. 拒否されることを確かめる

それぞれ、新しく scan からやり直して確かめる。

| 操作 | 期待すること |
|---|---|
| 圧縮の確認中（件数の入力の前）に、別のウィンドウで `a.log` を書き換えて保存し、件数を入力する | 「内容が違う」または「更新日時が変わっている」で中止し、圧縮しない |
| 別の PowerShell で `$f = [IO.File]::Open('T:\ctest\logs\a.log', 'Open', 'ReadWrite', 'ReadWrite')` として書き込み用に開いたまま実行する（終わったら `$f.Close()`） | 「開けない（使用中…）」でスキップする |
| 事前検証のあと、`a.log` を別名に変えて同じ名前の新しいファイルを置く | 「別の実体に置き換わっている」でスキップする |
| `compress-log.json` を `manifest.json` という名前にコピーして `purge` を実行する | 「隔離の記録ではない」で拒否する |
| 件数の入力で違う数を入れる | 何も変更せずに中止する |

## 7. 元に戻す（展開）

```bash
python -m compacter uncompress T:\ctest\.compacter_quarantine\compress\<日時>\compress-log.json
```

期待すること: `compact` で「圧縮されていない」に戻り、`Length`、`LastWriteTime`、ハッシュが圧縮の前と同じ。

```bash
python -m compacter compress-status T:\ctest\.compacter_quarantine\compress\<日時>\compress-log.json
```

## 8. GUI

```bash
python -m compacter review T:\plan.json --gui
```

- 圧縮の提案のカードに「見積もり段階」の印がある。
- 「承認した圧縮を実行する」→ バックアップ → 事前検証と一覧（チェックを外すと件数と削減の見込みが変わる）→ 件数 → 結果（完了・変更なし・要確認・未処理の実数と実測）。
- 「圧縮の記録」タブから展開できる。

## 9. 報告

結果を [Issues](https://github.com/shin2225/Compact_files/issues) に書いてください（Windows の版、Python の版、ボリュームのクラスタサイズ、期待と違った点）。個人のパスやファイル名は伏せて構いません。

## 未確認のこと（この手順で確かめたい点）

- `FSCTL_SET_COMPRESSION` の前に `SetFileTime(0xFFFFFFFF)` で更新日時の更新を止める方法が、実際に最終書き込み日時を保つか。
- 4 KB を超えるクラスタサイズのボリュームを保守的に対象外にしているが、最近の Windows での実際の制限。
- Python 3.12 以降の `os.fstat` の実体 ID（128 ビットのファイル ID）と、scan で記録した `os.stat` の値が一致するか（一致しなければ「別の実体」として安全側に拒否されます）。
