#!/usr/bin/env python3
"""Stride: Google Health API puller (Fitbit Air data).

One-time:  python google_health.py auth
Per day:   python google_health.py pull --date 2026-12-09
           (that day's runs + routes + HR/cadence during runs, the night's sleep,
            and 28 days of daily HRV / resting HR / respiratory rate / exercise for baselines)

Needs: pip install requests
Files: client_secret.json (downloaded from Google Cloud, next to this script)
       google_token.json  (created by `auth`, keep private, don't commit)
Output: data/google/<date>/*.json and *.tcx
"""
import argparse, datetime as dt, json, pathlib, sys, time, urllib.parse
import requests

BASE = "https://health.googleapis.com"
REDIRECT = "https://www.google.com"
SCOPES = [
    "https://www.googleapis.com/auth/googlehealth.activity_and_fitness.readonly",
    "https://www.googleapis.com/auth/googlehealth.location.readonly",
    "https://www.googleapis.com/auth/googlehealth.health_metrics_and_measurements.readonly",
    "https://www.googleapis.com/auth/googlehealth.sleep.readonly",
]
HERE = pathlib.Path(__file__).resolve().parent
CLIENT_FILE = HERE / "client_secret.json"
TOKEN_FILE = HERE / "google_token.json"
OUT_ROOT = HERE / "data" / "google"


# ---------- auth ----------
def load_client():
    """Read the OAuth client ID and secret from client_secret.json (downloaded from Google Cloud)."""
    if not CLIENT_FILE.exists():
        sys.exit(f"Missing {CLIENT_FILE.name}: download the OAuth client JSON from Google Cloud > Credentials.")
    j = json.loads(CLIENT_FILE.read_text())
    c = j.get("web") or j.get("installed") or j
    return c["client_id"], c["client_secret"]


def save_token(tok):
    """Store the OAuth token response, stamped with the time it was obtained."""
    tok["obtained_at"] = time.time()
    TOKEN_FILE.write_text(json.dumps(tok, indent=2))


def auth():
    """One-time OAuth authorization-code flow: print the consent URL, read back the code and save the
    refresh token. `access_type=offline` and `prompt=consent` make Google return a refresh token.
    """
    cid, secret = load_client()
    url = "https://accounts.google.com/o/oauth2/v2/auth?" + urllib.parse.urlencode({
        "client_id": cid, "redirect_uri": REDIRECT, "response_type": "code",
        "access_type": "offline", "prompt": "consent", "scope": " ".join(SCOPES)})
    print("\n1) Open this URL, sign in with the Google account your Fitbit Air uses, allow all scopes:\n")
    print(url)
    print("\n2) You'll land on google.com. Copy the FULL address bar URL and paste it here.")
    pasted = input("\nRedirect URL (or just the code): ").strip()
    code = urllib.parse.parse_qs(urllib.parse.urlparse(pasted).query).get("code", [pasted])[0]
    r = requests.post("https://oauth2.googleapis.com/token", data={
        "code": code, "client_id": cid, "client_secret": secret,
        "redirect_uri": REDIRECT, "grant_type": "authorization_code"}, timeout=30)
    if r.status_code != 200:
        sys.exit(f"Token exchange failed {r.status_code}: {r.text}")
    tok = r.json()
    if "refresh_token" not in tok:
        print("Warning: no refresh token returned; you may need to re-run auth when the access token expires.")
    save_token(tok)
    print(f"\nSaved {TOKEN_FILE.name}. Granted scopes:\n  " + tok.get("scope", "").replace(" ", "\n  "))


def access_token():
    """Return a valid access token, refreshing it with the stored refresh token when it is within
    2 minutes of expiry.
    """
    if not TOKEN_FILE.exists():
        sys.exit("No token yet: run `python google_health.py auth` first.")
    tok = json.loads(TOKEN_FILE.read_text())
    if time.time() < tok["obtained_at"] + tok.get("expires_in", 3600) - 120:
        return tok["access_token"]
    if "refresh_token" not in tok:
        sys.exit("Access token expired and no refresh token: run auth again.")
    cid, secret = load_client()
    r = requests.post("https://oauth2.googleapis.com/token", data={
        "client_id": cid, "client_secret": secret,
        "refresh_token": tok["refresh_token"], "grant_type": "refresh_token"}, timeout=30)
    if r.status_code != 200:
        sys.exit(f"Refresh failed {r.status_code}: {r.text}\n(Testing-mode refresh tokens expire: run auth again.)")
    new = r.json()
    new.setdefault("refresh_token", tok["refresh_token"])
    save_token(new)
    return new["access_token"]


# ---------- HTTP ----------
def get(path, params=None, raw=False):
    """GET a Google Health API path with retries and exponential back-off on 429/5xx responses."""
    for attempt in range(5):
        r = requests.get(BASE + path, params=params, timeout=60,
                         headers={"Authorization": "Bearer " + access_token(), "Accept": "*/*" if raw else "application/json"})
        if r.status_code in (429, 500, 502, 503, 504):
            time.sleep(2 ** attempt); continue
        if r.status_code != 200:
            raise RuntimeError(f"{r.status_code} {path}\n{r.text[:800]}")
        return r.content if raw else r.json()
    raise RuntimeError(f"Gave up after retries: {path}")


def points(data_type, flt, method="", version="v4", page_size=None):
    """All data points for a type and AIP-160 filter, following nextPageToken."""
    path = f"/{version}/users/me/dataTypes/{data_type}/dataPoints{method}"
    params, out = {"filter": flt}, []
    if page_size: params["pageSize"] = page_size
    while True:
        j = get(path, params)
        out += j.get("dataPoints", [])
        if not j.get("nextPageToken"): return out
        params["pageToken"] = j["nextPageToken"]


def find_key(obj, key):
    """First value of `key` anywhere in a nested dict/list (field paths vary by type)."""
    if isinstance(obj, dict):
        if key in obj: return obj[key]
        for v in obj.values():
            f = find_key(v, key)
            if f is not None: return f
    elif isinstance(obj, list):
        for v in obj:
            f = find_key(v, key)
            if f is not None: return f
    return None


def save(folder, name, obj):
    """Save a JSON object or raw bytes into the output folder and return the path."""
    p = folder / name
    p.write_bytes(obj) if isinstance(obj, bytes) else p.write_text(json.dumps(obj, indent=2))
    return p


def try_pull(label, fn):
    """Run one pull step and print, rather than raise, a failure, so one missing data type does not
    stop the others.
    """
    try:
        return fn()
    except RuntimeError as e:
        print(f"  ! {label}: {str(e).splitlines()[0]}")
        return None


# ---------- pull ----------
def pull(day: dt.date):
    """Pull one day of data: that day's exercise sessions with routes (TCX) and heart rate, the night's
    sleep, and 28 days of daily HRV, resting heart rate and respiratory rate for baselines.
    """
    out = OUT_ROOT / day.isoformat()
    out.mkdir(parents=True, exist_ok=True)
    d0, d1, base0 = day.isoformat(), (day + dt.timedelta(days=1)).isoformat(), (day - dt.timedelta(days=27)).isoformat()
    print(f"Pulling Google Health data for {d0} -> {out}")

    # Night's sleep: sessions ending on this calendar day (reconcile avoids double counting)
    sleep = try_pull("sleep", lambda: points("sleep", f'sleep.interval.civil_end_time >= "{d0}" AND sleep.interval.civil_end_time < "{d1}"', ":reconcile"))
    if sleep is not None:
        save(out, "sleep.json", sleep)
        for s in sleep:
            sm = find_key(s, "summary") or {}
            print(f"  sleep: {sm.get('minutesAsleep')} min asleep, {sm.get('minutesAwake')} min awake, main={find_key(s, 'mainSleep')}")

    # 28-day daily baselines
    for t in ["daily-heart-rate-variability", "daily-resting-heart-rate", "daily-respiratory-rate"]:
        f = t.replace("-", "_")
        pts = try_pull(t, lambda: points(t, f'{f}.date >= "{base0}" AND {f}.date < "{d1}"'))
        if pts is not None:
            save(out, f"{t}_28d.json", pts)
            print(f"  {t}: {len(pts)} days")

    # 28 days of exercise (load history); runs on `day` get route + in-run telemetry
    ex = try_pull("exercise", lambda: points("exercise", f'exercise.interval.civil_start_time >= "{base0}" AND exercise.interval.civil_start_time < "{d1}"'))
    if ex is None: return
    save(out, "exercise_28d.json", ex)
    today = [e for e in ex if str((find_key(e, "interval") or {}).get("startTime", ""))[:10] == d0]  # UTC date; UK winter = local
    print(f"  exercise: {len(ex)} sessions in 28 days, {len(today)} on {d0}")
    for i, e in enumerate(today):
        name = e.get("name") or e.get("dataPointName")
        iv = find_key(e, "interval") or {}
        t0, t1 = iv.get("startTime"), iv.get("endTime")
        print(f"   [{i}] {find_key(e, 'exerciseType') or find_key(e, 'type')}  {t0} -> {t1}  hasGps={find_key(e, 'hasGps')}")
        save(out, f"run{i}_session.json", e)
        if find_key(e, "hasGps") and name:
            tcx = try_pull("TCX", lambda: get(f"/v4/{name}:exportExerciseTcx", {"alt": "media"}, raw=True))
            if tcx: print(f"       route -> {save(out, f'run{i}.tcx', tcx).name}")
        if t0 and t1:
            for t, ver in [("heart-rate", "v4"), ("step-cadence", "v4beta"), ("speed", "v4beta"), ("stride-length", "v4beta")]:
                f = t.replace("-", "_")
                pts = try_pull(t, lambda: points(t, f'{f}.sample_time.physical_time >= "{t0}" AND {f}.sample_time.physical_time < "{t1}"', version=ver, page_size=1000))
                if pts is not None:
                    save(out, f"run{i}_{t}.json", pts)
                    print(f"       {t}: {len(pts)} samples")
    print("Done.")


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("auth")
    p = sub.add_parser("pull")
    p.add_argument("--date", default=dt.date.today().isoformat())
    a = ap.parse_args()
    auth() if a.cmd == "auth" else pull(dt.date.fromisoformat(a.date))
