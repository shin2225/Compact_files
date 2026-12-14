# 作業指示書: 圧縮の実行（ファイルシステムの透過圧縮）

> 状態: **初回の範囲（NTFS・LZNT1・recommended）を実装済み（0.3.0a1）。Windows 実機での確認待ち。**
> Codex のレビューと再レビュー（[Issue #1](https://github.com/shin2225/Compact_files/issues/1)）を反映した指示書に沿って実装した。新しいレビューが届かなかったため、追加のレビューを待たずに実装した。
> 実装: `compacter/fscompress.py`（OS ごとの実装）、`compacter/compressor.py`（事前検証・実行・展開・記録）、`compacter/confirm.py`（確認）、`compacter/cli.py`（`compress` / `uncompress` / `compress-status`）、`compacter/review_gui.py`（画面）。テスト: `tests/test_compress.py`。実機での確認手順: [VERIFY-compress-windows.md](VERIFY-compress-windows.md)
> 初回の範囲: **ローカルの NTFS で、`recommended` を LZNT1 で圧縮する**ことだけ。LZX と btrfs は、方式ごとの受け入れ条件を満たした環境でだけ有効にする。

## 1. 目的

今の Compacter は、圧縮の**効果を見積もるだけ**です（`plan.json` の `info` に入る `kind: "compress"`）。
これを、**ファイルの中身を変えずに**ディスク上のサイズだけを減らす「透過圧縮」として実行できるようにします。

- 対象のモード: `recommended`（初回）と `archive`（LZX。受け入れ条件を満たしてから）。`active` では提案しない。
- 透過圧縮では、ユーザーから見たファイルの内容、パス、名前は変わらない。

## 2. 前提として、すでに塞いだこと（レビューの P0 のうち、今のコードに関するもの）

次の点は、今の隔離・purge の実装ですでに対応しました（`compacter/actions.py`、`confirm.py`、`review_gui.py`）。圧縮の実装でも、この仕組みを壊さず、同じ考え方で作ってください。

| レビューの指摘 | 対応 |
|---|---|
| 承認したものの扱いが暗黙で、圧縮を足すと隔離に流れ得る | `ALLOWED_ACTIONS` に (kind, action) の許可リストを置いた。未知・欠落・矛盾があれば `validate_plan()` が、何も変更する前に `PlanError` で拒否する |
| 確認のキーがパスだけ | 確認のキーを `item_key`（提案 ID・操作・パス）に変えた。plan のダイジェスト（`plan_digest`）で、確認を始めてから plan が変わっていないかを CLI と GUI の両方で確かめる |
| 同じファイルが複数の提案に入る、残すファイルが別の提案で消される | `validate_plan()` で拒否する |
| purge が隔離先の中か、隔離時と同じ実体かを確かめていない | manifest を version 2 にした。purge は、完了した quarantine / link の記録で、隔離フォルダの中にあり、パスの途中にリンクがなく、実体 ID（`to_dev` / `to_ino`）とハッシュが隔離時と同じものだけを受け付ける。削除の直前にも実体 ID を確かめる。旧形式の記録は自動では削除しない |
| 同じサイズ・mtime の別ファイルへの置き換え、親ディレクトリの差し替え | plan に走査時の実体 ID（`dev` / `ino`）を記録した（plan は version 3）。実行前に、実体 ID が同じこと、パスの途中にリンクがないこと、走査ルートの中にあることを確かめる。移動は同じドライブ内の `rename` だけで行い、移動の直後にも実体 ID を確かめる |
| 途中で失敗したときに、どこまで変わったか分からない | manifest を処理の前に作り、1件ごとに `pending → done / error / reverted / needs_check` を書き込む。書けなければ始めない。失敗したら以降を止める。undo は `done` 以外を自動では戻さない |
| バックアップの例に、システムの復元ポイントが入っている | 外した。個人のファイルを戻すものではないことを明記した |
| **（再レビュー P0-1）** 隔離したファイルを manifest の保存が上書きし得る | 隔離データは `<日時>/data/` に、manifest は `<日時>/manifest.json` に置き、階層を分けた。一時ファイルは `mkstemp` で排他的に作る。manifest は version 3 |
| **（再レビュー P0-2）** リンクの失敗時と undo で別のファイルを消したり上書きしたりし得る | 移動はすべて `move_no_overwrite`（Windows は `os.rename`、それ以外は `os.link` ＋ `unlink`。移動先があれば失敗する）。リンクの失敗時は、今回作ったと実体 ID で確かめられるリンクだけを外す。元に戻せなければ両方を残して `needs_check`。undo は戻し先が走査ルートの中でリンクを経由しないことを確かめ、衝突したら両方を残して `needs_check` |
| **（再レビュー P0-3）** 重複の purge で、本文以外の唯一のデータ（ADS / xattr）を失い得る | `extradata.py` で ADS（Windows）と xattr（Linux）を調べる。本文以外のデータがある、または列挙できないものは、ハードリンクの提案にせず、自動の purge もしない |
| purge の承認がパスだけで、途中で残すファイルが消えると唯一のコピーを消し得る | 承認のキーを `purge_key`（隔離先・実体 ID）にし、manifest のダイジェストで確認中の差し替えを拒否する。1件ごとに削除の直前に、隔離側と残すファイルの両方を検証し直す |
| 提案の操作と purge の受け付けが同じ集合 | 提案の検証は `ALLOWED_ACTIONS`、purge の受け付けは独立した `PURGEABLE_ACTIONS` と `record_type == "quarantine"` で判定する |

## 3. やること

### 3.1 提案と記録の型
- 圧縮は**独立した操作**にする: `kind: "compress"`、`action: "compress"`。`ALLOWED_ACTIONS`（提案の検証用）に加える。**`PURGEABLE_ACTIONS`（purge の受け付け）には加えない。**
- **`remove` を流用しない。** 対象は `files`（パス、サイズ、mtime、実体 ID）に入れる。`keep` も持たない。
- plan のバージョンを上げる（4）。古い plan は scan のやり直しを求める。
- `review --obvious`（明らかに不要なものの一括承認）の対象にしない。
- **記録は隔離の manifest と別の型・別の場所にする**（例: `record_type: "compress"` の `compress-log.json`）。管理用のファイルとして、隔離データ（`data/`）とは別の階層に置き、一時ファイルは排他的に作る。`purge_candidates()` が圧縮の記録を拾わないこと、purge の入口で圧縮の記録を拒否することをテストで保証する。
- 1提案 = 1フォルダ（一覧の単位）にするが、確定は**ファイル単位で除外**できるようにする。
- 同じ plan の中で、隔離・リンクの対象（`remove`）と**残すファイル（`keep`）**も、圧縮の対象から外す（今は `junk_paths` しか除いていない: `plan.py` の圧縮の見積もり部分）。

### 3.2 対象から外すもの（初回）
- `recommended` と `archive` のどちらでも、最近更新されたファイル
- リンク数 > 1、既に圧縮されている（NTFS 圧縮 / WOF）、スパース、暗号化（EFS）、特殊な reparse point、クラウドのプレースホルダー（OneDrive など）、使用中の DB や VM のイメージ、同期フォルダの中
- これらは「圧縮しない理由」を付けて情報として表示する。

### 3.3 方式（OS とファイルシステムごと）

| 環境 | 方式 | 元に戻す | 初回 |
|---|---|---|---|
| Windows・NTFS・recommended | **LZNT1**（`FSCTL_SET_COMPRESSION`。書き込んでも圧縮が続く）。対応するクラスタサイズを確かめる | `FSCTL_SET_COMPRESSION` で `COMPRESSION_FORMAT_NONE` | **有効** |
| Windows・NTFS・archive | **LZX（WOF）**。`WofSetFileDataLocation`、またはコマンドなら `compact /c /exe:lzx`。書き込みのために開くと展開される | **`compact /u /exe`**（`/u` だけでは WOF は解除されない） | 受け入れ条件を満たしてから |
| Linux・btrfs | 既存のデータを一度だけ圧縮するなら `btrfs filesystem defragment -czstd`（先に property を設定する必要はない。property は**今後の書き込み**に効く） | `defrag --nocomp`（btrfs-progs 6.16、カーネル 6.17 で導入）。`property set compression none` は既存のデータを展開しない | **情報表示だけ**（下の注意） |
| それ以外 | 対応しない。理由を付けて情報として表示する | ― | ― |

- **btrfs の注意**: defragment は reflink やスナップショットとのデータ共有を外すことがあり、そのファイルが縮んでもボリューム全体では容量が**増える**ことがある。共有が一度外れると、展開しても元の共有状態には戻らない。共有の有無、対応する機能、空き容量を安全に判定できるまでは、情報表示に留める。
- 適用の前後に、NTFS 圧縮と WOF の状態を方式ごとに読み取る。既に圧縮されているファイルは初回の対象から外す。

### 3.4 検証した実体にだけ適用する
- 走査ルートの中で開いた通常ファイルの**安定した ID**（Windows はボリューム ＋ File ID〔`FILE_ID_INFO`〕、Linux はファイルシステム／マウントと inode）、正確な mtime、サイズ、リンク数を確かめる。
- **初回の NTFS では必須**: `CreateFileW` で開いたハンドルで、ファイル ID・ボリューム・走査ルートの中であること・種別（通常ファイル）を確かめてから、**その同じハンドル**に `DeviceIoControl(FSCTL_SET_COMPRESSION)` だけを呼ぶ。更新や名前の変更との競合を防げない対象はスキップする。
- パスを引数に取るコマンド（`compact.exe`、`btrfs`）を使う場合は、検証した実体に適用されることを実証するまで有効にしない。`shell=False` とタイムアウトは維持する。
- 圧縮と undo では、元のパスに対する unlink・truncate・rename・置き換え、隔離へのフォールバックを**禁止する**。

### 3.5 途中で失敗したとき
- ファイルごとに、操作前の実体 ID、ハッシュ、圧縮状態、方式を記録してから実行し、終わったら「成功 / 未変更 / 要確認」を書き込む。記録が書けなければ始めない。
- タイムアウト、中断、ハッシュの不一致があれば、以降を止めて状態の再検証を求める。
- 圧縮状態を確かめられないものを成功と表示しない。状態を確かめないまま自動で undo しない。undo に必要な空き容量を確かめる。
- 結果の画面には、完了・失敗・未処理の実数を出す。

### 3.6 ハッシュ
- 実行の前後、undo の前後で BLAKE2b の全体ハッシュを取る（異常を見つけるため）。mtime・サイズ・部分ハッシュは候補を絞るためだけに使う。
- 走査のコストを下げるため、全体ハッシュは**ユーザーが選んだ対象の事前検証のときまで遅らせてよい**。その場合は、検証後の一覧をファイル ID とハッシュに結びつけて承認し、実行の直前にもう一度照合する。

### 3.7 見積もりと計測
- 先頭 1 MiB だけで判断すると、先頭がゼロや固定ヘッダーのファイルで過大に見積もる。**先頭・中間・末尾などの分散したサンプル**を使い、削減率と削減バイト数の両方に下限を設け、割り当て済みのサイズも併用する。
- 推定と実測を分けて表示する。測れないものは「不明」と表示する（測るために権限を昇格しない）。
- NTFS は `GetCompressedFileSizeW` をファイル単位の指標として使う。WOF は対象の環境で表示値を実測して確かめる。
- btrfs の `st_blocks × 512` と `compsize` の値は、「ボリューム全体で解放された容量」とは区別して表示する（`compsize` は指定した範囲の extent を数えるだけで、範囲外との共有は考慮しない）。

### 3.8 候補の境界を画面でも示す
- LZNT1 は、ファイルサイズなどの適用条件を**見積もりより先に**確かめ、対象外の理由を表示する。
- マウントをまたぐフォルダなどでは、方式とボリュームごとに候補を分けて表示する。
- ファイル単位で除外したら、対象の件数と推定の削減量を計算し直す。
- 「見積もり段階の提案」と「全体ハッシュで事前検証済みの対象」を、画面上で状態として区別する。

### 3.9 確認フロー
- CLI と GUI の両方で、「圧縮する」を隔離や完全削除とは**別の操作**にする。隔離・完全削除の確認手順は今のまま変えない。
- 圧縮だけで、対象がすべてリスク低のときに限り、「復元できるバックアップの確認 → 対象の一覧 → 件数」で十分とする。
- カードには、対象の件数、圧縮方式、おおよその削減量、候補になった理由、実行できない理由を表示する。
- ステップ1の注意: 圧縮したファイルは読み書きに CPU を使う。LZX は書き込みのために開くと展開される。古い OS や他の環境では開けないことがある。

## 4. 受け入れ条件

凡例: ✅ 実装しテストで確認 / 🟡 実装したが Windows 実機では未確認 / ⬜ 未対応

- ✅ 圧縮の提案が `recommended`（初回は NTFS の LZNT1）でだけ出る。`active` では出ない。archive と非対応の環境は情報表示だけ（`test_proposal_only_in_recommended`、`test_archive_is_info_only`、`test_no_proposal_when_backend_unsupported`）
- ✅ 混在した plan、旧版の plan、未知の操作、確認後に差し替わった plan・対象を拒否する。圧縮だけを承認したときに隔離・リンク・削除が呼ばれないことをモックで確認（`test_approving_only_compress_never_quarantines_links_or_purges`、`test_validate_rejects_bad_compress_proposals`、`test_old_plan_version_rejected`、`test_targets_changed_after_confirmation`、`test_cli_apply_ignores_compress`。GUI は Playwright で、事前検証していない対象の直接送信を拒否することを確認）
- ✅ 別の実体、親のシンボリックリンク、リンク数の変化を拒否する。purge の候補から圧縮の記録が常に除外される（`test_replaced_file_is_not_compressed`、`test_symlinked_parent_is_refused`、`test_link_count_change_is_refused`、`test_purge_refuses_compress_log`）。ジャンクションと、他のプロセスによる書き込み・名前の変更は、開いたハンドルの共有モードと最終パスの確認で防ぐ 🟡
- ✅ 失敗、状態が分からないまま終わった場合、中断（Ctrl+C）、記録の保存失敗を注入して試した。元のパスや別のファイルへの移動・削除・置き換えはなく、記録から状態を判別できる（`test_failure_stops_and_records`、`test_unknown_state_after_failure_is_needs_check`、`test_interrupt_is_recorded`、`test_log_write_failure_changes_nothing`）。展開時の容量不足も確認（`test_uncompress_refuses_other_file_and_low_space`）
- 🟡 圧縮の前後と undo の前後で、圧縮状態、実体 ID、全体ハッシュ、mtime、xattr を確かめる（モックでは確認済み。xattr は Linux で保持を確認）。ACL・属性・ADS の保持は Windows 実機で確かめる
- ⬜ 実機での確認（使い捨てのデータと隔離したテスト用ボリューム）。手順は [VERIFY-compress-windows.md](VERIFY-compress-windows.md)。Windows で `python -m unittest` を実行すると、本物の NTFS を使うテスト（`NtfsRealTest`）も動く
- ✅ OS API の呼び出しはモック（`FakeBackend`）で単体テストし、実機での確認手順を `docs/` に書いた
- ✅ 管理用ファイルとの名前の衝突、確認後の記録・対象の差し替え、元の場所に別のファイルがある場合をテストした（`test_management_file_name_collision` ほか）
- ✅ 既存のテストがすべて通る（`python -m unittest discover -s tests -t .`）
- ✅ 外部ライブラリを追加していない（標準ライブラリと ctypes のみ）

### 実装で決めたこと・残っていること

- **タイムアウト**: `FSCTL_SET_COMPRESSION` は同期的に完了する呼び出しで、途中で打ち切れない。外部コマンドを使わないため、タイムアウトは設けていない。中断（Ctrl+C）は次のファイルに進む前に効き、処理中だったファイルは `needs_check` として記録する。
- **更新日時**: 圧縮の前に `SetFileTime(0xFFFFFFFF)` で、そのハンドルによる更新日時の変更を止める。前後で mtime が変われば `needs_check` にする。実機での確認が必要。
- **クラスタサイズ**: 4 KB を超えるボリュームは保守的に対象外にしている。
- **見積もり**: LZNT1 の代わりに zlib（レベル1）で 64 KiB 単位・4 KiB クラスタの概算をしている。実際より良く見積もることがあるため、画面では「推定」と書き、実行後の実測（`GetCompressedFileSizeW`）と分けて表示する。
- **全体ハッシュ**: scan では取らず、ユーザーが選んだ対象の事前検証（`prepare`）で取る。承認はその結果（パス・実体 ID・ハッシュ）のダイジェストに結び付け、実行の直前に開いたハンドルでもう一度照合する（3.6）。
- **未対応のまま**: archive の LZX（WOF）、btrfs の実行。いずれも情報表示だけ。

## 5. やらないこと

- 圧縮のために元のファイルを消したり、アーカイブ（zip、7z、tar.zst）に置き換えたりしない（archive レベル3の範囲。別の作業）
- `active` モードでは圧縮を提案しない
- 確認フローを省く経路、隔離へのフォールバックを作らない

## 参考（レビューで示された資料を含む）

- compact: https://learn.microsoft.com/en-us/windows-server/administration/windows-commands/compact
- Compact OS とファイル圧縮の選択肢: https://learn.microsoft.com/en-us/windows/iot/iot-enterprise/optimize/compactos#more-file-compression-options
- FSCTL_SET_COMPRESSION: https://learn.microsoft.com/en-us/windows/win32/api/winioctl/ni-winioctl-fsctl_set_compression
- WofSetFileDataLocation: https://learn.microsoft.com/en-us/windows/win32/api/wofapi/nf-wofapi-wofsetfiledatalocation
- GetCompressedFileSizeW: https://learn.microsoft.com/en-us/windows/win32/api/fileapi/nf-fileapi-getcompressedfilesizew
- CreateFileW: https://learn.microsoft.com/en-us/windows/win32/api/fileapi/nf-fileapi-createfilew
- FILE_ID_INFO: https://learn.microsoft.com/en-us/windows/win32/api/winbase/ns-winbase-file_id_info
- Windows の回復オプション（復元ポイントは個人のファイルを戻さない）: https://support.microsoft.com/en-gb/windows/experience/backup-recovery/recovery-options-in-windows
- btrfs の圧縮: https://btrfs.readthedocs.io/en/latest/Compression.html
- btrfs の defragment: https://btrfs.readthedocs.io/en/latest/Defragmentation.html
- btrfs-progs 6.16 の変更履歴: https://btrfs.readthedocs.io/en/stable/CHANGES.html#btrfs-progs-6-16-2025-08-13
- compsize: https://github.com/kilobyte/compsize#readme
- PEP 784（`compression.zstd`）: https://peps.python.org/pep-0784/
