"""Runs on GitHub Actions. Posts the next due clip to YouTube and Instagram through their official APIs.

The clipper on the Mac uploads each approved clip as an asset of the "clips" release and writes
queue/<id>.json on the poster branch. This script posts one due clip per run and writes results/<id>.json.
"""
import datetime as dt
import glob
import json
import os
import sys
import time

import requests

REPO = os.environ["GITHUB_REPOSITORY"]
GH = {"Authorization": f"Bearer {os.environ['GITHUB_TOKEN']}", "Accept": "application/vnd.github+json"}


def now():
    return dt.datetime.now(dt.timezone.utc)


def post_youtube(item, path):
    from google.auth.transport.requests import Request
    from google.oauth2.credentials import Credentials
    from googleapiclient.discovery import build
    from googleapiclient.http import MediaFileUpload
    info = json.loads(os.environ["YT_TOKEN_JSON"])
    creds = Credentials.from_authorized_user_info(info, ["https://www.googleapis.com/auth/youtube.upload"])
    creds.refresh(Request())
    yt = build("youtube", "v3", credentials=creds, cache_discovery=False)
    body = {"snippet": {"title": item["youtube_title"], "description": item["youtube_description"], "categoryId": "24"},
            "status": {"privacyStatus": "public", "selfDeclaredMadeForKids": False}}
    req = yt.videos().insert(part="snippet,status", body=body,
                             media_body=MediaFileUpload(path, chunksize=-1, resumable=True))
    resp = None
    while resp is None:
        _, resp = req.next_chunk()
    url = f"https://youtube.com/shorts/{resp['id']}"
    # the upload-only login can't call videos.list, so read the privacy YouTube set from the upload response
    st = resp.get("status", {})
    if st.get("privacyStatus", "public") != "public":
        return f"{url} LOCKED-PRIVATE (Google is holding it until the app review is done)"
    return url


def post_instagram(item, path):
    tok, ig = os.environ["IG_TOKEN"], os.environ["IG_USER_ID"]
    ver, host = os.environ.get("IG_VER") or "v25.0", os.environ.get("IG_HOST") or "graph.facebook.com"
    base = f"https://{host}/{ver}"
    r = requests.post(f"{base}/{ig}/media", data={"media_type": "REELS", "upload_type": "resumable",
                                                  "caption": item["instagram_caption"], "access_token": tok}, timeout=60)
    if r.status_code >= 400:
        raise RuntimeError(f"Instagram: {r.text[:300]}")
    j = r.json()
    cid, uri = j["id"], j.get("uri") or f"https://rupload.facebook.com/ig-api-upload/{ver}/{j['id']}"
    with open(path, "rb") as f:
        up = requests.post(uri, data=f, timeout=600, headers={
            "Authorization": f"OAuth {tok}", "offset": "0", "file_size": str(os.path.getsize(path))})
    if up.status_code >= 400:
        raise RuntimeError(f"Instagram upload: {up.text[:300]}")
    for _ in range(60):
        st = requests.get(f"{base}/{cid}", params={"fields": "status_code", "access_token": tok}, timeout=30).json()
        if st.get("status_code") == "FINISHED":
            break
        if st.get("status_code") == "ERROR":
            raise RuntimeError(f"Instagram processing error: {st}")
        time.sleep(10)
    pub = requests.post(f"{base}/{ig}/media_publish", data={"creation_id": cid, "access_token": tok}, timeout=60)
    if pub.status_code >= 400:
        raise RuntimeError(f"Instagram publish: {pub.text[:300]}")
    mid = pub.json()["id"]
    link = requests.get(f"{base}/{mid}", params={"fields": "permalink", "access_token": tok}, timeout=30).json()
    return link.get("permalink") or f"instagram media {mid}"


POSTERS = {"youtube": post_youtube, "instagram": post_instagram}


def main():
    os.makedirs("results", exist_ok=True)
    due, soon = [], []
    for q in sorted(glob.glob("queue/*.json")):
        item = json.load(open(q))
        if os.path.exists(f"results/{item['id']}.json"):
            continue
        when = dt.datetime.fromisoformat(item["when_utc"])
        if when <= now():
            due.append(item)
        elif when <= now() + dt.timedelta(minutes=50):
            soon.append((when, item))
    if not due and soon:
        # GitHub only runs scheduled jobs every 30 to 40 minutes, so wait here for a post due before the next run
        when, item = min(soon, key=lambda x: x[0])
        wait = (when - now()).total_seconds()
        print(f"Waiting {wait / 60:.0f} min for clip {item['id']}")
        time.sleep(max(0, wait))
        due = [item]
    if not due:
        print("Nothing due.")
        return
    item = sorted(due, key=lambda i: i["when_utc"])[0]  # one clip per run, so missed posts don't bunch up
    print(f"Posting clip {item['id']}: {item['youtube_title']}")
    path = f"/tmp/clip-{item['id']}.mp4"
    with requests.get(item["video_url"], stream=True, timeout=300) as r:
        r.raise_for_status()
        with open(path, "wb") as f:
            for chunk in r.iter_content(1 << 20):
                f.write(chunk)
    results = {}
    for i, plat in enumerate(item.get("platforms", ["youtube", "instagram"])):
        if i:
            time.sleep(60 * item.get("minutes_between_platforms", 4))
        try:
            results[plat] = POSTERS[plat](item, path)
        except Exception as e:  # keep going with the other platform
            results[plat] = f"ERROR: {e}"
        print(f"  {plat}: {results[plat]}")
    json.dump({"id": item["id"], "posted_at": now().isoformat(timespec="seconds"), "results": results},
              open(f"results/{item['id']}.json", "w"), indent=1)
    if all(not str(v).startswith("ERROR") for v in results.values()) and item.get("asset_id"):
        requests.delete(f"https://api.github.com/repos/{REPO}/releases/assets/{item['asset_id']}", headers=GH, timeout=30)


if __name__ == "__main__":
    sys.exit(main())
