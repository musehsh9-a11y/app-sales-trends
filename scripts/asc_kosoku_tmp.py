#!/usr/bin/env python3
"""Temporary ASC ops for 高速道路情報マップ (6853127611). Modes via argv[1]."""
import base64, json, os, subprocess, sys, tempfile, time
import urllib.error, urllib.parse, urllib.request

API = "https://api.appstoreconnect.apple.com"
APP_ID = "6853127611"

def b64url(d): return base64.urlsafe_b64encode(d).rstrip(b"=").decode()

def der_to_raw(der):
    idx = 2
    if der[1] & 0x80: idx = 2 + (der[1] & 0x7F)
    parts = []
    for _ in range(2):
        length = der[idx + 1]
        value = der[idx + 2: idx + 2 + length].lstrip(b"\x00")
        parts.append(value.rjust(32, b"\x00")); idx += 2 + length
    return parts[0] + parts[1]

def make_jwt():
    now = int(time.time())
    header = {"alg": "ES256", "kid": os.environ["ASC_KEY_ID"], "typ": "JWT"}
    payload = {"iss": os.environ["ASC_ISSUER_ID"], "iat": now, "exp": now + 1200,
               "aud": "appstoreconnect-v1"}
    si = b64url(json.dumps(header, separators=(",", ":")).encode()) + "." + \
         b64url(json.dumps(payload, separators=(",", ":")).encode())
    with tempfile.NamedTemporaryFile("w", suffix=".p8", delete=False) as f:
        f.write(os.environ["ASC_KEY_CONTENT"]); kp = f.name
    try:
        proc = subprocess.run(["openssl", "dgst", "-sha256", "-sign", kp],
                              input=si.encode(), capture_output=True, check=True)
    finally:
        os.unlink(kp)
    return si + "." + b64url(der_to_raw(proc.stdout))

TOKEN = make_jwt()

def call(method, path, body=None):
    req = urllib.request.Request(
        API + path, method=method,
        data=json.dumps(body).encode() if body is not None else None,
        headers={"Authorization": f"Bearer {TOKEN}",
                 "Content-Type": "application/json", "Accept": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=60) as r:
            raw = r.read()
            return r.status, json.loads(raw) if raw else {}
    except urllib.error.HTTPError as e:
        raw = e.read().decode(errors="replace")
        try: return e.code, json.loads(raw)
        except Exception: return e.code, {"raw": raw[:1500]}

def show(label, code, data):
    print(label, "->", code, json.dumps(data, ensure_ascii=False)[:1200], flush=True)

def get_version():
    code, data = call("GET", f"/v1/apps/{APP_ID}/appStoreVersions?limit=10")
    for v in data.get("data", []):
        a = v["attributes"]
        print("VERSION", v["id"], a.get("versionString"), a.get("appStoreState"),
              a.get("platform"))
    return data.get("data", [])

def get_builds():
    code, data = call("GET", f"/v1/builds?filter[app]={APP_ID}&sort=-uploadedDate&limit=10")
    for b in data.get("data", []):
        a = b["attributes"]
        print("BUILD", b["id"], a.get("version"), a.get("processingState"),
              a.get("uploadedDate"), "expired=", a.get("expired"))
    return data.get("data", [])

def get_submissions():
    code, data = call("GET", f"/v1/apps/{APP_ID}/reviewSubmissions?limit=10")
    for s in data.get("data", []):
        print("SUBMISSION", s["id"], s["attributes"].get("state"),
              s["attributes"].get("platform"))
    return data.get("data", [])

mode = sys.argv[1] if len(sys.argv) > 1 else "status"
arg = sys.argv[2] if len(sys.argv) > 2 else ""

if mode == "status":
    get_version(); get_builds(); get_submissions()
elif mode == "withdraw":
    # Cancel the active review submission (PATCH canceled=true)
    subs = get_submissions()
    active = [s for s in subs if s["attributes"].get("state") in
              ("WAITING_FOR_REVIEW", "IN_REVIEW", "READY_FOR_REVIEW", "UNRESOLVED_ISSUES")]
    if not active:
        print("no active submission"); sys.exit(0)
    sid = active[0]["id"]
    code, data = call("PATCH", f"/v1/reviewSubmissions/{sid}", {
        "data": {"type": "reviewSubmissions", "id": sid,
                 "attributes": {"canceled": True}}})
    show("PATCH cancel", code, data)
    time.sleep(5); get_submissions(); get_version()
elif mode == "attach":
    # arg = build number (e.g. 116); attach newest VALID build with that version
    versions = get_version()
    ver = [v for v in versions if v["attributes"].get("versionString") == "1.0"][0]
    builds = get_builds()
    cand = [b for b in builds if b["attributes"].get("version") == arg
            and b["attributes"].get("processingState") == "VALID"]
    if not cand:
        print("build not VALID yet:", arg); sys.exit(1)
    bid = cand[0]["id"]
    code, data = call("PATCH", f"/v1/appStoreVersions/{ver['id']}/relationships/build", {
        "data": {"type": "builds", "id": bid}})
    show("PATCH attach build", code, data)
elif mode == "age":
    versions = get_version()
    ver = [v for v in versions if v["attributes"].get("versionString") == "1.0"][0]
    code, data = call("GET", f"/v1/apps/{APP_ID}/ageRatingDeclaration")
    if code != 200:
        show("GET app ageRatingDeclaration", code, data)
        code, data = call("GET", f"/v1/appInfos?filter[app]={APP_ID}&limit=5")
        show("GET appInfos", code, data)
        for info in data.get("data", []):
            print("APPINFO", info["id"], info["attributes"].get("appStoreState"))
            c2, d2 = call("GET", f"/v1/appInfos/{info['id']}/ageRatingDeclaration")
            show("GET appInfo ageRatingDeclaration", c2, d2)
            if c2 == 200:
                code, data = c2, d2
                break
    show("GET ageRatingDeclaration", code, data)
    decl = data.get("data") or {}
    if decl.get("id"):
        attrs = dict(decl.get("attributes") or {})
        print("current attrs:", json.dumps(attrs, ensure_ascii=False))
        if "advertising" in attrs:
            code, data = call("PATCH", f"/v1/ageRatingDeclarations/{decl['id']}", {
                "data": {"type": "ageRatingDeclarations", "id": decl["id"],
                         "attributes": {"advertising": True}}})
            show("PATCH advertising=true", code, data)
        else:
            print("NO advertising attribute in API declaration (Web UI only)")
elif mode == "submit":
    versions = get_version()
    ver = [v for v in versions if v["attributes"].get("versionString") == "1.0"][0]
    subs = get_submissions()
    ready = [s for s in subs if s["attributes"].get("state") == "READY_FOR_REVIEW"]
    if ready:
        sid = ready[0]["id"]
        print("reuse READY submission", sid)
    else:
        code, data = call("POST", "/v1/reviewSubmissions", {
            "data": {"type": "reviewSubmissions",
                     "attributes": {"platform": "IOS"},
                     "relationships": {"app": {"data": {"type": "apps", "id": APP_ID}}}}})
        show("POST reviewSubmissions", code, data)
        sid = data["data"]["id"]
        code, data = call("POST", "/v1/reviewSubmissionItems", {
            "data": {"type": "reviewSubmissionItems",
                     "relationships": {
                         "reviewSubmission": {"data": {"type": "reviewSubmissions", "id": sid}},
                         "appStoreVersion": {"data": {"type": "appStoreVersions", "id": ver["id"]}}}}})
        show("POST reviewSubmissionItems", code, data)
    code, data = call("PATCH", f"/v1/reviewSubmissions/{sid}", {
        "data": {"type": "reviewSubmissions", "id": sid,
                 "attributes": {"submitted": True}}})
    show("PATCH submitted=true", code, data)
    time.sleep(5); get_submissions(); get_version()
else:
    print("unknown mode", mode); sys.exit(2)
