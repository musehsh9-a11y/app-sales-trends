import os, time, json, urllib.request, urllib.error
import jwt

KEY_ID = os.environ["APP_STORE_CONNECT_API_KEY_ID"]
ISSUER = os.environ["APP_STORE_CONNECT_API_ISSUER_ID"]
KEY = os.environ["APP_STORE_CONNECT_API_KEY_CONTENT"]
APP_ID = "6758535233"
VERSION = "1.03"

def token():
    now = int(time.time())
    return jwt.encode(
        {"iss": ISSUER, "iat": now, "exp": now + 1200, "aud": "appstoreconnect-v1"},
        KEY, algorithm="ES256", headers={"kid": KEY_ID, "typ": "JWT"})

def req(method, path, body=None):
    r = urllib.request.Request(
        "https://api.appstoreconnect.apple.com" + path,
        method=method,
        data=json.dumps(body).encode() if body else None,
        headers={"Authorization": "Bearer " + token(),
                 "Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(r) as resp:
            data = resp.read()
            return resp.status, json.loads(data) if data else {}
    except urllib.error.HTTPError as e:
        data = e.read()
        print(method, path, e.code, data.decode()[:2000])
        raise

# find version
_, vs = req("GET", f"/v1/apps/{APP_ID}/appStoreVersions?filter[platform]=IOS&limit=20")
ver = None
for v in vs["data"]:
    a = v["attributes"]
    print("version", a["versionString"], a["appStoreState"], v["id"])
    if a["versionString"] == VERSION:
        ver = v
assert ver, "version not found"
ver_id = ver["id"]

# wait for build VALID
build = None
for i in range(60):
    _, bs = req("GET", f"/v1/builds?filter[app]={APP_ID}&sort=-uploadedDate&limit=5&include=preReleaseVersion")
    for b in bs["data"]:
        a = b["attributes"]
        print("build", a["version"], a["processingState"], a.get("uploadedDate"))
        if a["version"] == "7" and a["processingState"] == "VALID":
            build = b
            break
    if build:
        break
    time.sleep(30)
assert build, "no VALID build"
build_id = build["id"]
print("BUILD_NUMBER", build["attributes"]["version"])

# export compliance
try:
    req("PATCH", f"/v1/builds/{build_id}", {"data": {"type": "builds", "id": build_id,
        "attributes": {"usesNonExemptEncryption": False}}})
    print("encryption set false")
except Exception as e:
    print("encryption patch failed (may already be set):", e)

# attach build to version
req("PATCH", f"/v1/appStoreVersions/{ver_id}/relationships/build",
    {"data": {"type": "builds", "id": build_id}})
print("build attached")

# create review submission
_, sub = req("POST", "/v1/reviewSubmissions", {"data": {"type": "reviewSubmissions",
    "attributes": {"platform": "IOS"},
    "relationships": {"app": {"data": {"type": "apps", "id": APP_ID}}}}})
sub_id = sub["data"]["id"]
print("submission", sub_id, sub["data"]["attributes"]["state"])

req("POST", "/v1/reviewSubmissionItems", {"data": {"type": "reviewSubmissionItems",
    "relationships": {
        "reviewSubmission": {"data": {"type": "reviewSubmissions", "id": sub_id}},
        "appStoreVersion": {"data": {"type": "appStoreVersions", "id": ver_id}}}}})
print("item added")

_, sub2 = req("PATCH", f"/v1/reviewSubmissions/{sub_id}", {"data": {
    "type": "reviewSubmissions", "id": sub_id, "attributes": {"submitted": True}}})
print("SUBMISSION_STATE", sub2["data"]["attributes"]["state"])

_, vs2 = req("GET", f"/v1/appStoreVersions/{ver_id}")
print("VERSION_STATE", vs2["data"]["attributes"]["appStoreState"])
