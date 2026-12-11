#!/usr/bin/env python3
"""Package an analysed session for the Stride web app and (optionally) publish it to the Realtime Database.

  py tools/publish_run.py tools/data/<sid>            -> tools/data/<sid>/run.json
  py tools/publish_run.py tools/data/<sid> --push     -> also `firebase database:set /runs/<sid>` (uses your CLI login)

Needs gait.py to have run first (<sid>/gait/). Uses, when present:
  <sid>/sync_report.json, <sid>/figs/figs_summary.json, <sid>/context/weather.json,
  tools/data/google/<date>/ (sleep.json, daily-heart-rate-variability_28d.json, daily-resting-heart-rate_28d.json).
If the --push step fails, open the web app > Lab > "Import run file" and pick run.json instead.
"""
import argparse, datetime as dt, json, pathlib, subprocess, sys
import numpy as np, pandas as pd

HERE = pathlib.Path(__file__).resolve().parent
DATA_HOME = pathlib.Path(__import__("os").environ.get("STRIDE_HOME", HERE))
F = "compl_tau2"          # orientation filter used for headline numbers (lowest jitter in the filter comparison)


def rnd(x, d=1):
    """Round to d decimals, returning None for missing or non-finite values (JSON-safe)."""
    try:
        x = float(x)
        return None if not np.isfinite(x) else round(x, d)
    except Exception:
        return None


def find_key(o, k):
    """Depth-first search for the first value stored under key k in nested dicts and lists."""
    if isinstance(o, dict):
        if k in o: return o[k]
        for v in o.values():
            r = find_key(v, k)
            if r is not None: return r
    elif isinstance(o, list):
        for v in o:
            r = find_key(v, k)
            if r is not None: return r
    return None


def numbers_named(o, names):
    """All numbers in a Google Health point list under any of `names`, with their date if one is found."""
    out = []
    for p in (o if isinstance(o, list) else []):
        for n in names:
            v = find_key(p, n)
            if isinstance(v, (int, float)):
                d = find_key(p, "date")
                d = f"{d.get('year')}-{d.get('month'):02d}-{d.get('day'):02d}" if isinstance(d, dict) and d.get("year") else str(d or "")
                out.append((d, float(v)))
                break
    return sorted(out)


def binned(T, col, edges):
    """Median of a per-stride column in time bins given by edges (seconds into the run)."""
    if col not in T: return None
    idx = np.digitize(T.time_into_run_s, edges) - 1
    return [rnd(T[col][idx == i].median(), 1) if (idx == i).sum() >= 3 else None for i in range(len(edges) - 1)]


def main():
    """Build run.json for the web app from a session's gait outputs: headline numbers, per-leg
    statistics, 30 s series, per-stride columns for every filter, a raw-signal window, filter jitter,
    context and system diagnostics. --push writes it to /runs/<session> with the Firebase CLI.
    """
    ap = argparse.ArgumentParser()
    ap.add_argument("session")
    ap.add_argument("--push", action="store_true")
    ap.add_argument("--project", default="strideapp-109bf")
    ap.add_argument("--note", default="")
    a = ap.parse_args()
    sdir = pathlib.Path(a.session).resolve()
    gdir = sdir / "gait"
    S = json.loads((gdir / "summary.json").read_text())
    sid = S["session"]
    meta = json.loads((sdir / "hub" / "meta.json").read_text()) if (sdir / "hub" / "meta.json").exists() else {}

    tables = {}
    for leg in "LR":
        p = gdir / f"strides_{leg}.csv"
        if p.exists():
            T = pd.read_csv(p)
            tables[leg] = T[T.activity == "run"] if "activity" in T else T
    steps = pd.read_csv(gdir / "steps_mag.csv") if (gdir / "steps_mag.csv").exists() else None

    # run start (UTC) from the stride table, else the hub's clock
    start_utc = None
    for T in tables.values():
        if "utc_ms" in T and len(T):
            start_utc = float(T.utc_ms.iloc[0] - 1000 * T.time_into_run_s.iloc[0])
    if start_utc is None and meta.get("utcMsAtHubUs"):
        start_utc = float(meta["utcMsAtHubUs"])

    # headline numbers (running strides)
    def legm(leg, k):
        """Mean of metric k for one leg from the gait summary (None if missing)."""
        v = S.get("legs", {}).get(leg, {}).get(k)
        return v.get("mean") if isinstance(v, dict) else None

    def both(k, d=1):
        """Mean of metric k across the legs that have it."""
        v = [legm(l, k) for l in "LR" if legm(l, k) is not None]
        return rnd(np.mean(v), d) if v else None

    head = {
        "cadence_spm": both("cadence_spm"), "stride_ms": both("stride_ms"), "stance_ms": both("stance_ms"),
        "duty_factor": both("duty_factor", 3),
        "landing_angle_deg": both(f"shank_icrel_deg_{F}"),
        "pelvic_drop_deg": both(f"pdrop_exc_deg_{F}"),
        "imu_fsr_ms": both("imu_minus_fsr_ic_ms"),
        "strides": int(sum(len(T) for T in tables.values())),
    }
    if steps is not None and len(steps):
        d = steps.pass_dist_cm.dropna()
        head["step_width_cm"] = rnd(d.median())
        head["step_width_p10_cm"] = rnd(d.quantile(0.1))
        head["step_width_naive_cm"] = rnd(steps.pass_dist_rawnorm_cm.median())
    # symmetry index (R-L)/mean, %
    sym = {}
    for k, lab in [("stance_ms", "stance"), (f"shank_icrel_deg_{F}", "landing"), (f"pdrop_exc_deg_{F}", "pelvic_drop")]:
        l, r = legm("L", k), legm("R", k)
        if l is not None and r is not None and (l + r):
            sym[lab] = rnd(200 * (r - l) / (abs(l) + abs(r)))
    head["symmetry_pct"] = sym

    # time series: medians in 30 s bins
    tmax = max([T.time_into_run_s.max() for T in tables.values() if len(T)] + [0])
    edges = np.arange(0, tmax + 30, 30.0)
    series = {"t_min": [rnd((edges[i] + 15) / 60, 2) for i in range(len(edges) - 1)]}
    for leg, T in tables.items():
        series[leg] = {k: binned(T, c, edges) for k, c in [("cadence", "cadence_spm"), ("stance", "stance_ms"),
                       ("landing", f"shank_icrel_deg_{F}"), ("pelvic_drop", f"pdrop_exc_deg_{F}")]}
    T0 = next((T for T in tables.values() if "pace_min_km" in T), None)
    if T0 is not None:
        series["pace"] = binned(T0, "pace_min_km", edges)
        if "hr" in T0: series["hr"] = binned(T0, "hr", edges)
    if steps is not None and len(steps):
        series["width"] = binned(steps.rename(columns={"pass_dist_cm": "w"}), "w", edges)

    # per-stride scatter for the run page (decimated)
    pts = {}
    for leg, T in tables.items():
        Tk = T.iloc[:: max(1, len(T) // 300)]
        pts[leg] = {"t": [rnd(x / 60, 3) for x in Tk.time_into_run_s], "stance": [rnd(x, 0) for x in Tk.stance_ms],
                    "cadence": [rnd(x, 0) for x in Tk.cadence_spm]}

    # per-stride columns for the app's dashboard (every orientation filter, so filters can be compared in the app)
    FILTERS = ["madgwick_b0.01", "madgwick_b0.033", "madgwick_b0.1", "compl_tau0.5", "compl_tau2", "compl_tau5"]
    strides = {}
    for leg in "LR":
        p = gdir / f"strides_{leg}.csv"
        if not p.exists():
            continue
        A = pd.read_csv(p)
        colz = {"t": A.time_into_run_s.round(2), "act": (A.activity == "run").astype(int) if "activity" in A else 1,
                "stride": A.stride_ms.round(0), "stance": A.stance_ms.round(0), "duty": A.duty_factor.round(3),
                "cad": A.cadence_spm.round(1)}
        if "imu_minus_fsr_ic_ms" in A: colz["imufsr"] = A.imu_minus_fsr_ic_ms.round(1)
        if "pace_min_km" in A: colz["pace"] = A.pace_min_km.round(2)
        if "hr" in A: colz["hr"] = A.hr.round(0)
        for fi, f in enumerate(FILTERS):
            if f"shank_icrel_deg_{f}" in A: colz[f"land{fi}"] = A[f"shank_icrel_deg_{f}"].round(2)
            if f"pdrop_exc_deg_{f}" in A: colz[f"drop{fi}"] = A[f"pdrop_exc_deg_{f}"].round(2)
        strides[leg] = {k: [None if pd.isna(x) else (float(x) if not isinstance(x, (int, np.integer)) else int(x)) for x in v]
                        for k, v in colz.items()}
    # a few seconds of raw signal from steady running (FSR + thresholds + contacts, shank gyro, pelvis accel)
    raw = None
    try:
        sys.path.insert(0, str(HERE))
        from gait import contacts_from_raw
        leg0 = next(iter(tables))
        role = {"L": "shinL", "R": "shinR"}[leg0]
        I = pd.read_csv(sdir / role / "imu.csv"); I["t"] = I.hub_us / 1e6
        Hb = pd.read_csv(sdir / "hub" / "imu.csv"); Hb["t"] = Hb.hub_us / 1e6
        T = tables[leg0]
        mid = T.t_ic.iloc[len(T) // 2] if "t_ic" in T else I.t.iloc[len(I) // 2]
        wa, wb = mid - 0.5, mid + 3.5
        w = I[(I.t >= wa) & (I.t <= wb)]; hw = Hb[(Hb.t >= wa) & (Hb.t <= wb)]
        ctxw = I[(I.t >= wa - 3) & (I.t <= wb + 3)].fsr
        lo, hi = float(np.percentile(ctxw, 5)), float(np.percentile(ctxw, 95))
        gyro_axis = max(["gx_dps10", "gy_dps10", "gz_dps10"], key=lambda c: w[c].std())
        ic, to = contacts_from_raw(I.t.to_numpy(), I.fsr.to_numpy(), 1 / np.median(np.diff(I.t)))
        amag = np.sqrt(hw.ax_mg ** 2 + hw.ay_mg ** 2 + hw.az_mg ** 2) / 1000
        raw = {"leg": leg0, "t": [round(x - wa, 4) for x in w.t], "fsr": [int(x) for x in w.fsr],
               "gyro": [round(x / 10, 1) for x in w[gyro_axis]], "gyro_axis": gyro_axis[:2],
               "ht": [round(x - wa, 4) for x in hw.t], "hacc": [round(float(x), 3) for x in amag],
               "lo": lo, "hi": hi, "v1": [0.35, 0.20], "v2": [0.75, 0.55],
               "ic": [round(x - wa, 4) for x in ic if wa <= x <= wb], "to": [round(x - wa, 4) for x in to if wa <= x <= wb]}
    except Exception as e:  # noqa: BLE001
        print("raw window skipped:", e)

    # context
    ctx = {}
    w = sdir / "context" / "weather.json"
    if w.exists():
        W = json.loads(w.read_text()).get("at_start") or {}
        ctx["weather"] = {"temp_c": W.get("temperature_2m"), "feels_c": W.get("apparent_temperature"),
                          "wind_kmh": W.get("wind_speed_10m"), "rain_mm": W.get("precipitation"), "humidity": W.get("relative_humidity_2m")}
    if T0 is not None and "speed_ms" in T0:
        ctx["pace_min_km"] = rnd(T0.pace_min_km.median(), 2)
        ctx["distance_km"] = rnd(T0.speed_ms.median() * S["run_window_s"][2] / 1000, 2)
    if T0 is not None and "hr" in T0:
        ctx["hr_bpm"] = rnd(T0.hr.median(), 0)
    if start_utc:
        day = dt.datetime.fromtimestamp(start_utc / 1000, dt.timezone.utc).date().isoformat()
        g = DATA_HOME / "data" / "google" / day
        if g.exists():
            try:
                sl = json.loads((g / "sleep.json").read_text())
                mins = [find_key(s, "minutesAsleep") for s in sl]
                mins = [m for m in mins if isinstance(m, (int, float))]
                if mins: ctx["sleep_h"] = rnd(max(mins) / 60, 1)
            except Exception: pass
            for f, key, names in [("daily-heart-rate-variability_28d.json", "hrv_ms", ["averageHeartRateVariabilityMilliseconds", "rmssd", "dailyRmssd", "value"]),
                                  ("daily-resting-heart-rate_28d.json", "rhr_bpm", ["beatsPerMinute", "restingHeartRate", "value"])]:
                try:
                    vals = numbers_named(json.loads((g / f).read_text()), names)
                    if vals:
                        ctx[key] = rnd(vals[-1][1], 0)
                        ctx[key + "_28d"] = rnd(np.mean([v for _, v in vals]), 0)
                except Exception: pass
    # system / data quality
    sysq = {"detector": "offline FSR v2 (0.75/0.55 rolling range)", "orientation_filter": F,
            "gaps": S.get("resampling"), "activity_counts": S.get("activity_counts")}
    sr = sdir / "sync_report.json"
    if sr.exists():
        R = json.loads(sr.read_text()).get("roles", {})
        sysq["sync"] = {r: v.get("beacons") for r, v in R.items() if v.get("beacons")}
    fs = sdir / "figs" / "figs_summary.json"
    if fs.exists():
        sysq["sync_fit"] = json.loads(fs.read_text()).get("sync")

    run = {"sid": sid, "start_utc": start_utc, "duration_s": rnd(S["run_window_s"][2], 0), "analysed_at": int(dt.datetime.now().timestamp() * 1000),
           "legs_present": sorted(tables), "headline": head, "legs": S.get("legs"), "series": series, "points": pts,
           "trend": {l: S["legs"][l].get("trend") for l in S.get("legs", {})}, "context": ctx, "system": sysq,
           "contact_detection": S.get("contact_detection"), "note": a.note,
           "strides": strides, "filters": FILTERS, "raw": raw, "filter_jitter": S.get("filters")}
    txt = json.dumps(run, default=lambda o: None, allow_nan=False)
    # RTDB keys may not contain . # $ [ ] /
    for bad in ["madgwick_b0.033", "madgwick_b0.1", "madgwick_b0.01", "compl_tau0.5"]:
        txt = txt.replace(bad, bad.replace(".", "_"))
    out = sdir / "run.json"
    out.write_text(txt)
    print(f"Wrote {out} ({len(txt) / 1024:.0f} KB)")
    print(json.dumps(head, indent=1))
    if a.push:
        fb = HERE.parent / "firebase"
        cmd = ["firebase", "database:set", f"/runs/{sid}", str(out), "--project", a.project, "-f"]
        print(" ".join(cmd))
        r = subprocess.run(cmd, cwd=fb, shell=sys.platform.startswith("win"))
        if r.returncode:
            print("Push failed: open the web app > Lab > Import run file, and pick run.json.")


if __name__ == "__main__":
    main()
