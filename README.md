# bskcrawl

Bluesky の指定アカウントを巡回し、**前回チェック以降に投稿された画像**をダウンロードするクローラーです。
取得済みポスト・画像の状態は SQLite に保存されるため、crontab から定期的に呼ぶだけで差分取得が自動で進みます。

- 実行環境: [uv](https://docs.astral.sh/uv/) + Python 3.11+
- 依存: httpx のみ(公開 AppView API を使うため **ログイン・APIキー不要**)
- 状態管理: SQLite (`accounts` / `posts` / `media` テーブル)
- ダウンロード先: `<download_root>/<アカウント名>/投稿日時_rkey_連番.jpg`

## セットアップ

```bash
cd /path/to/bskcrawl
uv sync                       # .venv を作成してインストール
cp config.example.toml config.toml   # 必要ならパスなどを編集
```

## 使い方

```bash
# 監視アカウントを登録 (複数可)
uv run bskcrawl add alice.bsky.social bob.bsky.social

# 登録一覧と取得状況を確認
uv run bskcrawl list

# 巡回して新しい画像をダウンロード (登録アカウント全部)
uv run bskcrawl run

# 特定アカウントだけ / オプション
uv run bskcrawl run alice.bsky.social --include-reposts --no-replies

# 監視解除 (ダウンロード済みファイルと履歴は残る)
uv run bskcrawl remove bob.bsky.social

# 進捗を忘れたれて全部取り直したい場合
uv run bskcrawl reset alice.bsky.social
```

終了コード: `0` 成功 / `1` 少なくとも1件のエラー / `2` 使い方の誤り。
ログは stderr に出るので、cron のメールやログにそのまま残せます。

## 設定 (`config.toml`)

`--config` > 環境変数 `BSKCRAWL_CONFIG` > `./config.toml` > `~/.config/bskcrawl/config.toml` の順で探します。
**相対パスは設定ファイルのあるディレクトリ基準**で解決されるので、cron からどの作業ディレクトリで呼んでも動きます。

主な設定は [config.example.toml](config.example.toml) を参照。CLI の `--db` / `--root` / `--host` は設定より優先されます。
設定ファイルが無い場合の既定値は `~/.local/share/bskcrawl/` 配下です。

## crontab での定期実行

```cron
# 30分ごとに巡回。ログは logs/ に蓄積 (crontab -e で追記)
*/30 * * * * cd /Users/you/develop/bskcrawl && /usr/local/bin/uv run bskcrawl run >> logs/cron.log 2>&1
```

- `uv run` は `.venv` が無ければ自動で用意します。絶対パスで `uv` を指定してください (`which uv` で確認)。
- 同じ DB に対する同時実行はロックファイルで弾かれるので、実行が重なっても安全です。
- 一時的なネットワーク障害はリトライで吸収し、取りこぼしは次の実行時に自動リカバリします
  (画像ダウンロード完了前に中断されたポストは、次回その画像だけ再開します)。

## 動作詳細

- 対象: アカウント自身のポスト(リプライ含む)に添付された画像。
  - リポストは他人の画像なので既定ではスキップ (`--include-reposts` で含める)。
  - リプライを除きたい場合は `--no-replies`。
  - URLプレビューのサムネイル(`app.bsky.embed.external`)は対象外。
- 巡回は新しい順に `getAuthorFeed?filter=posts_with_media` をめくり、**既読のポストだけで構成されたページに到達した時点で打ち切り**ます(1アカウントあたり最大 `max_pages` ページ)。
- ファイル名: `YYYYMMDD-HHMMSS_<rkey(投稿TID)>_<画像連番>.<ext>` (投稿時刻はUTC、拡張子は実レスポンスの content-type から判定)。
- 重複ダウンロードはしません(ポストURI・画像index単位で DB に記録)。

## 開発

```bash
uv run pytest        # ユニットテスト (网络不要、FakeClient使用)
uv run pytest -v
```
