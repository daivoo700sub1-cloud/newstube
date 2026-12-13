#!/usr/bin/env python3
"""
ニュースTube 本番自動同期スクリプト
- Google Sheets API (valueRenderOption="FORMULA") で A列 =HYPERLINK() と H列 =IMAGE() を欠損なく取得
- Google Drive 内のH列キャプチャ画像を「未アップロード分のみ」差分取得して Cloudflare R2 へ転送
- 年代別JSON (data/2000.json ~ 2009.json) と data/manifest.json を生成して Cloudflare R2 へ配置
"""

import io
import json
import os
import re
import time
from collections import defaultdict
from datetime import datetime, timezone

import boto3
from botocore.exceptions import ClientError
from google.oauth2 import service_account
from googleapiclient.discovery import build
from googleapiclient.http import MediaIoBaseDownload

# 環境変数
SPREADSHEET_ID = os.environ.get("SPREADSHEET_ID", "1TkaaXbRnPwcL0O0QPI0jjC1k5EhCfdZ8EJB2SPZgOyg")
SHEET_RANGE = os.environ.get("SHEET_RANGE", "発掘リスト!A2:H")
GOOGLE_SA_JSON = os.environ["GOOGLE_SERVICE_ACCOUNT_JSON"]

R2_ENDPOINT = os.environ["R2_ENDPOINT"]          # 例: https://<account_id>.r2.cloudflarestorage.com
R2_ACCESS_KEY = os.environ["R2_ACCESS_KEY_ID"]
R2_SECRET_KEY = os.environ["R2_SECRET_ACCESS_KEY"]
R2_BUCKET = os.environ["R2_BUCKET_NAME"]         # 例: newstube-assets
R2_PUBLIC_URL = os.environ["R2_PUBLIC_URL"].rstrip("/")  # 例: https://pub-xxxx.r2.dev

SCOPES = [
    "https://www.googleapis.com/auth/spreadsheets.readonly",
    "https://www.googleapis.com/auth/drive.readonly",
]

HYPERLINK_RE = re.compile(r'HYPERLINK\s*\(\s*"([^"]+)"', re.I)
IMAGE_RE = re.compile(r'IMAGE\s*\(\s*"([^"]+)"', re.I)
GDRIVE_ID_RE = re.compile(
    r'(?:lh3\.googleusercontent\.com/d/|drive\.google\.com/(?:file/d/|thumbnail\?id=|uc\?[^#]*id=))([a-zA-Z0-9_-]{15,})'
)
YEAR_RE = re.compile(r'(19\d\d|20\d\d)')


def get_google_services():
    info = json.loads(GOOGLE_SA_JSON)
    creds = service_account.Credentials.from_service_account_info(info, scopes=SCOPES)
    sheets = build("sheets", "v4", credentials=creds, cache_discovery=False)
    drive = build("drive", "v3", credentials=creds, cache_discovery=False)
    return sheets, drive


def get_r2_client():
    return boto3.client(
        "s3",
        endpoint_url=R2_ENDPOINT,
        aws_access_key_id=R2_ACCESS_KEY,
        aws_secret_access_key=R2_SECRET_KEY,
        region_name="auto",
    )


def list_existing_r2_thumbs(s3) -> set:
    """R2の thumbs/ 以下に既にアップロード済みの fileId 一覧を取得（差分同期用）"""
    existing = set()
    paginator = s3.get_paginator("list_objects_v2")
    for page in paginator.paginate(Bucket=R2_BUCKET, Prefix="thumbs/"):
        for obj in page.get("Contents", []):
            key = obj["Key"]  # thumbs/<fileId>.jpg
            fid = key.removeprefix("thumbs/").removesuffix(".jpg")
            existing.add(fid)
    return existing


def mirror_drive_image_to_r2(drive, s3, file_id: str) -> bool:
    """Google Driveから画像をメモリ上にダウンロードし、そのままR2へアップロード"""
    try:
        req = drive.files().get_media(fileId=file_id)
        buf = io.BytesIO()
        downloader = MediaIoBaseDownload(buf, req)
        done = False
        while not done:
            _, done = downloader.next_chunk()
        data = buf.getvalue()
        if not data:
            return False
        s3.put_object(
            Bucket=R2_BUCKET,
            Key=f"thumbs/{file_id}.jpg",
            Body=data,
            ContentType="image/jpeg",
            CacheControl="public, max-age=31536000, immutable",
        )
        return True
    except Exception as e:
        print(f"[WARN] Failed to mirror Drive image {file_id}: {e}")
        return False


def main():
    t0 = time.time()
    sheets, drive = get_google_services()
    s3 = get_r2_client()

    print(f"Fetching sheet {SPREADSHEET_ID} ({SHEET_RANGE}) with FORMULA mode...")
    resp = sheets.spreadsheets().values().get(
        spreadsheetId=SPREADSHEET_ID,
        range=SHEET_RANGE,
        valueRenderOption="FORMULA",
    ).execute()
    rows = resp.get("values", [])
    print(f"Fetched {len(rows)} raw rows.")

    existing_thumbs = list_existing_r2_thumbs(s3)
    print(f"Existing thumbnails in R2: {len(existing_thumbs)}")

    seen_urls = set()
    by_year = defaultdict(list)
    uploaded_now = 0
    failed_now = 0
    max_uploads_per_run = int(os.environ.get("MAX_UPLOADS_PER_RUN", "1000"))

    for row in rows:
        if not row:
            continue
        padded = row + [""] * (8 - len(row))
        u_raw = str(padded[0]).strip()
        hm = HYPERLINK_RE.search(u_raw)
        url = hm.group(1).strip() if hm else u_raw
        if not url.startswith("http") or url in seen_urls:
            continue
        seen_urls.add(url)

        reason = str(padded[1]).strip()
        content = str(padded[2]).strip()
        program = str(padded[3]).strip()
        bdate = str(padded[4]).strip()
        site = str(padded[5]).strip()
        discovered = str(padded[6]).strip()[:16]
        h_raw = str(padded[7]).strip()

        im = IMAGE_RE.search(h_raw)
        img_url = im.group(1).strip() if im else (h_raw if h_raw.startswith("http") else "")

        # Google Drive画像ならR2へ差分ミラーし、R2公開URLへ差し替え
        final_thumb = img_url
        gm = GDRIVE_ID_RE.search(img_url)
        if gm:
            fid = gm.group(1)
            if fid not in existing_thumbs and uploaded_now < max_uploads_per_run:
                if mirror_drive_image_to_r2(drive, s3, fid):
                    existing_thumbs.add(fid)
                    uploaded_now += 1
                    if uploaded_now % 50 == 0:
                        print(f"  Mirrored {uploaded_now} new Drive images to R2...")
                else:
                    failed_now += 1
            if fid in existing_thumbs:
                final_thumb = f"{R2_PUBLIC_URL}/thumbs/{fid}.jpg"

        ym = YEAR_RE.search(bdate)
        year = ym.group(1) if ym else "other"

        by_year[year].append([
            url,
            program,
            bdate,
            site,
            discovered,
            content,
            reason,
            final_thumb,
        ])

    # 年代別JSONをR2へアップロード
    year_counts = {}
    for year, items in sorted(by_year.items()):
        year_counts[year] = len(items)
        payload = json.dumps(items, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        s3.put_object(
            Bucket=R2_BUCKET,
            Key=f"data/{year}.json",
            Body=payload,
            ContentType="application/json; charset=utf-8",
            CacheControl="public, max-age=300",
        )

    manifest = {
        "updatedAt": datetime.now(timezone.utc).isoformat(),
        "totalCount": sum(year_counts.values()),
        "years": year_counts,
        "r2PublicUrl": R2_PUBLIC_URL,
    }
    s3.put_object(
        Bucket=R2_BUCKET,
        Key="data/manifest.json",
        Body=json.dumps(manifest, ensure_ascii=False).encode("utf-8"),
        ContentType="application/json; charset=utf-8",
        CacheControl="public, max-age=60",
    )

    print(
        f"Done in {time.time() - t0:.1f}s! Total={manifest['totalCount']} rows, "
        f"new R2 uploads={uploaded_now}, failed={failed_now}"
    )


if __name__ == "__main__":
    main()
