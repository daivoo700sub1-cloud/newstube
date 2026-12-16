#!/usr/bin/env python3
"""
ニュースTube 本番自動同期スクリプト（並列化・タイムガード対応版）
- Google Sheets API で FORMULA（A列 =HYPERLINK() / H列 =IMAGE() / 生シリアル値）と
  FORMATTED_VALUE（画面表示通りのテキスト・日時）の両方を取得
- G列の発掘日時を統一フォーマット（YYYY-MM-DD HH:MM:SS, JST）へ正規化し、
  スプレッドシートの行番号（rowOrder）も付与して「AI最新発掘順」を確実に反映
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
from datetime import datetime, timedelta, timezone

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

SCHEMA_VERSION = 2
JST = timezone(timedelta(hours=9))
SHEETS_EPOCH = datetime(1899, 12, 30)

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
SERIAL_NUM_RE = re.compile(r'^\d{5}(?:\.\d+)?$')
YMD_RE = re.compile(
    r'(\d{4})\s*[\/\-.年]\s*(\d{1,2})\s*[\/\-.月]\s*(\d{1,2})(?:\s*日)?'
    r'(?:[T\s]+(?:(午前|午後|AM|PM)\s*)?(\d{1,2})(?:[:時](\d{1,2}))?(?:[:分](\d{1,2}))?秒?(?:\.\d+)?(?:\s*(AM|PM))?(Z|[+-]\d{2}:?\d{2})?)?',
    re.I,
)
MDY_RE = re.compile(
    r'^(\d{1,2})[\/\-](\d{1,2})[\/\-](\d{4})'
    r'(?:\s+(\d{1,2})(?::(\d{1,2}))?(?::(\d{1,2}))?(?:\s*(AM|PM))?)?$',
    re.I,
)

_thread_local = threading.local()
_sa_info = json.loads(GOOGLE_SA_JSON)


def _apply_ampm(hour: int, ampm: str | None) -> int:
    if not ampm:
        return hour
    tag = ampm.upper()
    if tag in ("PM", "午後") and hour < 12:
        return hour + 12
    if tag in ("AM", "午前") and hour == 12:
        return 0
    return hour


def _parse_tz_offset(tz_str: str | None) -> timezone | None:
    if not tz_str:
        return None
    tz_str = tz_str.upper()
    if tz_str == "Z":
        return timezone.utc
    m = re.match(r'^([+-])(\d{2}):?(\d{2})$', tz_str)
    if not m:
        return None
    sign = 1 if m.group(1) == "+" else -1
    return timezone(timedelta(minutes=sign * (int(m.group(2)) * 60 + int(m.group(3)))))


def normalize_discovered(formula_val, formatted_val) -> str:
    """
    G列（発掘日時）を統一フォーマット 'YYYY-MM-DD HH:MM:SS' (JST) に正規化する。
    - FORMULA 側が Google Sheets シリアル数値ならミリ秒精度から厳密に変換
    - それ以外は FORMATTED_VALUE（数式結果・表示文字列）を優先して各種日時表記をパース
    - パース不能な場合は表示文字列をそのまま返す（先頭16文字切り捨てによる破損を防止）
    """
    # 1. FORMULA 側が数値シリアル値（Google Sheets の日時セル）の場合
    if isinstance(formula_val, (int, float)) and not isinstance(formula_val, bool):
        if 20000 <= float(formula_val) <= 100000:
            dt = SHEETS_EPOCH + timedelta(days=float(formula_val))
            return dt.strftime("%Y-%m-%d %H:%M:%S")

    f_str = str(formula_val).strip() if formula_val is not None else ""
    d_str = str(formatted_val).strip() if formatted_val is not None else ""

    if SERIAL_NUM_RE.match(f_str):
        num = float(f_str)
        if 20000 <= num <= 100000:
            dt = SHEETS_EPOCH + timedelta(days=num)
            return dt.strftime("%Y-%m-%d %H:%M:%S")

    # 2. FORMATTED_VALUE を優先してテキスト日時をパース（=NOW() 等の数式にも対応）
    candidates = [c for c in (d_str, f_str) if c and not c.startswith("=")]
    for raw in candidates:
        if SERIAL_NUM_RE.match(raw):
            num = float(raw)
            if 20000 <= num <= 100000:
                dt = SHEETS_EPOCH + timedelta(days=num)
                return dt.strftime("%Y-%m-%d %H:%M:%S")

        m = YMD_RE.search(raw)
        if m:
            try:
                year, month, day = int(m.group(1)), int(m.group(2)), int(m.group(3))
                ampm = m.group(4) or m.group(8)
                hour = _apply_ampm(int(m.group(5) or 0), ampm)
                minute = int(m.group(6) or 0)
                second = int(m.group(7) or 0)
                tz = _parse_tz_offset(m.group(9))
                dt = datetime(year, month, day, hour, minute, second, tzinfo=tz)
                if tz is not None:
                    dt = dt.astimezone(JST).replace(tzinfo=None)
                return dt.strftime("%Y-%m-%d %H:%M:%S")
            except ValueError:
                pass

        m2 = MDY_RE.match(raw)
        if m2:
            try:
                month, day, year = int(m2.group(1)), int(m2.group(2)), int(m2.group(3))
                hour = _apply_ampm(int(m2.group(4) or 0), m2.group(7))
                minute = int(m2.group(5) or 0)
                second = int(m2.group(6) or 0)
                dt = datetime(year, month, day, hour, minute, second)
                return dt.strftime("%Y-%m-%d %H:%M:%S")
            except ValueError:
                pass

    return d_str or ("" if f_str.startswith("=") else f_str)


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

    print(f"Fetching sheet {SPREADSHEET_ID} ({SHEET_RANGE}) with FORMULA & FORMATTED_VALUE modes...")
    resp_formula = sheets.spreadsheets().values().get(
        spreadsheetId=SPREADSHEET_ID,
        range=SHEET_RANGE,
        valueRenderOption="FORMULA",
    ).execute()
    rows_formula = resp_formula.get("values", [])

    resp_formatted = sheets.spreadsheets().values().get(
        spreadsheetId=SPREADSHEET_ID,
        range=SHEET_RANGE,
        valueRenderOption="FORMATTED_VALUE",
    ).execute()
    rows_formatted = resp_formatted.get("values", [])
    print(f"Fetched {len(rows_formula)} formula rows / {len(rows_formatted)} formatted rows.")

    existing_thumbs = list_existing_r2_thumbs(s3)
    print(f"Existing thumbnails in R2: {len(existing_thumbs)}")

    # 1. 全行を先にパース（元のシート行番号 row_order を保持）
    seen_urls = set()
    parsed = []
    max_rows = max(len(rows_formula), len(rows_formatted))
    for row_idx in range(max_rows):
        row_f = rows_formula[row_idx] if row_idx < len(rows_formula) else []
        row_d = rows_formatted[row_idx] if row_idx < len(rows_formatted) else []
        if not row_f and not row_d:
            continue

        padded_f = list(row_f) + [""] * max(0, 8 - len(row_f))
        padded_d = list(row_d) + [""] * max(0, 8 - len(row_d))

        u_raw = str(padded_f[0]).strip()
        hm = HYPERLINK_RE.search(u_raw)
        url = hm.group(1).strip() if hm else u_raw
        if not url.startswith("http"):
            u_disp = str(padded_d[0]).strip()
            if u_disp.startswith("http"):
                url = u_disp
        if not url.startswith("http") or url in seen_urls:
            continue
        seen_urls.add(url)

        reason = str(padded_d[1] if padded_d[1] != "" else padded_f[1]).strip()
        content = str(padded_d[2] if padded_d[2] != "" else padded_f[2]).strip()
        program = str(padded_d[3] if padded_d[3] != "" else padded_f[3]).strip()
        bdate = str(padded_d[4] if padded_d[4] != "" else padded_f[4]).strip()
        site = str(padded_d[5] if padded_d[5] != "" else padded_f[5]).strip()
        discovered = normalize_discovered(padded_f[6], padded_d[6])
        h_raw = str(padded_f[7]).strip()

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
            "row_order": row_idx + 1,  # 1始まり: スプレッドシートの下の行ほど大きい（最新発掘）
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
            item["row_order"],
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
        "schemaVersion": SCHEMA_VERSION,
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
