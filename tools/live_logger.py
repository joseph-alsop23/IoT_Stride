#!/usr/bin/env python3
"""Log the hub's /live status to CSV for system-performance analysis (battery life, RSSI, cloud
latency, ESP-NOW reception, flash use). Leave it running on the laptop during bench tests or a
battery-drain test. Ctrl-C to stop; the CSV is flushed every row.

Setup: tools/service-account.json (see fetch_session.py), pip install firebase-admin
Usage: python live_logger.py                      -> data/live_<date>.csv, every 10 s
       python live_logger.py --every 5 --db https://<id>-default-rtdb.europe-west1.firebasedatabase.app
Then:  python live_report.py data/live_<date>.csv
"""
import argparse
import csv
import datetime as dt
import json
import pathlib
import time

import firebase_admin
from firebase_admin import credentials, db

HERE = pathlib.Path(__file__).resolve().parent
NODE_FIELDS = ["state", "ageMs", "battMv", "flashFreeKb", "imuOk", "magOk", "fsrRaw", "contact", "amaxMg", "gmaxDps",
               "bmagUt", "samples", "drops", "beaconsRx", "lastBeaconSeq", "contacts", "pending", "rssi", "session"]
NET_FIELDS = ["ssid", "hotspot", "wifiRssi", "channel", "timeOk", "latencyMs"]
ROLES = ["hub", "shinL", "shinR"]


def main():
    """Poll the hub's /live status every few seconds and append one CSV row per node (battery,
    RSSI, flash, cloud latency, beacons received) for battery-life and link-quality tests.
    """
    ap = argparse.ArgumentParser()
    ap.add_argument("--every", type=float, default=10.0, help="seconds between reads")
    ap.add_argument("--db", default=None, help="RTDB URL (default <project>-default-rtdb.europe-west1...)")
    ap.add_argument("--out", default=None)
    a = ap.parse_args()
    key = HERE / "service-account.json"
    project = json.loads(key.read_text())["project_id"]
    url = a.db or f"https://{project}-default-rtdb.europe-west1.firebasedatabase.app"
    firebase_admin.initialize_app(credentials.Certificate(str(key)), {"databaseURL": url})
    out = pathlib.Path(a.out or HERE / "data" / f"live_{dt.datetime.now():%Y%m%d_%H%M%S}.csv")
    out.parent.mkdir(parents=True, exist_ok=True)
    cols = ["pc_utc_ms", "updatedAt", "hub_age_s"] + [f"net_{f}" for f in NET_FIELDS] + \
           [f"{r}_{f}" for r in ROLES for f in NODE_FIELDS]
    ref = db.reference("/live")
    last_upd = None
    with out.open("w", newline="") as fh:
        w = csv.writer(fh)
        w.writerow(cols)
        print(f"Logging /live every {a.every:g} s to {out}  (Ctrl-C to stop)")
        while True:
            t0 = time.time()
            try:
                L = ref.get() or {}
            except Exception as e:  # network blips must not end a multi-hour drain test
                print("read failed:", e)
                time.sleep(a.every)
                continue
            now = int(time.time() * 1000)
            upd = L.get("updatedAt")
            row = [now, upd, round((now - upd) / 1000, 1) if upd else ""]
            net = L.get("net") or {}
            row += [net.get(f, "") for f in NET_FIELDS]
            for r in ROLES:
                n = L.get(r) or {}
                row += [n.get(f, "") for f in NODE_FIELDS]
            w.writerow(row)
            fh.flush()
            if upd != last_upd:
                hub = L.get("hub") or {}
                s = f"{dt.datetime.now():%H:%M:%S} hub {hub.get('battMv', '–')} mV {hub.get('state', '–')} | " \
                    f"wifi {net.get('wifiRssi', '–')} dBm cloud {net.get('latencyMs', '–')} ms"
                for r in ROLES[1:]:
                    n = L.get(r) or {}
                    if n:
                        s += f" | {r} {n.get('battMv', '–')} mV {n.get('rssi', '–')} dBm age {n.get('ageMs', '–')} ms"
                print(s)
                last_upd = upd
            time.sleep(max(0.0, a.every - (time.time() - t0)))


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        print("\nstopped")
