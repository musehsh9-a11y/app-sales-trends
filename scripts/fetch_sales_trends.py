#!/usr/bin/env python3
"""App Store Connect「販売およびトレンド」(Sales and Trends) 日次レポート自動取得。

- 既存の App Store Connect API キー（GitHub Secrets 登録済みの3点）で JWT を作り、
  GET /v1/salesReports (SALES / SUMMARY / DAILY) を取得する。
- 依存は Python 標準ライブラリ + openssl コマンドのみ。
- 生 TSV を reports/sales/sales-<date>.tsv に保存し、アプリ別の
  初回ダウンロード/再ダウンロード/アップデート集計を
  reports/sales/summary-<date>.md と reports/sales/downloads.csv に出す。
- 公開前の期間などレポートが無い日 (404) はエラーにせず「データなし」で正常終了する。

必要な環境変数:
  ASC_KEY_ID         App Store Connect API Key ID
  ASC_ISSUER_ID      同 Issuer ID
  ASC_KEY_CONTENT    .p8 ファイルの中身そのまま
  ASC_VENDOR_NUMBER  ベンダー番号（販売およびトレンド画面に表示される数字）
任意:
  REPORT_DATE        YYYY-MM-DD（省略時は昨日から最大3日前まで遡って最初に取れた日）
  OUT_DIR            出力先（デフォルト reports/sales）
"""

import base64
import csv
import gzip
import io
import json
import os
import subprocess
import sys
import tempfile
import urllib.error
import urllib.parse
import urllib.request
from datetime import date, timedelta

API_BASE = "https://api.appstoreconnect.apple.com"


def b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def der_to_raw(der: bytes) -> bytes:
    """ECDSA の DER 署名 (SEQUENCE of 2 INTEGERs) を raw R||S (各32バイト) に変換。"""
    assert der[0] == 0x30, "not a DER sequence"
    idx = 2
    if der[1] & 0x80:
        idx = 2 + (der[1] & 0x7F)
    parts = []
    for _ in range(2):
        assert der[idx] == 0x02, "not a DER integer"
        length = der[idx + 1]
        value = der[idx + 2 : idx + 2 + length]
        value = value.lstrip(b"\x00")
        parts.append(value.rjust(32, b"\x00"))
        idx += 2 + length
    return parts[0] + parts[1]


def make_jwt(key_id: str, issuer_id: str, key_content: str) -> str:
    import time

    now = int(time.time())
    header = {"alg": "ES256", "kid": key_id, "typ": "JWT"}
    payload = {
        "iss": issuer_id,
        "iat": now,
        "exp": now + 600,
        "aud": "appstoreconnect-v1",
    }
    signing_input = (
        b64url(json.dumps(header, separators=(",", ":")).encode())
        + "."
        + b64url(json.dumps(payload, separators=(",", ":")).encode())
    )
    with tempfile.NamedTemporaryFile("w", suffix=".p8", delete=False) as f:
        f.write(key_content)
        key_path = f.name
    try:
        proc = subprocess.run(
            ["openssl", "dgst", "-sha256", "-sign", key_path],
            input=signing_input.encode(),
            capture_output=True,
            check=True,
        )
    finally:
        os.unlink(key_path)
    signature = der_to_raw(proc.stdout)
    return signing_input + "." + b64url(signature)


def api_get(token: str, path: str, params: dict | None = None):
    url = API_BASE + path
    if params:
        url += "?" + urllib.parse.urlencode(params)
    # salesReports は gzip レポートを返すため Accept: application/a-gzip が必須
    # (application/json だと HTTP 406 NOT_ACCEPTABLE になる)
    accept = "application/a-gzip" if path == "/v1/salesReports" else "application/json"
    req = urllib.request.Request(
        url, headers={"Authorization": f"Bearer {token}", "Accept": accept}
    )
    try:
        with urllib.request.urlopen(req, timeout=60) as resp:
            return resp.status, resp.read()
    except urllib.error.HTTPError as e:
        return e.code, e.read()


def check_apps(token: str) -> bool:
    """認証確認: アプリ一覧が引ければ JWT とキーは有効。"""
    status, body = api_get(token, "/v1/apps", {"limit": "200"})
    if status != 200:
        print(f"[auth] /v1/apps -> HTTP {status}: {body[:300]!r}")
        return False
    data = json.loads(body)
    apps = data.get("data", [])
    print(f"[auth] OK: {len(apps)} apps visible to this API key")
    for app in apps:
        attr = app.get("attributes", {})
        print(f"  - {attr.get('name')} ({attr.get('bundleId')}) id={app.get('id')}")
    return True


def classify(product_type: str) -> str:
    """Product Type Identifier の大分類。"""
    if product_type.startswith("1"):
        return "first_download"
    if product_type.startswith("3"):
        return "redownload"
    if product_type.startswith("7"):
        return "update"
    return "other"


def summarise(tsv_text: str, report_date: str, out_dir: str) -> None:
    reader = csv.DictReader(io.StringIO(tsv_text), delimiter="\t")
    totals: dict[tuple[str, str, str], int] = {}
    for row in reader:
        title = (row.get("Title") or "").strip()
        sku = (row.get("SKU") or "").strip()
        ptype = (row.get("Product Type Identifier") or "").strip()
        try:
            units = int(row.get("Units") or 0)
        except ValueError:
            units = 0
        key = (title, sku, ptype)
        totals[key] = totals.get(key, 0) + units

    os.makedirs(out_dir, exist_ok=True)
    # downloads.csv: その日付の行を入れ替えてから追記（再実行で重複させない）
    csv_path = os.path.join(out_dir, "downloads.csv")
    existing = []
    if os.path.exists(csv_path):
        with open(csv_path, newline="", encoding="utf-8") as f:
            existing = [r for r in csv.DictReader(f) if r.get("date") != report_date]
    rows = [
        {
            "date": report_date,
            "title": title,
            "sku": sku,
            "product_type": ptype,
            "category": classify(ptype),
            "units": units,
        }
        for (title, sku, ptype), units in sorted(totals.items())
    ]
    with open(csv_path, "w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(
            f, fieldnames=["date", "title", "sku", "product_type", "category", "units"]
        )
        writer.writeheader()
        for r in existing + rows:
            writer.writerow(r)

    per_app: dict[str, dict[str, int]] = {}
    for r in rows:
        bucket = per_app.setdefault(r["title"] or r["sku"], {})
        bucket[r["category"]] = bucket.get(r["category"], 0) + r["units"]
    lines = [f"# Sales and Trends summary {report_date}", ""]
    if not per_app:
        lines.append("（この日のレコードなし）")
    for app, cats in sorted(per_app.items()):
        lines.append(
            f"- {app}: 初回DL {cats.get('first_download', 0)} / "
            f"再DL {cats.get('redownload', 0)} / "
            f"アップデート {cats.get('update', 0)} / "
            f"その他 {cats.get('other', 0)}"
        )
    with open(os.path.join(out_dir, f"summary-{report_date}.md"), "w", encoding="utf-8") as f:
        f.write("\n".join(lines) + "\n")
    print("\n".join(lines))


def fetch_sales(token: str, vendor: str, report_date: str, out_dir: str) -> str:
    """戻り値: 'ok' | 'nodata' | 'fatal'"""
    params = {
        "filter[reportType]": "SALES",
        "filter[reportSubType]": "SUMMARY",
        "filter[frequency]": "DAILY",
        "filter[reportDate]": report_date,
        "filter[vendorNumber]": vendor,
        "filter[version]": "1_0",
    }
    status, body = api_get(token, "/v1/salesReports", params)
    if status == 404:
        print(f"[sales] {report_date}: report not available yet (404)")
        return "nodata"
    if status in (401, 403):
        print(
            f"[sales] {report_date}: HTTP {status} — このAPIキーに Sales/Finance/Admin "
            f"権限がない可能性。Team Key で権限を確認のこと。 body={body[:300]!r}"
        )
        return "fatal"
    if status != 200:
        print(f"[sales] {report_date}: HTTP {status}: {body[:300]!r}")
        return "nodata"
    try:
        tsv_text = gzip.decompress(body).decode("utf-8")
    except OSError:
        tsv_text = body.decode("utf-8")
    os.makedirs(out_dir, exist_ok=True)
    path = os.path.join(out_dir, f"sales-{report_date}.tsv")
    with open(path, "w", encoding="utf-8") as f:
        f.write(tsv_text)
    print(f"[sales] {report_date}: saved {path} ({len(tsv_text)} bytes)")
    summarise(tsv_text, report_date, out_dir)
    return "ok"


def main() -> int:
    key_id = os.environ.get("ASC_KEY_ID", "")
    issuer_id = os.environ.get("ASC_ISSUER_ID", "")
    key_content = os.environ.get("ASC_KEY_CONTENT", "")
    vendor = os.environ.get("ASC_VENDOR_NUMBER", "").strip()
    out_dir = os.environ.get("OUT_DIR", "reports/sales")
    if not (key_id and issuer_id and key_content):
        print("ERROR: ASC_KEY_ID / ASC_ISSUER_ID / ASC_KEY_CONTENT が未設定")
        return 2

    token = make_jwt(key_id, issuer_id, key_content)
    if not check_apps(token):
        print("ERROR: APIキーの認証に失敗。Key ID / Issuer ID / .p8 の組み合わせを確認のこと")
        return 1

    if not vendor:
        print(
            "WARNING: ASC_VENDOR_NUMBER が未設定のため販売レポートは取得できない。\n"
            "ベンダー番号は App Store Connect の「販売およびトレンド」画面に表示される数字。\n"
            "このリポジトリの Settings → Secrets and variables → Actions → Variables に\n"
            "ASC_VENDOR_NUMBER として登録すれば、次回から自動取得される。"
        )
        return 0

    explicit = os.environ.get("REPORT_DATE", "").strip()
    if explicit:
        candidates = [explicit]
    else:
        today = date.today()
        candidates = [(today - timedelta(days=d)).isoformat() for d in (1, 2, 3)]
    for candidate in candidates:
        result = fetch_sales(token, vendor, candidate, out_dir)
        if result == "ok":
            return 0
        if result == "fatal":
            return 1
    print("[sales] 直近3日分のレポートはまだ無い（公開前 or 反映待ち）")
    return 0


if __name__ == "__main__":
    sys.exit(main())
