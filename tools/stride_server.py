#!/usr/bin/env python3
"""Stride analysis server: turns uploaded runs into run reports with no cables.

Nodes sync over home Wi-Fi when they come back (raw log files -> Cloud Storage, or the Realtime Database if
Storage is unavailable; manifest with CRC-32s -> /uploads/<session>/<role>). This server watches /uploads,
and for every session whose nodes have all finished uploading it:

  1. downloads every part and checks its CRC-32          -> tools/data/<session>/<role>/<file>
  2. decode_session.py   (binary blocks -> CSV, beacon clock sync)
  3. calibrate.py        (any calibration segments: base posture, bench, magnet)
  4. weather.py + Google Health pull (if tools/google_token.json exists)
  5. gait.py             (strides, landing angle, pelvic drop, step width, filters)
  6. report_figs.py + publish_run.py  -> /runs/<session>   (the web app shows it)

and records progress in /uploads/<session>/processed, plus a heartbeat in /server (the app shows "analysis online").

Setup once: Firebase console > Project settings > Service accounts > Generate new private key
            -> save as tools/service-account.json (gitignored). py -m pip install -r tools/requirements.txt
Run:        py tools/stride_server.py              (leave it running on the laptop)
            py tools/stride_server.py --once       (process what is waiting, then exit)
            py tools/stride_server.py --reprocess 20261210-050240
"""
import argparse, base64, datetime as dt, json, pathlib, socket, subprocess, sys, time, traceback, zlib

import firebase_admin
from firebase_admin import credentials, db, storage

HERE = pathlib.Path(__file__).resolve().parent
DATA = HERE / "data"
VERSION = "1.1"
DEFAULT_DB = "https://strideapp-109bf-default-rtdb.europe-west1.firebasedatabase.app"


def log(*a):
    """Print with a timestamp (flushed, so it shows immediately in a console window)."""
    print(time.strftime("%H:%M:%S"), *a, flush=True)


def init(db_url):
    """Initialise the Firebase Admin SDK from tools/service-account.json for the given database URL."""
    key = HERE / "service-account.json"
    if not key.exists():
        sys.exit("tools/service-account.json missing: Firebase console > Project settings > Service accounts > Generate new private key")
    project = json.loads(key.read_text())["project_id"]
    firebase_admin.initialize_app(credentials.Certificate(str(key)),
                                  {"databaseURL": db_url, "storageBucket": f"{project}.firebasestorage.app"})


def run(step, args, timeout=1200):
    """Run one pipeline step as a subprocess, log how long it took and return (ok, combined output)."""
    t0 = time.time()
    r = subprocess.run([sys.executable, str(HERE / args[0])] + [str(a) for a in args[1:]], cwd=HERE,
                       capture_output=True, text=True, timeout=timeout)
    ok = r.returncode == 0
    log(f"  {step}: {'ok' if ok else 'FAILED'} ({time.time() - t0:.0f} s)")
    if not ok:
        log("   ", (r.stderr or r.stdout).strip().splitlines()[-1][:300] if (r.stderr or r.stdout).strip() else "")
    return ok, (r.stdout + r.stderr)[-2000:]


def ready(sid, u, settle_s=180):
    """All expected roles uploaded (or, without an expected list, nothing has changed for a while)."""
    roles = [k for k, v in u.items() if isinstance(v, dict) and "files" in v and v.get("done")]
    if not roles:
        return False, roles
    exp = [r for r, on in (u.get("expected") or {}).items() if on]
    if exp:
        return all(r in roles for r in exp), roles
    last = max((v.get("at", 0) for v in u.values() if isinstance(v, dict)), default=0)
    return time.time() * 1000 - last > settle_s * 1000, roles


def fetch(sid, role, manifest, out):
    """Download one node's files for a session using its manifest (Cloud Storage parts or base64
    parts in the Realtime Database), check each part's CRC-32 and join the parts into files.
    """
    out.mkdir(parents=True, exist_ok=True)
    bucket = None
    total = 0
    for key, f in (manifest.get("files") or {}).items():
        name = f.get("name") or key.replace("_", ".")
        crcs = f.get("crc32") or []
        parts = int(f.get("parts", len(crcs)))
        buf = bytearray()
        for i in range(parts):
            if f.get("store") == "storage":
                bucket = bucket or storage.bucket()
                b = bucket.blob(f"raw/{sid}/{role}/{name}.p{i:03d}").download_as_bytes()
            else:
                s = db.reference(f"raw/{sid}/{role}/{key}/{i}").get()
                if s is None:
                    raise RuntimeError(f"{role}/{name} part {i} missing")
                b = base64.b64decode(s)
            if i < len(crcs) and zlib.crc32(b) != int(crcs[i]):
                raise RuntimeError(f"{role}/{name} part {i}: CRC mismatch")
            buf += b
        (out / name).write_bytes(bytes(buf))
        total += len(buf)
    return total


def phone_marks():
    """Phone marks from the web app -> data/phone_marks_cloud.csv (the analysis merges every phone_marks*.csv)."""
    pm = db.reference("phonemarks").get() or {}
    rows = sorted((m for m in pm.values() if isinstance(m, dict) and "utc_ms" in m), key=lambda m: m["utc_ms"])
    DATA.mkdir(exist_ok=True)
    (DATA / "phone_marks_cloud.csv").write_text("session,label,utc_ms,hub_online\n" + "\n".join(
        f"{m.get('session', '')},{m.get('label', '')},{int(m['utc_ms'])},{m.get('hub_online', '')}" for m in rows) + "\n")
    return len(rows)


def process(sid, u, keep_raw=True, prepare=None):
    """Process one uploaded session end to end: fetch every node, decode, calibrate, add context,
    analyse, make figures and publish /runs/<sid>. Progress is written to /uploads/<sid>/processed so
    the app can show it. `prepare` lets the Cloud Function place context files before analysis.
    """
    ref = db.reference(f"uploads/{sid}/processed")
    t0 = time.time()
    steps = {}

    def status(state, **kw):
        """Write the processing state for this session to the database."""
        ref.set({"state": state, "steps": steps, "host": socket.gethostname(), "at": int(time.time() * 1000), **kw})

    log(f"session {sid}")
    status("downloading")
    sdir = DATA / sid
    nbytes = 0
    for role, man in u.items():
        if isinstance(man, dict) and "files" in man and man.get("done"):
            nbytes += fetch(sid, role, man, sdir / role)
    steps["download"] = f"{nbytes / 1e6:.1f} MB, CRC ok"
    log(f"  download: {nbytes / 1e6:.1f} MB, every part CRC-checked")
    steps["phone_marks"] = phone_marks()
    if prepare:                      # Cloud Functions: put the Google Health / weather context in place
        try:
            steps["context"] = prepare(sdir)
        except Exception as e:       # context is optional; the run is still analysed
            steps["context"] = f"failed: {str(e)[:120]}"
    status("analysing")
    ok, _ = run("decode", ["decode_session.py", sdir]); steps["decode"] = ok
    if not ok:
        status("error", error="decode failed"); return False
    steps["calibrate"] = run("calibrate", ["calibrate.py", sdir])[0]
    if not (sdir / "context" / "weather.json").exists():
        steps["weather"] = run("weather", ["weather.py", sdir], timeout=60)[0]
    meta = json.loads((sdir / "hub" / "meta.json").read_text()) if (sdir / "hub" / "meta.json").exists() else {}
    if (HERE / "google_token.json").exists() and meta.get("utcMsAtHubUs"):
        day = dt.datetime.fromtimestamp(meta["utcMsAtHubUs"] / 1000, dt.timezone.utc).date().isoformat()
        steps["google_health"] = run("google health", ["google_health_local_test.py", "pull", "--date", day], timeout=180)[0]
    ok, out = run("gait", ["gait.py", sdir]); steps["gait"] = ok
    if not ok:
        status("no_run", note="no running found (calibration or bench session?)", seconds=round(time.time() - t0))
        return True
    steps["figures"] = run("figures", ["report_figs.py", sdir])[0]
    ok, _ = run("publish", ["publish_run.py", sdir]); steps["publish"] = ok
    if ok:
        r = json.loads((sdir / "run.json").read_text())
        old = db.reference(f"runs/{sid}/user").get()
        if old:
            r["user"] = old
        r["pipeline"] = {"server": VERSION, "seconds": round(time.time() - t0), "bytes": nbytes}
        db.reference(f"runs/{sid}").set(r)
        log(f"  published /runs/{sid}")
    status("done" if ok else "error", seconds=round(time.time() - t0))
    if ok and not keep_raw:
        db.reference(f"raw/{sid}").delete()
    return ok


def main():
    """Watch /uploads and process each session once every expected node has finished uploading.
    --once processes what is waiting and exits; --reprocess runs named sessions again.
    """
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", default=DEFAULT_DB)
    ap.add_argument("--once", action="store_true")
    ap.add_argument("--reprocess", nargs="*", default=[])
    ap.add_argument("--drop-raw", action="store_true", help="delete /raw/<session> after a successful run")
    ap.add_argument("--every", type=float, default=10.0)
    a = ap.parse_args()
    init(a.db)
    log(f"Stride analysis server {VERSION} on {socket.gethostname()}: watching /uploads")
    forced = set(a.reprocess)
    done_count = 0
    while True:
        try:
            db.reference("server").set({"at": int(time.time() * 1000), "host": socket.gethostname(), "version": VERSION, "processed": done_count})
            ups = db.reference("uploads").get() or {}
            for sid, u in sorted(ups.items()):
                if not isinstance(u, dict):
                    continue
                st = (u.get("processed") or {}).get("state")
                if sid not in forced and st in ("done", "no_run", "error"):
                    continue
                ok_ready, roles = ready(sid, u)
                if not ok_ready and sid not in forced:
                    continue
                forced.discard(sid)
                try:
                    if process(sid, u, keep_raw=not a.drop_raw):
                        done_count += 1
                except Exception as e:
                    traceback.print_exc()
                    db.reference(f"uploads/{sid}/processed").set({"state": "error", "error": str(e)[:300], "at": int(time.time() * 1000)})
        except Exception as e:
            log("loop error:", e)
        if a.once:
            break
        time.sleep(a.every)


if __name__ == "__main__":
    main()
