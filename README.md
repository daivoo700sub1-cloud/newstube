# ニュースTube 本番自動同期＆R2画像ミラー構成ガイド

Googleスプレッドシート（AI常時更新）＋Google Driveの3コマ検証キャプチャ画像を **Cloudflare R2（無料枠10GB・転送量無料）** へ自動差分ミラーし、**Cloudflare Pages** で爆速配信するためのスターターキットです。

## この構成で解決すること
1. **H列の3コマ画像が100%確実に表示される**：Google Driveの `=IMAGE("https://lh3.googleusercontent.com/d/...")` を Sheets API (`FORMULA`モード) で正確に抽出し、未登録分だけ R2 へコピーして `https://<R2_PUBLIC_URL>/thumbs/<fileId>.jpg` で配信します。
2. **日産800件の増加に耐える**：毎回全件コピーせず **R2に存在しない画像だけ差分転送**。データも年代別JSON（`data/2000.json`〜`data/2009.json`）に自動分割されます（初回4,000枚も数回の実行で完了）。
3. **完全無料枠で運用可能**：Cloudflare R2（保存10GBまで無料・データ転送量＝エグレス完全無料）、Cloudflare Pages（無料）、GitHub Actions（公開リポジトリ無料 / 非公開でも月2,000分無料）。

---

## セットアップ手順（約15分）

### 1. Cloudflare R2 バケット作成
1. Cloudflare ダッシュボード → **R2 Object Storage** → バケットを作成（例：`newstube-assets`）。
2. バケット設定 → **Public Development URL (`r2.dev`)** または独自ドメインを有効化し、公開URLをメモ（例：`https://pub-xxxx.r2.dev`）。
3. **CORS ポリシー** をバケットに設定（フロントエンドから `data/*.json` を読むため）：
   ```json
   [
     {
       "AllowedOrigins": ["*"],
       "AllowedMethods": ["GET", "HEAD"],
       "AllowedHeaders": ["*"],
       "MaxAgeSeconds": 3600
     }
   ]
   ```
4. **R2 APIトークン**（オブジェクト読み書き権限）を発行し、`Endpoint URL` / `Access Key ID` / `Secret Access Key` をメモ。

### 2. Google サービスアカウント作成（読み取り専用）
1. Google Cloud Console でプロジェクトを作成し、**Google Sheets API** と **Google Drive API** を有効化。
2. サービスアカウントを作成し、JSONキーをダウンロード。
3. 発行されたサービスアカウントのメールアドレス（`xxx@xxx.iam.gserviceaccount.com`）に対し、Google Drive の `2000~2009 news project` フォルダを **「閲覧者」** として共有。

### 3. GitHub リポジトリへ配置 & Secrets 登録
このZIPの中身をGitHubリポジトリにpushし、**Settings → Secrets and variables → Actions** に以下6つを登録：
- `GOOGLE_SERVICE_ACCOUNT_JSON`（ダウンロードしたJSONの中身全文）
- `R2_ENDPOINT`
- `R2_ACCESS_KEY_ID`
- `R2_SECRET_ACCESS_KEY`
- `R2_BUCKET_NAME`
- `R2_PUBLIC_URL`

### 4. 初回同期 & Cloudflare Pages 公開
1. GitHub の **Actions → Sync NewsTube Sheet & Drive Images to Cloudflare R2 → Run workflow** を実行（初回は `MAX_UPLOADS_PER_RUN=1000` なので4〜5回実行すると既存4,068枚がすべてR2へミラーされます。以降は毎時15分の自動実行で新着分のみ数秒〜1分で完了）。
2. `public/index.html` の先頭付近にある `R2_DATA_BASE_URL` をご自身の `R2_PUBLIC_URL` に書き換えて、**Cloudflare Pages**（出力ディレクトリ：`public`）に接続すれば公開完了です。
