"""Stride Cloud Functions (Python, 2nd gen, europe-west1).

- google_auth_start / google_auth_callback: connect the owner's Google Health account (OAuth, refresh token kept server-side).
- on_upload_written: when every node that joined a session has uploaded, create sessions/{sid} and pull context.
- retry_context (every 30 min): re-pull sessions whose Google Health run wasn't available yet.
- daily_context (07:45 London): last night's sleep + daily HRV / resting HR / respiratory rate -> daily/{date}.
- request_context: callable from the web app to re-pull one session.
- analysis (inside on_upload_written, and request_analysis): download every node's raw log (CRC-checked), decode,
  calibrate, gait analysis, figures, and publish the run report to /runs/{sid}. Same code as tools/ (copied into
  stride_tools/ by tools/sync_functions.py), run with STRIDE_HOME=/tmp/stride. No laptop needed.

Context = Google Health (run route TCX, HR / cadence / speed during the run, sleep, daily HRV / RHR / respiratory rate,
28-day exercise history) + Open-Meteo weather at the run's start point. Raw API responses go to Storage context/{sid}/,
a summary goes to Firestore.
"""
from __future__ import annotations

import datetime as dt
import json
import math
import os
import pathlib
import re
import secrets
import sys
import time
import urllib.parse

import requests
from firebase_admin import auth, db, firestore, initialize_app, storage
from firebase_functions import db_fn, https_fn, options, params, scheduler_fn

initialize_app()

REGION = "europe-west1"
OWNER_UID = params.StringParam("OWNER_UID", description="Your Firebase Auth UID (shown in the web app Settings tab)")
GOOGLE_CLIENT_ID = params.StringParam("GOOGLE_CLIENT_ID", description="OAuth client ID (Web application)")
GOOGLE_CLIENT_SECRET = params.SecretParam("GOOGLE_CLIENT_SECRET")
APP_URL = params.StringParam("APP_URL", description="e.g. https://your-project.web.app")
HOME_LAT = params.StringParam("HOME_LAT", default="51.4988", description="Fallback latitude for weather if a run has no GPS")
HOME_LON = params.StringParam("HOME_LON", default="-0.1749", description="Fallback longitude")

GH = "https://health.googleapis.com"
SCOPES = [
    "https://www.googleapis.com/auth/googlehealth.activity_and_fitness.readonly",
    "https://www.googleapis.com/auth/googlehealth.location.readonly",
    "https://www.googleapis.com/auth/googlehealth.health_metrics_and_measurements.readonly",
    "https://www.googleapis.com/auth/googlehealth.sleep.readonly",
]
ROLES = ["hub", "shinL", "shinR"]


# ----------------------------------------------------------------- helpers
def fs():
    """Firestore client (created lazily by the Admin SDK)."""
    return firestore.client()


def bucket():
    """Default Cloud Storage bucket of the project."""
    return storage.bucket()


def redirect_uri() -> str:
    """OAuth redirect URI; Hosting rewrites /api/google/callback to google_auth_callback."""
    return APP_URL.value.rstrip("/") + "/api/google/callback"


def save_blob(path: str, data, content_type="application/json"):
    """Upload a dict/list (as JSON) or bytes to Cloud Storage at path."""
    b = bucket().blob(path)
    if isinstance(data, (dict, list)):
        data = json.dumps(data, indent=1)
    b.upload_from_string(data, content_type=content_type)


def find_key(obj, key):
    """First value for `key` anywhere in nested JSON (Google Health field paths vary by data type)."""
    if isinstance(obj, dict):
        if key in obj:
            return obj[key]
        for v in obj.values():
            f = find_key(v, key)
            if f is not None:
                return f
    elif isinstance(obj, list):
        for v in obj:
            f = find_key(v, key)
            if f is not None:
                return f
    return None


def parse_rfc3339(s: str | None) -> dt.datetime | None:
    """Parse an RFC 3339 timestamp (Google APIs return nanoseconds; Python keeps microseconds)."""
    if not s:
        return None
    s = s.replace("Z", "+00:00")
    s = re.sub(r"\.(\d{6})\d+", r".\1", s)
    try:
        return dt.datetime.fromisoformat(s)
    except ValueError:
        return None


# ----------------------------------------------------------------- Google OAuth
def set_google_status(**kw):
    """Record the Google Health connection state in settings/google for the app to show."""
    fs().document("settings/google").set({**kw, "updatedAt": firestore.SERVER_TIMESTAMP}, merge=True)


@https_fn.on_request(region=REGION)
def google_auth_start(req: https_fn.Request) -> https_fn.Response:
    """Web app opens /api/google/start?idToken=... ; only the owner may connect an account."""
    try:
        decoded = auth.verify_id_token(req.args.get("idToken", ""))
    except Exception:
        return https_fn.Response("Sign in to the web app first.", status=401)
    if decoded["uid"] != OWNER_UID.value:
        return https_fn.Response("Not the owner account.", status=403)
    state = secrets.token_urlsafe(24)
    fs().document("private/oauth_state").set({"state": state, "at": time.time()})
    url = "https://accounts.google.com/o/oauth2/v2/auth?" + urllib.parse.urlencode({
        "client_id": GOOGLE_CLIENT_ID.value, "redirect_uri": redirect_uri(), "response_type": "code",
        "access_type": "offline", "prompt": "consent", "scope": " ".join(SCOPES), "state": state})
    return https_fn.Response(status=302, headers={"Location": url})


@https_fn.on_request(region=REGION, secrets=[GOOGLE_CLIENT_SECRET])
def google_auth_callback(req: https_fn.Request) -> https_fn.Response:
    """OAuth redirect target: check the state value (CSRF protection, 15 min lifetime), exchange the
    authorization code for tokens and store the refresh token in private/google, which no client can
    read. Then send the browser back to the app.
    """
    st = fs().document("private/oauth_state").get().to_dict() or {}
    if not st or req.args.get("state") != st.get("state") or time.time() - st.get("at", 0) > 900:
        return https_fn.Response("Invalid or expired sign-in attempt. Start again from the web app.", status=400)
    if req.args.get("error"):
        set_google_status(connected=False, error=req.args.get("error"))
        return https_fn.Response(status=302, headers={"Location": APP_URL.value + "/#settings"})
    r = requests.post("https://oauth2.googleapis.com/token", data={
        "code": req.args.get("code"), "client_id": GOOGLE_CLIENT_ID.value, "client_secret": GOOGLE_CLIENT_SECRET.value,
        "redirect_uri": redirect_uri(), "grant_type": "authorization_code"}, timeout=30)
    if r.status_code != 200:
        set_google_status(connected=False, error=f"token exchange {r.status_code}")
        return https_fn.Response(f"Token exchange failed: {r.text[:300]}", status=502)
    tok = r.json()
    if "refresh_token" not in tok:
        set_google_status(connected=False, error="no refresh token returned")
        return https_fn.Response("Google returned no refresh token. Remove the app's access in your Google account and retry.", status=502)
    fs().document("private/google").set({"refresh_token": tok["refresh_token"], "scope": tok.get("scope", ""),
                                         "at": firestore.SERVER_TIMESTAMP})
    fs().document("private/oauth_state").delete()
    set_google_status(connected=True, error=None, scope=tok.get("scope", ""), connectedAt=firestore.SERVER_TIMESTAMP)
    return https_fn.Response(status=302, headers={"Location": APP_URL.value + "/#settings"})


class GoogleHealth:
    def __init__(self):
        """Exchange the stored refresh token for a short-lived access token."""
        d = fs().document("private/google").get().to_dict()
        if not d or "refresh_token" not in d:
            raise RuntimeError("Google Health not connected")
        r = requests.post("https://oauth2.googleapis.com/token", data={
            "client_id": GOOGLE_CLIENT_ID.value, "client_secret": GOOGLE_CLIENT_SECRET.value,
            "refresh_token": d["refresh_token"], "grant_type": "refresh_token"}, timeout=30)
        if r.status_code != 200:
            set_google_status(connected=False, error="reconnect needed (refresh token expired or revoked)")
            raise RuntimeError(f"refresh failed {r.status_code}: {r.text[:200]}")
        self.token = r.json()["access_token"]

    def get(self, path, params=None, raw=False):
        """GET a Google Health API path with retries and exponential back-off on 429/5xx responses."""
        for attempt in range(4):
            r = requests.get(GH + path, params=params, timeout=60,
                             headers={"Authorization": "Bearer " + self.token, "Accept": "*/*" if raw else "application/json"})
            if r.status_code in (429, 500, 502, 503, 504):
                time.sleep(2 ** attempt)
                continue
            if r.status_code != 200:
                raise RuntimeError(f"{r.status_code} {path}: {r.text[:300]}")
            return r.content if raw else r.json()
        raise RuntimeError(f"gave up: {path}")

    def points(self, data_type, flt, method="", version="v4", page_size=None):
        """List data points of one type matching a filter, following page tokens until done."""
        path = f"/{version}/users/me/dataTypes/{data_type}/dataPoints{method}"
        p, out = {"filter": flt}, []
        if page_size:
            p["pageSize"] = page_size
        while True:
            j = self.get(path, p)
            out += j.get("dataPoints", [])
            if not j.get("nextPageToken"):
                return out
            p["pageToken"] = j["nextPageToken"]


# ----------------------------------------------------------------- context pulls
def session_window(sid: str) -> tuple[dt.datetime, dt.datetime, dict]:
    """UTC start/end of a session from the hub's meta.json (uploaded as raw/{sid}/hub/meta.json.p000)."""
    meta = {}
    blob = bucket().blob(f"raw/{sid}/hub/meta.json.p000")
    if blob.exists():
        meta = json.loads(blob.download_as_text() or "{}")
    else:                          # nodes fall back to the Realtime Database when Storage refuses an upload
        part = db.reference(f"/raw/{sid}/hub/meta_json/0").get()
        if part:
            import base64
            meta = json.loads(base64.b64decode(part) or b"{}")
    utc0 = meta.get("utcMsAtHubUs")
    hub_us = meta.get("hubUs", 0)
    if utc0:
        start = dt.datetime.fromtimestamp(utc0 / 1000, dt.timezone.utc)
        end_us = meta.get("endLocalUs")
        end = start + dt.timedelta(microseconds=(end_us - hub_us)) if end_us else start + dt.timedelta(hours=2)
    else:  # fall back to the session ID (UTC YYYYMMDD-HHMMSS)
        start = dt.datetime.strptime(sid, "%Y%m%d-%H%M%S").replace(tzinfo=dt.timezone.utc)
        end = start + dt.timedelta(hours=2)
    return start, end, meta


def pick_exercise(exercises: list, start: dt.datetime, end: dt.datetime):
    """Choose the Google Health exercise that overlaps the session window the most."""
    best, best_overlap = None, 0.0
    for e in exercises:
        iv = find_key(e, "interval") or {}
        s, f = parse_rfc3339(iv.get("startTime")), parse_rfc3339(iv.get("endTime"))
        if not s or not f:
            continue
        overlap = (min(f, end + dt.timedelta(minutes=15)) - max(s, start - dt.timedelta(minutes=15))).total_seconds()
        if overlap > best_overlap:
            best, best_overlap = e, overlap
    return best


def first_trackpoint(tcx: bytes):
    """Latitude and longitude of the first point of a TCX route (for the weather lookup)."""
    t = tcx.decode("utf-8", "ignore")
    la = re.search(r"<LatitudeDegrees>([-\d.]+)</LatitudeDegrees>", t)
    lo = re.search(r"<LongitudeDegrees>([-\d.]+)</LongitudeDegrees>", t)
    return (float(la.group(1)), float(lo.group(1))) if la and lo else None


def weather_at(lat: float, lon: float, when: dt.datetime) -> dict:
    """Hourly Open-Meteo weather at a place and time: the forecast API (which also serves the last 92
    days) for recent runs, the archive API for older ones. No API key is needed.
    """
    hourly = "temperature_2m,apparent_temperature,relative_humidity_2m,wind_speed_10m,precipitation"
    age_days = (dt.datetime.now(dt.timezone.utc) - when).days
    if age_days <= 90:  # forecast API serves up to 92 past days
        url = "https://api.open-meteo.com/v1/forecast"
        q = {"latitude": lat, "longitude": lon, "hourly": hourly, "past_days": min(92, age_days + 2),
             "forecast_days": 1, "timezone": "UTC"}
    else:
        url = "https://archive-api.open-meteo.com/v1/archive"
        d = when.date().isoformat()
        q = {"latitude": lat, "longitude": lon, "hourly": hourly, "start_date": d, "end_date": d, "timezone": "UTC"}
    r = requests.get(url, params=q, timeout=30)
    r.raise_for_status()
    j = r.json()
    times = j.get("hourly", {}).get("time", [])
    target = when.replace(minute=0, second=0, microsecond=0).strftime("%Y-%m-%dT%H:00")
    i = times.index(target) if target in times else None
    pick = {k: (v[i] if i is not None else None) for k, v in j.get("hourly", {}).items() if k != "time"}
    return {"raw": j, "atHour": target, **pick}


def pull_context(sid: str) -> dict:
    """Pull all context for a session: the matching exercise (route, heart rate, speed), the night's
    sleep, 28 days of daily HRV and resting heart rate, and weather at the start point. Raw
    responses go to Storage context/<sid>/; the summary is returned for Firestore.
    """
    start, end, meta = session_window(sid)
    summary: dict = {"start": start.isoformat(), "end": end.isoformat(), "pulledAt": dt.datetime.now(dt.timezone.utc).isoformat()}
    base = f"context/{sid}"
    gh = GoogleHealth()
    d0 = start.date()
    civ = lambda d: d.isoformat()

    # Run: exercise sessions around the session date; pick the one overlapping our window
    ex = gh.points("exercise", f'exercise.interval.civil_start_time >= "{civ(d0 - dt.timedelta(days=27))}" '
                               f'AND exercise.interval.civil_start_time < "{civ(d0 + dt.timedelta(days=2))}"')
    save_blob(f"{base}/exercise_28d.json", ex)
    run = pick_exercise(ex, start, end)
    summary["exercise28d"] = len(ex)
    latlon = None
    if run:
        save_blob(f"{base}/run_session.json", run)
        iv = find_key(run, "interval") or {}
        t0, t1 = iv.get("startTime"), iv.get("endTime")
        summary["run"] = {"name": run.get("name") or run.get("dataPointName"), "startTime": t0, "endTime": t1,
                          "hasGps": bool(find_key(run, "hasGps")), "type": find_key(run, "exerciseType"),
                          "distanceM": (find_key(run, "distanceMillimeters") or 0) / 1000 or None}
        name = run.get("name") or run.get("dataPointName")
        if find_key(run, "hasGps") and name:
            try:
                tcx = gh.get(f"/v4/{name}:exportExerciseTcx", {"alt": "media"}, raw=True)
                save_blob(f"{base}/run.tcx", tcx, "application/vnd.garmin.tcx+xml")
                latlon = first_trackpoint(tcx)
            except RuntimeError as e:
                summary["tcxError"] = str(e)[:200]
        for t, ver in [("heart-rate", "v4"), ("step-cadence", "v4beta"), ("speed", "v4beta"), ("stride-length", "v4beta")]:
            f = t.replace("-", "_")
            try:
                pts = gh.points(t, f'{f}.sample_time.physical_time >= "{t0}" AND {f}.sample_time.physical_time < "{t1}"',
                                version=ver, page_size=1000)
                save_blob(f"{base}/run_{t}.json", pts)
                summary.setdefault("telemetry", {})[t] = len(pts)
            except RuntimeError as e:
                summary.setdefault("telemetryErrors", {})[t] = str(e)[:160]
    # Night before: sleep sessions ending on the run's (UTC) date
    sleep = gh.points("sleep", f'sleep.interval.civil_end_time >= "{civ(d0)}" AND sleep.interval.civil_end_time < "{civ(d0 + dt.timedelta(days=1))}"',
                      ":reconcile")
    save_blob(f"{base}/sleep.json", sleep)
    main = next((s for s in sleep if find_key(s, "mainSleep")), sleep[0] if sleep else None)
    if main:
        sm = find_key(main, "summary") or {}
        summary["sleep"] = {k: sm.get(k) for k in ("minutesAsleep", "minutesAwake", "minutesInSleepPeriod", "minutesToFallAsleep")}
    # Daily baselines (28 days)
    for t in ("daily-heart-rate-variability", "daily-resting-heart-rate", "daily-respiratory-rate"):
        f = t.replace("-", "_")
        try:
            pts = gh.points(t, f'{f}.date >= "{civ(d0 - dt.timedelta(days=27))}" AND {f}.date < "{civ(d0 + dt.timedelta(days=1))}"')
            save_blob(f"{base}/{t}_28d.json", pts)
            summary.setdefault("daily", {})[t] = len(pts)
        except RuntimeError as e:
            summary.setdefault("dailyErrors", {})[t] = str(e)[:160]
    # Weather at the start point (GPS if available, else home)
    lat, lon = latlon or (float(HOME_LAT.value), float(HOME_LON.value))
    try:
        w = weather_at(lat, lon, start)
        save_blob(f"{base}/weather.json", w.pop("raw"))
        summary["weather"] = {**w, "lat": lat, "lon": lon, "fromGps": latlon is not None}
    except Exception as e:  # noqa: BLE001
        summary["weatherError"] = str(e)[:200]
    summary["haveRun"] = run is not None
    return summary


def process_session(sid: str):
    """Pull context for a session and store it in sessions/<sid> with a status the app shows
    (context_ready, waiting_google or context_error).
    """
    doc = fs().document(f"sessions/{sid}")
    try:
        ctx = pull_context(sid)
        status = "context_ready" if ctx.get("haveRun") else "waiting_google"
        doc.set({"context": ctx, "status": status, "contextAttempts": firestore.Increment(1),
                 "updatedAt": firestore.SERVER_TIMESTAMP}, merge=True)
    except RuntimeError as e:
        doc.set({"status": "context_error", "contextError": str(e)[:300], "contextAttempts": firestore.Increment(1),
                 "updatedAt": firestore.SERVER_TIMESTAMP}, merge=True)


# ----------------------------------------------------------------- analysis (no laptop)
TOOLS = pathlib.Path(__file__).resolve().parent / "stride_tools"
HOME = pathlib.Path("/tmp/stride")


def claim(sid: str) -> bool:
    """Only one invocation analyses a session (every node's upload fires this trigger)."""
    def tx(cur):
        """Transaction body: take the session unless another live claim (younger than 15 min) holds it."""
        if cur and cur.get("state") in ("claimed", "downloading", "analysing", "done", "no_run") and \
                time.time() * 1000 - cur.get("at", 0) < 15 * 60 * 1000:
            return cur          # someone else has it (stale claims older than 15 min are retaken)
        if cur and cur.get("state") in ("done", "no_run"):
            return cur
        return {"state": "claimed", "at": int(time.time() * 1000)}
    before = db.reference(f"/uploads/{sid}/processed").get()
    res = db.reference(f"/uploads/{sid}/processed").transaction(tx)
    return bool(res) and res.get("state") == "claimed" and (not before or before.get("state") != "claimed")


def analyse(sid: str, node: dict) -> bool:
    """Run the analysis pipeline (the tools/ code copied into stride_tools/) for one session in /tmp
    and publish the run report. Returns True on success.
    """
    os.environ["STRIDE_HOME"] = str(HOME)
    os.environ.setdefault("MPLCONFIGDIR", "/tmp/mpl")
    (HOME / "data").mkdir(parents=True, exist_ok=True)
    if str(TOOLS) not in sys.path:
        sys.path.insert(0, str(TOOLS))
    import stride_server as S                    # the same pipeline the laptop server uses
    S.HERE, S.DATA = TOOLS, HOME / "data"
    cal = db.reference("/calibration/json").get()      # per-node calibration carried between runs
    if cal:
        (HOME / "calibration.json").write_text(cal)

    def prepare(sdir: pathlib.Path):
        """Google Health + weather context pulled by pull_context() -> the files the analysis reads."""
        ctx = (fs().document(f"sessions/{sid}").get().to_dict() or {}).get("context") or {}
        (sdir / "context").mkdir(exist_ok=True)
        got = []
        tcx = bucket().blob(f"context/{sid}/run.tcx")
        if tcx.exists():
            (sdir / "context" / "run.tcx").write_bytes(tcx.download_as_bytes()); got.append("route")
        w = ctx.get("weather")
        if w:
            (sdir / "context" / "weather.json").write_text(json.dumps({"at_start": w, "source": "open-meteo via Cloud Function"}))
            got.append("weather")
        if ctx.get("start"):
            day = ctx["start"][:10]
            g = HOME / "data" / "google" / day
            g.mkdir(parents=True, exist_ok=True)
            for name in ["sleep.json", "daily-heart-rate-variability_28d.json", "daily-resting-heart-rate_28d.json"]:
                b = bucket().blob(f"context/{sid}/{name}")
                if b.exists():
                    (g / name).write_bytes(b.download_as_bytes()); got.append(name.split("_")[0].replace(".json", ""))
        return ", ".join(got) or "none"

    ok = S.process(sid, node, keep_raw=True, prepare=prepare)
    if (HOME / "calibration.json").exists():
        db.reference("/calibration/json").set((HOME / "calibration.json").read_text())
    return ok


# ----------------------------------------------------------------- triggers
@db_fn.on_value_written(reference="/uploads/{sid}/{role}", region=REGION, secrets=[GOOGLE_CLIENT_SECRET],
                        timeout_sec=540, memory=options.MemoryOption.GB_2, cpu=1, max_instances=3)
def on_upload_written(event: db_fn.Event[db_fn.Change]) -> None:
    """Trigger on every write to /uploads/<sid>/<role>. Ignores progress updates; when a node reports
    done and every expected node has finished, claims the session (so a repeated or concurrent
    trigger exits), pulls context and runs the analysis.
    """
    sid, role = event.params["sid"], event.params["role"]
    after = event.data.after
    if role not in ROLES or not isinstance(after, dict) or not after.get("done"):
        return                     # progress updates, the processed/expected keys, deletions
    node = db.reference(f"/uploads/{sid}").get() or {}
    expected = [r for r in ROLES if (node.get("expected") or {}).get(r)] or ROLES
    done = [r for r in ROLES if isinstance(node.get(r), dict) and node[r].get("done")]
    doc = fs().document(f"sessions/{sid}")
    existing = doc.get()
    try:
        start, end, meta = session_window(sid) if "hub" in done else (None, None, {})
    except Exception:              # noqa: BLE001  (meta may be in the database instead of Storage)
        start, end, meta = None, None, {}
    doc.set({
        "sessionId": sid, "expected": expected, "uploaded": done,
        "bytes": {r: node[r].get("bytes") for r in done},
        "uploadMs": {r: node[r].get("uploadMs") for r in done},
        "via": {r: node[r].get("via") for r in done},
        "start": start.isoformat() if start else None, "end": end.isoformat() if end else None,
        "status": "uploading" if set(expected) - set(done) else "uploaded",
        "createdAt": existing.to_dict().get("createdAt") if existing.exists else firestore.SERVER_TIMESTAMP,
        "updatedAt": firestore.SERVER_TIMESTAMP,
    }, merge=True)
    if set(expected) - set(done) or not claim(sid):
        return
    try:
        process_session(sid)       # Google Health + weather context (optional)
    except Exception as e:         # noqa: BLE001
        print("context failed:", e)
    analyse(sid, db.reference(f"/uploads/{sid}").get() or {})


@https_fn.on_call(region=REGION, secrets=[GOOGLE_CLIENT_SECRET], timeout_sec=540, memory=options.MemoryOption.GB_2, cpu=1)
def request_analysis(req: https_fn.CallableRequest):
    """Web app: re-analyse one uploaded session (e.g. after a better calibration)."""
    if not req.auth or req.auth.uid != OWNER_UID.value:
        raise https_fn.HttpsError(https_fn.FunctionsErrorCode.PERMISSION_DENIED, "owner only")
    sid = (req.data or {}).get("sessionId", "")
    node = db.reference(f"/uploads/{sid}").get() if re.fullmatch(r"[\w-]{4,24}", sid) else None
    if not node:
        raise https_fn.HttpsError(https_fn.FunctionsErrorCode.NOT_FOUND, "no upload for that session")
    db.reference(f"/uploads/{sid}/processed").set({"state": "claimed", "at": int(time.time() * 1000)})
    try:
        process_session(sid)
    except Exception as e:         # noqa: BLE001
        print("context failed:", e)
    ok = analyse(sid, db.reference(f"/uploads/{sid}").get() or {})
    return {"ok": ok, "state": (db.reference(f"/uploads/{sid}/processed").get() or {}).get("state")}


@scheduler_fn.on_schedule(schedule="every 30 minutes", region=REGION, secrets=[GOOGLE_CLIENT_SECRET], timeout_sec=540)
def retry_context(event: scheduler_fn.ScheduledEvent) -> None:
    """Every 30 min: retry sessions whose Google Health run was not yet available (for up to 48 h)."""
    cutoff = dt.datetime.now(dt.timezone.utc) - dt.timedelta(hours=48)
    for d in fs().collection("sessions").where("status", "in", ["waiting_google", "context_error"]).stream():
        s = d.to_dict()
        upd = s.get("updatedAt")
        if upd and upd > cutoff and s.get("contextAttempts", 0) < 96:
            process_session(d.id)


@scheduler_fn.on_schedule(schedule="45 7 * * *", timezone=scheduler_fn.Timezone("Europe/London"), region=REGION,
                          secrets=[GOOGLE_CLIENT_SECRET], timeout_sec=300)
def daily_context(event: scheduler_fn.ScheduledEvent) -> None:
    """Every morning: store last night's sleep and the day's HRV, resting heart rate and respiratory
    rate in daily/<date>, so baselines build up even on days without a run.
    """
    gh = GoogleHealth()
    today = dt.date.today()
    sleep = gh.points("sleep", f'sleep.interval.civil_end_time >= "{today.isoformat()}" AND sleep.interval.civil_end_time < "{(today + dt.timedelta(days=1)).isoformat()}"', ":reconcile")
    out = {"date": today.isoformat(), "sleepSessions": len(sleep), "updatedAt": firestore.SERVER_TIMESTAMP}
    main = next((s for s in sleep if find_key(s, "mainSleep")), sleep[0] if sleep else None)
    if main:
        sm = find_key(main, "summary") or {}
        out["sleep"] = {k: sm.get(k) for k in ("minutesAsleep", "minutesAwake", "minutesInSleepPeriod", "minutesToFallAsleep")}
    for t in ("daily-heart-rate-variability", "daily-resting-heart-rate", "daily-respiratory-rate"):
        f = t.replace("-", "_")
        try:
            pts = gh.points(t, f'{f}.date >= "{(today - dt.timedelta(days=2)).isoformat()}" AND {f}.date < "{(today + dt.timedelta(days=1)).isoformat()}"')
            out[t] = pts[-1] if pts else None
        except RuntimeError as e:
            out[t + "_error"] = str(e)[:160]
    save_blob(f"context/daily/{today.isoformat()}_sleep.json", sleep)
    fs().document(f"daily/{today.isoformat()}").set(out, merge=True)


@https_fn.on_call(region=REGION, secrets=[GOOGLE_CLIENT_SECRET], timeout_sec=300)
def request_context(req: https_fn.CallableRequest):
    """Callable from the web app (owner only): re-pull context for one session."""
    if not req.auth or req.auth.uid != OWNER_UID.value:
        raise https_fn.HttpsError(https_fn.FunctionsErrorCode.PERMISSION_DENIED, "owner only")
    sid = (req.data or {}).get("sessionId", "")
    if not re.fullmatch(r"[\w-]{4,24}", sid):
        raise https_fn.HttpsError(https_fn.FunctionsErrorCode.INVALID_ARGUMENT, "bad sessionId")
    process_session(sid)
    return {"ok": True, "session": fs().document(f"sessions/{sid}").get().to_dict().get("status")}
