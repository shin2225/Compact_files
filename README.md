# Compacter

> [!WARNING]
> **alpha 版（0.2.0a1）です。** 日常の大切なデータに使う前に、次の点を確認してください。
> - 仕様、コマンド、`plan.json` や隔離の記録（manifest）の形式は、予告なく変わることがあります。古い形式の記録は、新しい版で自動の完全削除の対象にならないことがあります。
> - 動作確認は主に Linux で行っています。**Windows と macOS の実機では、まだ十分に確認していません。**
> - 圧縮の実行は未実装です（見積もりのみ）。
> - まずは**使い捨てのデータ**で試し、整理を実行する前に**必ずバックアップ**を取ってください。
> - 不具合や気づいた点は [Issues](https://github.com/shin2225/Compact_files/issues) へお願いします。

重複ファイルや不要なファイル（一時ファイルやキャッシュなど）を検出し、整理を**提案**するツールです。
ファイルを変更するのは、内容を確認して承認したものだけです。完全に削除するには、さらに何段階もの確認が必要です。

- 対応: Windows / Linux（macOS はできる範囲で）
- 必要なもの: Python 3.11 以上（標準ライブラリだけで動きます）
- モード: active（よく使う） / recommended（おすすめ・中間） / archive（長期保存）をフォルダごとに設定します
- 設計: [DESIGN.md](DESIGN.md)

## 使い方

0. （任意）フォルダごとのモードを画面で設定する（`compacter.toml` が作られます）

```bash
python -m compacter gui
```

1. 走査して提案を作る（読み取りだけで、ファイルは変更しません）

```bash
python -m compacter scan <フォルダ> -o plan.json
```

2. 提案を一覧で見る

```bash
python -m compacter show plan.json
```

大きいファイルの一覧だけを見るには `--large` を付けます。

3. 1件ずつ「何が・なぜ消えるか / 何が残るか」を確認して承認する

```bash
python -m compacter review plan.json --obvious
```

`--gui` を付けると、ブラウザの画面で確認できます。承認、隔離、元に戻す、完全削除まで画面で行えます。隔離と完全削除は、ポップアップで CLI と同じ多段の確認を通ります。

`--obvious` を付けると、明らかに不要なもの（一時ファイル、OS のメタデータ、キャッシュなど）を先にまとめて承認できます。

4. 何が起きるかだけを確認する（何も変更しません）

```bash
python -m compacter apply plan.json --dry-run
```

5. 承認したものを隔離フォルダへ移動する（バックアップの確認、一覧、件数の入力があります）

```bash
python -m compacter apply plan.json
```

6. 元に戻す

```bash
python -m compacter undo <フォルダ>/.compacter_quarantine/<日時>/manifest.json
```

7. 隔離したファイルを完全に削除する（元に戻せません。最後に `delete <フォルダ名>/<件数>` を正確に入力する必要があります）

```bash
python -m compacter purge <フォルダ>/.compacter_quarantine/<日時>/manifest.json
```

> 整理を実行する前に、対象フォルダのバックアップを取っておくことを強くおすすめします。

## テスト

```bash
python -m unittest discover -s tests -t .
```

## インストール（任意）

```bash
pip install .
```

インストールすると、`python -m compacter` の代わりに `compacter` コマンドで実行できます。外部のライブラリには依存していません（標準ライブラリのみ）。

## 免責

このツールはファイルを移動・削除する機能を含みます。整理を実行する前に、必ずバックアップを取ってください。ライセンスのとおり、本ソフトウェアは無保証で提供されます。

## ライセンス

[MIT License](LICENSE) © 2026 shin2225
