#!/usr/bin/env python3
"""App Store Connect App Analytics レポート自動取得。

Analytics Reports API を使い、各アプリの
  - App Store Discovery and Engagement（インプレッション / プロダクトページ表示）
  - App Store Downloads（ダウンロード、流入元別）
を取得して reports/analytics/ に保存・集計する。

流れ:
  1. GET /v1/apps でアプリ一覧
  2. 各アプリの analyticsReportRequests を確認し、ONGOING が無ければ作成
     （作成には Admin ロールの API キーが必要。初回は生成まで1〜2日かかる）
  3. reports 一覧から対象レポート（Standard 優先）を選び、
     DAILY instances → segments（gzip TSV）をダウンロード
  4. reports/analytics/raw/ に生データを保存し、summary.md / analytics.csv に集計

レポートがまだ生成されていない場合はエラーにせず正常終了する。
依存は Python 標準ライブラリ + openssl（JWT 生成は fetch_sales_trends.py を流用）。

必要な環境変数:
  ASC_KEY_ID / ASC_ISSUER_ID / ASC_KEY_CONTENT
任意:
  OUT_DIR  出力先（デフォルト reports/analytics）
"""

import csv
import gzip
import io
import json
import os
import re
import sys
import urllib.error
import urllib.parse
import urllib.request
from collections import defaultdict

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from fetch_sales_trends import API_BASE, make_jwt  # noqa: E402

# 取得対象レポート名の前方一致（実レスポンスの一覧と照合して選ぶ）
WANTED_REPORTS = {
    "discovery": "App Store Discovery and Engagement",
    "downloads": "App Store Downloads",
}
MAX_INSTANCES_PER_REPORT = 7  # 1回の実行で取りに行く直近インスタンス数


def api(token: str, method: str, path: str, params: dict | None = None,
        body: dict | None = None):
    url = path if path.startswith("http") else API_BASE + path
    if params:
        url += "?" + urllib.parse.urlencode(params)
    data = json.dumps(body).encode() if body is not None else None
    headers = {"Authorization": f"Bearer {token}", "Accept": "application/json"}
    if data is not None:
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=60) as resp:
            return resp.status, resp.read()
    except urllib.error.HTTPError as e:
        return e.code, e.read()


def api_json(token: str, method: str, path: str, params: dict | None = None,
             body: dict | None = None):
    status, raw = api(token, method, path, params, body)
    try:
        parsed = json.loads(raw) if raw else {}
    except json.JSONDecodeError:
        parsed = {}
    return status, parsed, raw


def api_list(token: str, path: str, params: dict | None = None):
    """links.next を辿って全件取得。(status, items, raw) を返す。"""
    items = []
    next_path = path
    next_params = dict(params or {})
    next_params.setdefault("limit", "200")
    while next_path:
        status, parsed, raw = api_json(token, "GET", next_path, next_params)
        if status != 200:
            return status, items, raw
        items.extend(parsed.get("data", []))
        next_url = (parsed.get("links") or {}).get("next")
        next_path = next_url  # 絶対URLのまま渡せる
        next_params = None
    return 200, items, b""


def slugify(text: str) -> str:
    slug = re.sub(r"[^A-Za-z0-9._-]+", "-", text or "").strip("-").lower()
    return slug or "unknown"


def ensure_ongoing_request(token: str, app: dict):
    """ONGOING リクエストIDを返す。(request_id or None, error or None)"""
    app_id = app["id"]
    status, items, raw = api_list(token, f"/v1/apps/{app_id}/analyticsReportRequests")
    if status != 200:
        return None, f"list requests HTTP {status}: {raw[:300]!r}"
    for item in items:
        attr = item.get("attributes", {})
        if attr.get("accessType") == "ONGOING" and not attr.get("stoppedDueToInactivity"):
            return item["id"], None
    body = {
        "data": {
            "type": "analyticsReportRequests",
            "attributes": {"accessType": "ONGOING"},
            "relationships": {
                "app": {"data": {"type": "apps", "id": app_id}}
            },
        }
    }
    status, parsed, raw = api_json(token, "POST", "/v1/analyticsReportRequests", body=body)
    if status not in (200, 201):
        return None, f"create request HTTP {status}: {raw[:500]!r}"
    req_id = (parsed.get("data") or {}).get("id")
    print(f"  created ONGOING analyticsReportRequest id={req_id}")
    return req_id, None


def pick_reports(reports: list) -> dict:
    """利用可能なレポート一覧から対象を選ぶ。Standard を優先。"""
    picked = {}
    for kind, prefix in WANTED_REPORTS.items():
        candidates = [
            r for r in reports
            if (r.get("attributes", {}).get("name") or "").startswith(prefix)
        ]
        if not candidates:
            continue
        candidates.sort(
            key=lambda r: (
                0 if (r["attributes"].get("name") or "").endswith("Standard") else 1,
                r["attributes"].get("name") or "",
            )
        )
        picked[kind] = candidates[0]
    return picked


def download_segments(token: str, instance_id: str):
    """セグメントをダウンロードしてテキスト一覧を返す。"""
    status, segments, raw = api_list(
        token, f"/v1/analyticsReportInstances/{instance_id}/segments"
    )
    if status != 200:
        print(f"    segments HTTP {status}: {raw[:300]!r}")
        return []
    texts = []
    for seg in segments:
        url = seg.get("attributes", {}).get("url")
        if not url:
            continue
        # 署名付きURLなので Authorization ヘッダは付けない
        req = urllib.request.Request(url)
        try:
            with urllib.request.urlopen(req, timeout=120) as resp:
                payload = resp.read()
        except urllib.error.HTTPError as e:
            print(f"    segment download HTTP {e.code}")
            continue
        try:
            texts.append(gzip.decompress(payload).decode("utf-8"))
        except OSError:
            texts.append(payload.decode("utf-8", errors="replace"))
    return texts


def fetch_app(token: str, app: dict, out_dir: str) -> dict:
    name = app.get("attributes", {}).get("name") or app["id"]
    bundle = app.get("attributes", {}).get("bundleId") or app["id"]
    print(f"[app] {name} ({bundle}) id={app['id']}")
    result = {"app": name, "fetched": 0, "error": None, "waiting": False}

    req_id, error = ensure_ongoing_request(token, app)
    if error:
        print(f"  ERROR: {error}")
        result["error"] = error
        return result

    status, reports, raw = api_list(
        token, f"/v1/analyticsReportRequests/{req_id}/reports"
    )
    if status != 200:
        result["error"] = f"list reports HTTP {status}: {raw[:300]!r}"
        print(f"  ERROR: {result['error']}")
        return result
    print(f"  available reports: {len(reports)}")
    for r in reports:
        attr = r.get("attributes", {})
        print(f"    - {attr.get('name')} [{attr.get('category')}]")
    if not reports:
        print("  レポート未生成（初回リクエスト後1〜2日かかる）。生成待ちとして終了")
        result["waiting"] = True
        return result

    picked = pick_reports(reports)
    if not picked:
        print("  対象レポート（Discovery/Downloads）が一覧に無い")
        result["waiting"] = True
        return result

    for kind, report in picked.items():
        report_name = report["attributes"].get("name")
        status, instances, raw = api_list(
            token,
            f"/v1/analyticsReports/{report['id']}/instances",
            {"filter[granularity]": "DAILY"},
        )
        if status != 200:
            print(f"  [{kind}] instances HTTP {status}: {raw[:300]!r}")
            continue
        instances.sort(
            key=lambda i: i.get("attributes", {}).get("processingDate") or "",
            reverse=True,
        )
        print(f"  [{kind}] {report_name}: {len(instances)} daily instances")
        if not instances:
            result["waiting"] = True
            continue
        raw_dir = os.path.join(out_dir, "raw", slugify(bundle), kind)
        os.makedirs(raw_dir, exist_ok=True)
        for inst in instances[:MAX_INSTANCES_PER_REPORT]:
            proc_date = inst.get("attributes", {}).get("processingDate") or inst["id"]
            marker = os.path.join(raw_dir, f"{proc_date}.done")
            if os.path.exists(marker):
                continue
            texts = download_segments(token, inst["id"])
            for idx, text in enumerate(texts):
                path = os.path.join(raw_dir, f"{proc_date}-{idx}.tsv")
                with open(path, "w", encoding="utf-8") as f:
                    f.write(text)
                print(f"    saved {path} ({len(text)} bytes)")
                result["fetched"] += 1
            if texts:
                with open(marker, "w", encoding="utf-8") as f:
                    f.write(inst["id"] + "\n")
    return result


def aggregate(out_dir: str) -> None:
    """raw/ 配下の全TSVから集計し、analytics.csv と summary.md を書く。

    同じ (アプリ, レポート種別, 日付) が複数 processingDate に含まれる場合は
    最新 processingDate の行だけを使う（後日の方がデータが揃っているため）。
    """
    raw_root = os.path.join(out_dir, "raw")
    # (bundle, kind, date) -> (processing_date, [rows])
    best: dict[tuple, tuple] = {}
    app_names: dict[str, str] = {}
    if os.path.isdir(raw_root):
        for bundle in sorted(os.listdir(raw_root)):
            for kind in sorted(os.listdir(os.path.join(raw_root, bundle))):
                kind_dir = os.path.join(raw_root, bundle, kind)
                if not os.path.isdir(kind_dir):
                    continue
                for fname in sorted(os.listdir(kind_dir)):
                    if not fname.endswith(".tsv"):
                        continue
                    proc_date = fname.rsplit("-", 1)[0]
                    with open(os.path.join(kind_dir, fname), encoding="utf-8") as f:
                        text = f.read()
                    reader = csv.DictReader(io.StringIO(text), delimiter="\t")
                    if not reader.fieldnames or len(reader.fieldnames) < 2:
                        reader = csv.DictReader(io.StringIO(text))
                    for row in reader:
                        date = (row.get("Date") or "").strip()
                        if not date:
                            continue
                        if row.get("App Name"):
                            app_names[bundle] = row["App Name"].strip()
                        key = (bundle, kind, date)
                        if key not in best or proc_date > best[key][0]:
                            best[key] = (proc_date, [])
                        if proc_date == best[key][0]:
                            best[key][1].append(row)

    # (date, app, kind, event, source) -> counts
    totals: dict[tuple, int] = defaultdict(int)
    for (bundle, kind, date), (_proc, rows) in best.items():
        app = app_names.get(bundle, bundle)
        for row in rows:
            event = (
                row.get("Event")
                or row.get("Download Type")
                or row.get("Engagement Type")
                or ""
            ).strip()
            source = (row.get("Source Type") or "").strip()
            try:
                counts = int(float(row.get("Counts") or 0))
            except ValueError:
                counts = 0
            totals[(date, app, kind, event, source)] += counts

    os.makedirs(out_dir, exist_ok=True)
    csv_path = os.path.join(out_dir, "analytics.csv")
    with open(csv_path, "w", newline="", encoding="utf-8") as f:
        writer = csv.writer(f)
        writer.writerow(["date", "app", "report", "event", "source_type", "counts"])
        for key in sorted(totals):
            writer.writerow([*key, totals[key]])

    lines = ["# App Analytics summary", ""]
    if not totals:
        lines.append("（まだデータなし。レポート生成待ち）")
    dates = sorted({k[0] for k in totals})
    for date in dates:
        lines.append(f"## {date}")
        apps = sorted({k[1] for k in totals if k[0] == date})
        for app in apps:
            lines.append(f"### {app}")
            for (d, a, kind, event, source), counts in sorted(totals.items()):
                if d == date and a == app and counts:
                    src = f" / {source}" if source else ""
                    lines.append(f"- [{kind}] {event}{src}: {counts}")
        lines.append("")
    summary = "\n".join(lines) + "\n"
    with open(os.path.join(out_dir, "summary.md"), "w", encoding="utf-8") as f:
        f.write(summary)
    print(summary)


def main() -> int:
    key_id = os.environ.get("ASC_KEY_ID", "")
    issuer_id = os.environ.get("ASC_ISSUER_ID", "")
    key_content = os.environ.get("ASC_KEY_CONTENT", "")
    out_dir = os.environ.get("OUT_DIR", "reports/analytics")
    if not (key_id and issuer_id and key_content):
        print("ERROR: ASC_KEY_ID / ASC_ISSUER_ID / ASC_KEY_CONTENT が未設定")
        return 2

    token = make_jwt(key_id, issuer_id, key_content)
    status, apps, raw = api_list(token, "/v1/apps")
    if status != 200:
        print(f"ERROR: /v1/apps HTTP {status}: {raw[:300]!r}")
        return 1
    print(f"[auth] OK: {len(apps)} apps visible to this API key")

    results = [fetch_app(token, app, out_dir) for app in apps]
    aggregate(out_dir)

    errors = [r for r in results if r["error"]]
    fetched = sum(r["fetched"] for r in results)
    waiting = [r["app"] for r in results if r["waiting"]]
    print(f"[done] fetched segments={fetched} waiting={waiting} errors={len(errors)}")
    if errors and fetched == 0 and not waiting:
        print("ERROR: 全アプリで取得に失敗（リクエスト作成には Admin ロールのキーが必要）")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
