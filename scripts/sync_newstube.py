#!/usr/bin/env python3
"""
ニュースTube 本番自動同期スクリプト（並列化・タイムガード対応版）
- Google Sheets API (valueRenderOption="FORMULA") で A列 =HYPERLINK() と H列 =IMAGE() を取得
- Google Drive 内のH列キャプチャ画像を「未アップロード分のみ」最新行優先・並列で Cloudflare R2 へ転送
- 時間制限に達したら画像ミラーを安全に打ち切り、必ず年代別JSONと manifest.json を R2 へ更新
"""

import io
import json
import os
import re
import socket
import threading
import time
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone

import boto3
from google.oauth2 import service_account
from googleapiclient.discovery import build
from googleapiclient.http import MediaIoBaseDownload

# 通信ハング防止（30秒でタイムアウト）
socket.setdefaulttimeout(30)

# 環境変数
SPREADSHEET_ID = os.environ.get("SPREADSHEET_ID", "1TkaaXbRnPwcL0O0QPI0jjC1k5EhCfdZ8EJB2SPZgOyg")
SHEET_RANGE = os.environ.get("SHEET_RANGE", "発掘リスト!A2:H")
GOOGLE_SA_JSON = os.environ["GOOGLE_SERVICE_ACCOUNT_JSON"]

R2_ENDPOINT = os.environ["R2_ENDPOINT"]
R2_ACCESS_KEY = os.environ["R2_ACCESS_KEY_ID"]
R2_SECRET_KEY = os.environ["R2_SECRET_ACCESS_KEY"]
R2_BUCKET = os.environ["R2_BUCKET_NAME"]
R2_PUBLIC_URL = os.environ["R2_PUBLIC_URL"].rstrip("/")

MAX_UPLOADS_PER_RUN = int(os.environ.get("MAX_UPLOADS_PER_RUN", "1000"))
MAX_RUN_SECONDS = int(os.environ.get("MAX_RUN_SECONDS", "900"))  # 15分で画像ミラーを打ち切ってJSON保存へ
MAX_WORKERS = int(os.environ.get("MAX_WORKERS", "8"))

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

_thread_local = threading.local()
_sa_info = json.loads(GOOGLE_SA_JSON)


def get_google_sheets():
    creds = service_account.Credentials.from_service_account_info(_sa_info, scopes=SCOPES)
    return build("sheets", "v4", credentials=creds, cache_discovery=False)


def get_thread_clients():
    """スレッドごとに独立した Drive / R2 クライアントを生成（スレッドセーフ）"""
    if not hasattr(_thread_local, "drive"):
        creds = service_account.Credentials.from_service_account_info(_sa_info, scopes=SCOPES)
        _thread_local.drive = build("drive", "v3", credentials=creds, cache_discovery=False)
    if not hasattr(_thread_local, "s3"):
        _thread_local.s3 = get_r2_client()
    return _thread_local.drive, _thread_local.s3


def get_r2_client():
    return boto3.client(
        "s3",
        endpoint_url=R2_ENDPOINT,
        aws_access_key_id=R2_ACCESS_KEY,
        aws_secret_access_key=R2_SECRET_KEY,
        region_name="auto",
    )


def list_existing_r2_thumbs(s3) -> set:
    """R2の thumbs/ 以下に既にアップロード済みの fileId 一覧を取得"""
    existing = set()
    paginator = s3.get_paginator("list_objects_v2")
    for page in paginator.paginate(Bucket=R2_BUCKET, Prefix="thumbs/"):
        for obj in page.get("Contents", []):
            key = obj["Key"]
            fid = key.removeprefix("thumbs/").removesuffix(".jpg")
            existing.add(fid)
    return existing


def mirror_drive_image_to_r2(file_id: str, stop_event: threading.Event) -> tuple[str, bool]:
    """Google Driveから画像をダウンロードし、R2へアップロード"""
    if stop_event.is_set():
        return file_id, False
    try:
        drive, s3 = get_thread_clients()
        req = drive.files().get_media(fileId=file_id)
        buf = io.BytesIO()
        downloader = MediaIoBaseDownload(buf, req)
        done = False
        while not done:
            if stop_event.is_set():
                return file_id, False
            _, done = downloader.next_chunk()
        data = buf.getvalue()
        if not data:
            return file_id, False
        s3.put_object(
            Bucket=R2_BUCKET,
            Key=f"thumbs/{file_id}.jpg",
            Body=data,
            ContentType="image/jpeg",
            CacheControl="public, max-age=31536000, immutable",
        )
        return file_id, True
    except Exception as e:
        print(f"[WARN] Failed to mirror Drive image {file_id}: {e}")
        return file_id, False


def main():
    t0 = time.time()
    sheets = get_google_sheets()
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

    # 1. 全行を先にパース
    seen_urls = set()
    parsed = []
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
        gm = GDRIVE_ID_RE.search(img_url)
        fid = gm.group(1) if gm else None

        parsed.append({
            "url": url,
            "program": program,
            "bdate": bdate,
            "site": site,
            "discovered": discovered,
            "content": content,
            "reason": reason,
            "img_url": img_url,
            "fid": fid,
        })

    # 2. 未アップロードの Drive 画像を「最新行（末尾）優先」で抽出
    missing_fids = []
    seen_fids = set()
    for item in reversed(parsed):
        fid = item["fid"]
        if fid and fid not in existing_thumbs and fid not in seen_fids:
            seen_fids.add(fid)
            missing_fids.append(fid)
            if len(missing_fids) >= MAX_UPLOADS_PER_RUN:
                break

    print(f"Target new Drive images to mirror this run: {len(missing_fids)}")

    # 3. 並列ミラー実行（MAX_RUN_SECONDS を超えたら安全に打ち切る）
    uploaded_now = 0
    failed_now = 0
    stop_event = threading.Event()

    if missing_fids:
        with ThreadPoolExecutor(max_workers=MAX_WORKERS) as executor:
            futures = [executor.submit(mirror_drive_image_to_r2, fid, stop_event) for fid in missing_fids]
            for future in as_completed(futures):
                fid, ok = future.result()
                if ok:
                    existing_thumbs.add(fid)
                    uploaded_now += 1
                    if uploaded_now % 50 == 0:
                        print(f"  Mirrored {uploaded_now}/{len(missing_fids)} images ({time.time() - t0:.1f}s)...")
                else:
                    if not stop_event.is_set():
                        failed_now += 1

                if not stop_event.is_set() and (time.time() - t0) >= MAX_RUN_SECONDS:
                    print(f"[INFO] Time limit ({MAX_RUN_SECONDS}s) reached. Stopping image mirroring to save JSONs.")
                    stop_event.set()

    # 4. 年代別JSONを組み立てて確実にR2へアップロード
    by_year = defaultdict(list)
    for item in parsed:
        fid = item["fid"]
        final_thumb = f"{R2_PUBLIC_URL}/thumbs/{fid}.jpg" if (fid and fid in existing_thumbs) else item["img_url"]
        ym = YEAR_RE.search(item["bdate"])
        year = ym.group(1) if ym else "other"

        by_year[year].append([
            item["url"],
            item["program"],
            item["bdate"],
            item["site"],
            item["discovered"],
            item["content"],
            item["reason"],
            final_thumb,
        ])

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
