#!/usr/bin/env python3
"""Temporary read-only ASC check for app 6853127611 (rejection status)."""
import json
import os
import sys
import urllib.error
import urllib.request

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from fetch_sales_trends import make_jwt, API_BASE

APP_ID = "6853127611"

token = make_jwt(os.environ["ASC_KEY_ID"], os.environ["ASC_ISSUER_ID"], os.environ["ASC_KEY_CONTENT"])


def get(path):
    req = urllib.request.Request(
        API_BASE + path,
        headers={"Authorization": f"Bearer {token}"},
    )
    try:
        with urllib.request.urlopen(req) as resp:
            return resp.status, json.loads(resp.read().decode())
    except urllib.error.HTTPError as e:
        body = e.read().decode(errors="replace")
        try:
            return e.code, json.loads(body)
        except Exception:
            return e.code, {"raw": body[:500]}


def show(label, path, keep_attrs=None):
    status, data = get(path)
    print(f"=== {label} [{status}] {path}")
    if status != 200:
        print(json.dumps(data, ensure_ascii=False)[:1000])
        return data
    items = data.get("data")
    if isinstance(items, dict):
        items = [items]
    for it in items or []:
        attrs = it.get("attributes", {})
        if keep_attrs:
            attrs = {k: attrs.get(k) for k in keep_attrs}
        rels = {}
        for name, rel in (it.get("relationships") or {}).items():
            d = rel.get("data")
            if isinstance(d, dict):
                rels[name] = d.get("id")
            elif isinstance(d, list):
                rels[name] = [x.get("id") for x in d]
        print(json.dumps({"type": it.get("type"), "id": it.get("id"),
                          "attributes": attrs, "relationships": rels},
                         ensure_ascii=False))
    for inc in data.get("included", []) or []:
        attrs = inc.get("attributes", {})
        if keep_attrs:
            attrs = {k: attrs.get(k) for k in keep_attrs if k in attrs}
        print("INCLUDED " + json.dumps({"type": inc.get("type"), "id": inc.get("id"),
                                         "attributes": attrs}, ensure_ascii=False))
    return data


show("app", f"/v1/apps/{APP_ID}",
     ["name", "bundleId", "sku", "primaryLocale"])
versions = show(
    "appStoreVersions",
    f"/v1/apps/{APP_ID}/appStoreVersions?include=build&limit=10",
    ["versionString", "appStoreState", "appVersionState", "platform",
     "createdDate", "releaseType", "earliestReleaseDate", "version"],
)
show(
    "reviewSubmissions",
    f"/v1/apps/{APP_ID}/reviewSubmissions?include=items&limit=10",
    ["platform", "submittedDate", "state", "canceled"],
)

# Per-version submission record, if any
data = versions.get("data") if isinstance(versions, dict) else None
if isinstance(data, dict):
    data = [data]
for v in data or []:
    vid = v.get("id")
    show("appStoreVersionSubmission",
         f"/v1/appStoreVersions/{vid}/appStoreVersionSubmission")
