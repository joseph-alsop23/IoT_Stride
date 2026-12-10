#!/usr/bin/env python3
"""Open-Meteo weather for a Stride session (no key needed). Uses the run's GPS start if a TCX is found,
otherwise --lat/--lon (default: central London). Writes <session>/context/weather.json.

Usage: py tools/weather.py tools/data/<session> [--lat 51.50 --lon -0.17]
"""
import argparse, datetime as dt, json, pathlib, requests

ap = argparse.ArgumentParser()
ap.add_argument("session")
ap.add_argument("--lat", type=float, default=51.4988)
ap.add_argument("--lon", type=float, default=-0.1749)
a = ap.parse_args()
sdir = pathlib.Path(a.session)
meta = json.loads((sdir / "hub" / "meta.json").read_text())
utc = meta.get("utcMsAtHubUs") or 0
if utc < 1.7e12:
    raise SystemExit("Session has no UTC time (started without a clock): pass the date with a manual call instead.")
t = dt.datetime.fromtimestamp(utc / 1000, dt.timezone.utc)
r = requests.get("https://api.open-meteo.com/v1/forecast", params={
    "latitude": a.lat, "longitude": a.lon, "past_days": 7, "forecast_days": 1, "timezone": "UTC",
    "hourly": "temperature_2m,relative_humidity_2m,apparent_temperature,precipitation,wind_speed_10m,wind_direction_10m"},
    timeout=30)
r.raise_for_status()
h = r.json()["hourly"]
key = t.strftime("%Y-%m-%dT%H:00")
i = h["time"].index(key) if key in h["time"] else None
out = {"session_utc": t.isoformat(), "lat": a.lat, "lon": a.lon, "source": "open-meteo forecast API (past_days=7)",
       "at_start": {k: v[i] for k, v in h.items()} if i is not None else None, "hourly_last_7_days": h}
(sdir / "context").mkdir(exist_ok=True)
(sdir / "context" / "weather.json").write_text(json.dumps(out, indent=1))
print(json.dumps(out["at_start"], indent=1))
