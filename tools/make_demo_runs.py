"""Demo runs for testing the dashboard: a REAL GPS trace (Strava GPX speed/elevation) drives GENERATED per-stride
gait data whose statistics are matched to measured run 1 (means, stride-to-stride jitter, slow drift, filter bias and
wander, detector misses). Every output carries `demo: true` / source = "demo (generated)"; the app shows a DEMO badge,
and keeps demo runs out of personal baselines. Not measurements: don't report gait results from them.

    py tools/make_demo_runs.py <bundle_dir_with_gps_csvs> tools/data/20261210-050240/run.json [out_dir]
"""
import csv, json, math, sys, zlib
from pathlib import Path
import numpy as np

src, run1p = Path(sys.argv[1]), Path(sys.argv[2]); out = Path(sys.argv[3] if len(sys.argv) > 3 else "data/demo"); out.mkdir(parents=True, exist_ok=True)
run1 = json.loads(run1p.read_text())
meta = json.loads((src / "README_emulation.json").read_text())

def pink(n, beta, rng):          # 1/f^beta noise, unit SD (stride intervals of healthy running: DFA alpha ~ (1+beta)/2)
    """Unit-SD 1/f^beta noise of length n. Stride intervals of healthy running have long-range
    correlation; beta ~0.5 gives a DFA alpha of about 0.75.
    """
    f = np.fft.rfftfreq(n); s = np.zeros_like(f); s[1:] = f[1:] ** (-beta / 2)
    x = np.fft.irfft(s * (rng.normal(size=len(f)) + 1j * rng.normal(size=len(f))), n); return (x - x.mean()) / x.std()
def ar1(n, tau, rng):            # slow wander, unit SD, correlation time tau strides
    """Unit-SD first-order autoregressive noise with correlation time tau (in strides): slow wander."""
    a = math.exp(-1 / tau); x = np.zeros(n); e = rng.normal(size=n) * math.sqrt(1 - a * a)
    for i in range(1, n): x[i] = a * x[i - 1] + e[i]
    return x
r2 = lambda v, d=2: None if v is None or not np.isfinite(v) else round(float(v), d)

# orientation filters vs the default (compl tau 2 s): bias, slow-wander SD, extra white noise; from run 1's measured spread
FILT_LAND = [(8.4, 19.0, 1.1), (7.3, 13.0, 0.8), (8.2, 15.0, 2.0), (6.4, 2.6, 0.0), (0, 0, 0), (3.9, 5.6, 0.9)]
FILT_DROP = [(-1.9, 1.5, 0.6), (0.2, 1.0, 0.0), (-0.1, 0.4, 0.2), (0.3, 1.0, 0.9), (0, 0, 0), (0.3, 0.6, 0.3)]

runs = {}
for g in meta["generated_files"]:
    rid = g["run_id"]; sid = "demo-" + rid.lower().replace("_", "-")
    rng = np.random.default_rng(zlib.crc32(sid.encode()))
    G = list(csv.DictReader(open(src / f"{rid}_gps_context_1hz.csv", newline="")))
    gt = np.array([float(x["time_into_run_s"]) for x in G]); v = np.array([float(x["gps_speed_mps"] or 0) for x in G])
    el = np.array([float(x["gps_elevation_m"] or 0) for x in G]); dist = np.array([float(x["gps_distance_cumulative_m"] or 0) for x in G])
    k = np.ones(9) / 9; vs = np.convolve(v, k, "same"); grade = np.gradient(np.convolve(el, np.ones(15) / 15, "same")) / np.maximum(vs, 0.5) * 100
    # state per second with hysteresis and 6 s minimum dwell: 0 stopped, 1 walk, 2 run
    st = np.zeros(len(vs), int); cur, dwell = 0, 0
    for i, s in enumerate(vs):
        want = 2 if s > (2.1 if cur < 2 else 1.8) else 1 if s > (0.8 if cur == 0 else 0.5) else 0
        if want != cur and dwell >= 6: cur, dwell = want, 0
        dwell += 1; st[i] = cur
    # walk strides through time, left foot contacts; right offset by half a stride
    t, rows = 0.0, []
    while t < gt[-1]:
        i = min(len(vs) - 1, int(t)); s = st[i]
        if s == 0: t += 1.0; continue
        km = dist[i] / 1000
        rows.append((t, s, vs[i], grade[i], km, ))
        base = (120000 / (168 + 7.5 * (vs[i] - 3.2) + 0.35 * grade[i] - 0.15 * km)) if s == 2 else (120000 / (106 + 9 * (vs[i] - 1.4)))
        t += base / 1000
    n = len(rows); T = np.array([r[0] for r in rows]); S = np.array([r[1] for r in rows]); V = np.array([r[2] for r in rows])
    GR = np.array([r[3] for r in rows]); KM = np.array([r[4] for r in rows])
    out_legs = {}
    shared = pink(n, 0.55, rng)                               # common neural drive: both legs share stride rhythm
    for leg in ("L", "R"):
        legn = rng.normal(size=n)
        isrun = S == 2
        cad0 = np.where(isrun, 168 + 7.5 * (V - 3.2) + 0.35 * GR - 0.15 * KM, 106 + 9 * (np.clip(V, 0.6, 2.2) - 1.4))
        stride = 120000 / cad0 + np.where(isrun, 19 * shared + 10 * legn, 30 * shared + 15 * legn)
        fatigue = np.clip(KM - 2.5, 0, None)
        stance = np.where(isrun, 205 - 38 * (V - 3.2) + 0.7 * fatigue + (3.5 if leg == "R" else 0) + 6 * ar1(n, 40, rng) + 7.5 * rng.normal(size=n),
                          0.6 * stride + 18 * rng.normal(size=n))
        land_true = np.where(isrun, 34.8 + 1.6 * (V - 3.2) + 0.09 * fatigue - (1.3 if leg == "R" else 0) + 3.6 * ar1(n, 120, rng) + 2.3 * rng.normal(size=n),
                             24 + 3 * rng.normal(size=n))
        drop_true = np.where(isrun, 4.8 + 0.12 * fatigue + (0.7 if leg == "R" else 0) + 0.9 * ar1(n, 150, rng) + 1.18 * rng.normal(size=n) + 0.15 * (V - 3.2),
                             3.0 + 0.8 * rng.normal(size=n))
        imufsr = 35 + 6.5 * rng.normal(size=n) + (2 if leg == "R" else 0)
        # detector realities: ~1.6 % strides lost to flash-write gaps, ~0.4 % missed contacts (stride doubles)
        keep = rng.random(n) > 0.016; dbl = rng.random(n) < 0.004
        stride = np.where(dbl, stride * 2, stride); stance = np.where(dbl & (rng.random(n) < .5), stance * 1.6, stance)
        tt = T + (stride / 2000 + rng.normal(0, 0.004, n) if leg == "R" else 0)
        lands, drops = [], []
        for (b, w, e), (bd, wd, ed) in zip(FILT_LAND, FILT_DROP):
            lands.append(land_true + b + (w * ar1(n, 300, rng) if w else 0) + (e * rng.normal(size=n) if e else 0))
            drops.append(drop_true + bd + (wd * ar1(n, 300, rng) if wd else 0) + (ed * rng.normal(size=n) if ed else 0))
        cad = 120000 / stride; duty = stance / stride
        pace = np.where(V > 1.2, 1000 / np.maximum(V, 0.1) / 60, np.nan)
        m = keep
        col = lambda a, d=2: [r2(x, d) for x in np.asarray(a)[m]]
        out_legs[leg] = {"t": col(tt), "act": [int(x) for x in isrun[m]], "stride": col(stride, 1), "stance": col(stance, 1), "duty": col(duty, 3),
                         "cad": col(cad, 1), "imufsr": col(imufsr, 1), "pace": col(pace, 3), "hr": [None] * int(m.sum()),
                         **{f"land{i}": col(lands[i]) for i in range(6)}, **{f"drop{i}": col(drops[i]) for i in range(6)}}
    # summaries (running strides, default filter)
    def leg_stats(L, key):
        """Statistics of one column over running strides for the demo run summary."""
        a = np.array([x for x, ac in zip(L[key], L["act"]) if ac and x is not None], float)
        return {"n": int(len(a)), "mean": r2(a.mean()), "sd": r2(a.std(ddof=1)), "cv_pct": r2(100 * a.std(ddof=1) / a.mean(), 1), "p5": r2(np.percentile(a, 5)), "p95": r2(np.percentile(a, 95))}
    legs = {l: {"stride_ms": leg_stats(L, "stride"), "stance_ms": leg_stats(L, "stance"), "cadence_spm": leg_stats(L, "cad"), "duty_factor": leg_stats(L, "duty"),
                "shank_icrel_deg_compl_tau2": leg_stats(L, "land4"), "pdrop_exc_deg_compl_tau2": leg_stats(L, "drop4")} for l, L in out_legs.items()}
    allrun = lambda key: np.array([x for L in out_legs.values() for x, ac in zip(L[key], L["act"]) if ac and x is not None], float)
    sym = lambda key: r2(200 * (legs["R"][key]["mean"] - legs["L"][key]["mean"]) / (legs["R"][key]["mean"] + legs["L"][key]["mean"]), 1)
    head = {"cadence_spm": r2(np.median(allrun("cad")), 1), "stride_ms": r2(np.median(allrun("stride")), 1), "stance_ms": r2(np.median(allrun("stance")), 1),
            "duty_factor": r2(np.median(allrun("duty")), 3), "landing_angle_deg": r2(np.median(allrun("land4")), 1), "pelvic_drop_deg": r2(np.median(allrun("drop4")), 1),
            "imu_fsr_ms": r2(np.median(allrun("imufsr")), 1), "strides": legs["L"]["stride_ms"]["n"],
            "symmetry_pct": {"stance_ms": sym("stance_ms"), "cadence_spm": sym("cadence_spm")}}
    dur = float(gt[-1]); tb = np.arange(0, dur, 30); series = {"t_min": [r2((b + 15) / 60) for b in tb]}; trend = {}
    from scipy.stats import mannwhitneyu
    for l, L in out_legs.items():
        a = np.array(L["act"]) == 1; tt = np.array(L["t"], float)[a]
        def arr_(k): return np.array([np.nan if x is None else x for x in L[k]], float)[a]
        def binned(k):
            """Median of a column in 30 s bins (None where a bin has fewer than 5 strides)."""
            x = arr_(k); return [r2(np.nanmedian(x[(tt >= b) & (tt < b + 30)]), 1) if ((tt >= b) & (tt < b + 30)).sum() >= 5 else None for b in tb]
        series[l] = {"cadence": binned("cad"), "stance": binned("stance"), "landing": binned("land4"), "pelvic_drop": binned("drop4")}
        trend[l] = {}; n5 = len(tt) // 5
        for k, key in (("land4", "shank_icrel_deg_compl_tau2"), ("drop4", "pdrop_exc_deg_compl_tau2"), ("stance", "stance_ms"), ("cad", "cadence_spm")):
            x = arr_(k); A, B = x[:n5], x[-n5:]
            trend[l][key] = {"slope_per_10min": r2(np.polyfit(tt / 600, x, 1)[0], 3), "first20_mean": r2(np.nanmean(A)), "last20_mean": r2(np.nanmean(B)),
                             "p_mannwhitney": r2(mannwhitneyu(A, B).pvalue, 4)}
    # raw panel: run 1's recorded 4 s window, time-scaled to this run's cadence
    R1 = run1["raw"]; f = run1["headline"]["cadence_spm"] / head["cadence_spm"]
    sc = lambda a: [r2(x * f, 4) for x in a]
    raw = {**R1, "t": sc(R1["t"]), "ht": sc(R1["ht"]), "ic": sc(R1["ic"]), "to": sc(R1.get("to") or []),
           "demo_note": "run 1's recorded signals, time-scaled to this run's cadence"}
    tot = sum(len(L["t"]) for L in out_legs.values())
    run = {"sid": sid, "demo": True, "demo_info": {"label": rid.replace("_", " "), "gps_source": "Strava GPX (real GPS speed and elevation)",
             "gait_source": "generated, matched to run 1's measured statistics", "seed": sid},
           "start_utc": None, "duration_s": dur, "analysed_at": None, "legs_present": ["L", "R"], "headline": head, "legs": legs, "series": series, "points": {}, "trend": trend,
           "context": {"distance_km": g["gps_distance_km"], "pace_min_km": r2(dur / 60 / g["gps_distance_km"], 3)},
           "system": {"activity_counts": {l: {"run": int(sum(L["act"])), "walk": len(L["act"]) - int(sum(L["act"]))} for l, L in out_legs.items()}},
           "contact_detection": {}, "note": "", "strides": out_legs, "filters": run1["filters"], "raw": raw, "filter_jitter": {}}
    (out / f"{sid}.json").write_text(json.dumps(run, separators=(",", ":"))); runs[sid] = run
    # per-stride CSV
    with open(out / f"{sid}_per_stride.csv", "w", newline="") as fh:
        w = csv.writer(fh); keys = ["stride", "stance", "duty", "cad", "imufsr", "pace", "land4", "drop4"]
        w.writerow(["source", "leg", "time_into_run_s", "running", "stride_ms", "stance_ms", "duty_factor", "cadence_spm", "imu_minus_fsr_ms", "gps_pace_min_km", "landing_angle_deg", "pelvic_drop_deg"])
        for l, L in out_legs.items():
            for i in range(len(L["t"])): w.writerow(["demo (generated)", l, L["t"][i], L["act"][i]] + [L[k][i] for k in keys])
    print(f"{sid}: {tot} strides, {dur/60:.1f} min, {g['gps_distance_km']} km, cadence {head['cadence_spm']}, stance {head['stance_ms']}, land {head['landing_angle_deg']}, drop {head['pelvic_drop_deg']}")
(out / "demo_runs.json").write_text(json.dumps(runs, separators=(",", ":")))
