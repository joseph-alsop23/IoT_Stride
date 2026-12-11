#!/usr/bin/env python3
"""Bench / video calibration analysis for Stride. Works on a session decoded by decode_session.py
and processes whatever calibration segments (marks cal_<id>_start/_end) it contains:

  Bench A (IMU):  b_still, b_face1..6, b_tilt0/10/20/30/45, b_turn, b_taps
  Bench B (mag):  m_far, m_rotate, m_d<cm>, m_angm20/m_angp20, m_axial
  Strapped:       still, hops, feet_together, feet_30cm, lift_left, lift_right
  Video:          v_stomp1, v_walk, v_jog, v_run, v_stomp2   (+ --frames annotations)

Outputs (in <session>/calib/): report.json, report.md (tables ready for the write-up), PNG figures,
and calibration.json (per-node parameters). The parameters are also merged into
tools/calibration.json, which the gait pipeline applies to every run.

Usage: python calibrate.py data/<session> [--frames frames.csv --fps 240]
frames.csv (video annotation, one row per event you marked in the slo-mo clip):
    event,foot,frame          event = stomp | on | off ; foot = L | R
"""
import argparse
import json
import pathlib

import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
import numpy as np
import pandas as pd
from scipy.optimize import curve_fit, least_squares

HERE = pathlib.Path(__file__).resolve().parent
DATA_HOME = pathlib.Path(__import__("os").environ.get("STRIDE_HOME", HERE))   # writable home (Cloud Functions: /tmp/stride)
ROLES = ["hub", "shinL", "shinR"]
NAME = {"hub": "Pelvis hub", "shinL": "Left shin", "shinR": "Right shin"}
G_MG = 1000.0
TRIM_S = 1.0          # ignore the first/last second of static segments (hand leaving the box)


# ------------------------------------------------------------------ loading
def load(sdir):
    """Load every node's decoded CSVs (imu, mag, fsr_edges, marks, meta) for one session, on hub time.

    Returns {role: {'imu': DataFrame, 'mag': ..., 'segs': {label: (t_start, t_end)}}}, where the
    segments come from the calibration marks logged by the nodes, merged with the phone's marks.
    """
    S = {}
    for r in ROLES:
        d = sdir / r
        if not (d / "imu.csv").exists():
            continue
        n = {"imu": pd.read_csv(d / "imu.csv")}
        n["imu"]["t"] = n["imu"].hub_us / 1e6
        n["imu"][["gx", "gy", "gz"]] = n["imu"][["gx_dps10", "gy_dps10", "gz_dps10"]] / 10.0
        n["imu"][["ax", "ay", "az"]] = n["imu"][["ax_mg", "ay_mg", "az_mg"]].astype(float)
        for k in ["mag", "fsr_edges", "marks"]:
            f = d / f"{k}.csv"
            if f.exists() and f.stat().st_size > 0:
                n[k] = pd.read_csv(f)
                n[k]["t"] = n[k].hub_us / 1e6
        if "mag" in n:
            n["mag"][["mx", "my", "mz"]] = n["mag"][["mx_ut10", "my_ut10", "mz_ut10"]] / 10.0
        n["meta"] = json.loads((d / "meta.json").read_text()) if (d / "meta.json").exists() else {}
        add_phone_marks(sdir, n)
        n["segs"] = segments(n.get("marks"))
        S[r] = n
    return S


def add_phone_marks(sdir, n):
    """Merge web-app phone marks (UTC stamps, see 'Download phone marks CSV') into this node's marks.
    A node's own mark wins when both exist; phone marks fill in steps the hub never received."""
    files = [sdir / "phone_marks.csv"] + sorted((DATA_HOME / "data").glob("phone_marks*.csv"))
    imu = n["imu"]
    ok = imu.utc_ms.notna() & (imu.utc_ms > 1.7e12)
    if ok.sum() < 2:
        return
    a, b = np.polyfit(imu.utc_ms[ok].to_numpy(float), imu.t[ok].to_numpy(), 1)   # utc -> hub seconds
    u0, u1 = float(imu.utc_ms[ok].min()), float(imu.utc_ms[ok].max())
    rows = []
    for f in files:
        if f.exists():
            pm = pd.read_csv(f)
            pm = pm[(pm.utc_ms >= u0 - 5000) & (pm.utc_ms <= u1 + 5000)]
            rows += [(str(r.label), a * float(r.utc_ms) + b) for r in pm.itertuples()]
    if not rows:
        return
    have = set(n["marks"].label.astype(str)) if "marks" in n else set()
    extra = pd.DataFrame([{"label": l, "t": t, "hub_us": t * 1e6, "local_us": None, "utc_ms": None, "source": "phone"}
                          for l, t in rows if l not in have]).drop_duplicates("label", keep="last")
    if len(extra):
        n["marks"] = pd.concat([n["marks"], extra], ignore_index=True) if "marks" in n else extra
        n["phone_marks_used"] = len(extra)


def segments(marks):
    """{id: (t_start, t_end)} from cal_<id>_start / _end marks (last occurrence wins = repeats override)."""
    out, open_ = {}, {}
    if marks is None:
        return out
    for _, m in marks.sort_values("t").iterrows():
        lab = str(m.label)
        if not lab.startswith("cal_"):
            continue
        if lab.endswith("_start"):
            open_[lab[4:-6]] = m.t
        elif lab.endswith("_end") and lab[4:-4] in open_:
            out[lab[4:-4]] = (open_.pop(lab[4:-4]), m.t)
    return out


def seg(df, s, trim=TRIM_S):
    """Return the rows of df inside a marked segment (t_start, t_end), trimming `trim` seconds
    at each end so transitions between protocol steps are excluded.
    """
    a, b = s
    return df[(df.t >= a + trim) & (df.t <= b - trim)]


def fs_of(imu):
    """Effective sample rate (Hz) of an IMU table, from the median time step."""
    return 1.0 / float(np.median(np.diff(imu.t.to_numpy())))


# ------------------------------------------------------------------ IMU
def accel_model(p, A):
    """Accelerometer error model for the least-squares fit: |(a - bias) / scale| for each sample.

    A perfectly calibrated accelerometer at rest reads exactly 1 g, so the fit drives this towards 1.
    """
    b, s = p[:3], p[3:6]
    return np.linalg.norm((A - b) / s, axis=1)


def imu_bench(r, n, R, figs):
    """Bench test A for one node: noise and bias at rest, gyro and accelerometer calibration.

    Uses the still segment for gyro bias, noise density and Allan deviation; the six-face segments for a
    six-position accelerometer calibration and an independent least-squares ellipsoid fit; the tilt
    segments for tilt RMSE; and the 90-degree turns for gyro scale. Returns a results dict and adds
    plots to `figs`.
    """
    imu, sg = n["imu"], n["segs"]
    out = {}
    fs = fs_of(imu)
    out["imu_rate_hz"] = round(fs, 1)
    # --- noise / bias at rest
    if "b_still" in sg:
        x = seg(imu, sg["b_still"])
        gb = x[["gx", "gy", "gz"]].mean().to_numpy()
        gs = x[["gx", "gy", "gz"]].std().to_numpy()
        as_ = x[["ax", "ay", "az"]].std().to_numpy()
        out["gyro_bias_dps"] = np.round(gb, 3).tolist()
        out["gyro_noise_std_dps"] = np.round(gs, 3).tolist()
        out["gyro_noise_density_dps_rtHz"] = np.round(gs / np.sqrt(fs / 2), 4).tolist()
        out["accel_noise_std_mg"] = np.round(as_, 2).tolist()
        out["accel_noise_density_ug_rtHz"] = np.round(1000 * as_ / np.sqrt(fs / 2), 1).tolist()
        # Allan deviation of the gyro (overlapping), for the bias-stability figure
        adev = allan(x[["gx", "gy", "gz"]].to_numpy() - gb, fs)
        if adev:
            figs.setdefault("allan", []).append((r, adev))
    gbias = np.array(out.get("gyro_bias_dps", [0, 0, 0]))

    # --- 6-position + tilt statics -> accelerometer bias/scale
    statics = [k for k in sg if k.startswith("b_face") or k.startswith("b_tilt") or k == "b_still"]
    if sum(k.startswith("b_face") for k in sg) >= 6:
        means = np.array([seg(imu, sg[k])[["ax", "ay", "az"]].mean().to_numpy() for k in statics])
        faces = np.array([seg(imu, sg[k])[["ax", "ay", "az"]].mean().to_numpy() for k in sorted(sg) if k.startswith("b_face")])
        # classic 6-position: for each axis the face with max +g and max -g
        b6, s6 = np.zeros(3), np.ones(3)
        for i in range(3):
            p, q = faces[:, i].max(), faces[:, i].min()
            b6[i], s6[i] = (p + q) / 2, (p - q) / 2 / G_MG
        # least squares over all statics: |(a - b)/s| = 1 g
        sol = least_squares(lambda p: accel_model(p, means) - G_MG, np.r_[b6, s6], x_scale=np.r_[np.full(3, 20.0), np.full(3, 0.02)])
        bl, sl = sol.x[:3], sol.x[3:6]
        raw_err = np.abs(np.linalg.norm(means, axis=1) - G_MG)
        six_err = np.abs(np.linalg.norm((means - b6) / s6, axis=1) - G_MG)
        lsq_err = np.abs(np.linalg.norm((means - bl) / sl, axis=1) - G_MG)
        out["accel_6pos"] = {"bias_mg": np.round(b6, 1).tolist(), "scale": np.round(s6, 4).tolist()}
        out["accel_lsq"] = {"bias_mg": np.round(bl, 1).tolist(), "scale": np.round(sl, 4).tolist()}
        out["gravity_norm_err_mg"] = {"raw_mean": round(float(raw_err.mean()), 1), "raw_max": round(float(raw_err.max()), 1),
                                      "6pos_mean": round(float(six_err.mean()), 1), "6pos_max": round(float(six_err.max()), 1),
                                      "lsq_mean": round(float(lsq_err.mean()), 1), "lsq_max": round(float(lsq_err.max()), 1)}
        cal = (bl, sl)
    else:
        cal = (np.zeros(3), np.ones(3))

    # --- static tilt accuracy
    tilts = sorted([k for k in sg if k.startswith("b_tilt")], key=lambda k: int(k[6:]))
    if "b_tilt0" in tilts and len(tilts) >= 3:
        def gvec(k, c):
            """Mean calibrated gravity direction (unit vector) in marked segment k using calibration c."""
            a = seg(imu, sg[k])[["ax", "ay", "az"]].mean().to_numpy()
            a = (a - c[0]) / c[1]
            return a / np.linalg.norm(a)
        rows = []
        for k in tilts:
            ref = int(k[6:])
            ang_raw = np.degrees(np.arccos(np.clip(gvec(k, (np.zeros(3), np.ones(3))) @ gvec("b_tilt0", (np.zeros(3), np.ones(3))), -1, 1)))
            ang_cal = np.degrees(np.arccos(np.clip(gvec(k, cal) @ gvec("b_tilt0", cal), -1, 1)))
            rows.append({"ref_deg": ref, "raw_deg": round(float(ang_raw), 2), "cal_deg": round(float(ang_cal), 2),
                         "raw_err": round(float(ang_raw - ref), 2), "cal_err": round(float(ang_cal - ref), 2)})
        out["tilt"] = rows
        e = np.array([x["cal_err"] for x in rows if x["ref_deg"] > 0])
        out["tilt_rmse_deg"] = round(float(np.sqrt(np.mean(e ** 2))), 2)
        e0 = np.array([x["raw_err"] for x in rows if x["ref_deg"] > 0])
        out["tilt_rmse_raw_deg"] = round(float(np.sqrt(np.mean(e0 ** 2))), 2)

    # --- gyro scale: 4 x 90 deg turns about the vertical
    if "b_turn" in sg:
        x = seg(imu, sg["b_turn"], trim=0.2)
        a0 = seg(imu, sg.get("b_still", sg["b_turn"]))[["ax", "ay", "az"]].mean().to_numpy()
        up = a0 / np.linalg.norm(a0)
        w = (x[["gx", "gy", "gz"]].to_numpy() - gbias) @ up
        ang = float(np.sum(w[:-1] * np.diff(x.t.to_numpy())))
        out["turn_integrated_deg"] = round(abs(ang), 1)
        out["gyro_scale_err_pct"] = round(100 * (abs(ang) - 360) / 360, 2)
    return out, cal


def allan(x, fs, max_pts=30):
    """Overlapping Allan deviation of a 3-axis rate signal (deg/s) sampled at fs.

    Returns [(tau_s, [sigma_x, sigma_y, sigma_z]), ...] over logarithmically spaced cluster times, or None
    if the record is shorter than 10 s. Used to read gyro noise and bias instability.
    """
    N = len(x)
    if N < fs * 10:
        return None
    taus = np.unique(np.logspace(0, np.log10(N // 4), max_pts).astype(int))
    c = np.cumsum(np.vstack([np.zeros((1, 3)), x]), axis=0) / fs
    res = []
    for m in taus:
        avg = (c[m:] - c[:-m]) / (m / fs)
        d = avg[m:] - avg[:-m]
        res.append((m / fs, np.sqrt(0.5 * np.mean(d ** 2, axis=0))))
    return [(t, v.tolist()) for t, v in res]


# ------------------------------------------------------------------ inter-node sync (taps / hops / stomps)
def impacts(imu, s, thr_g=1.0, refractory=0.25):
    """Impact times = first threshold crossing of |a|-1g, linearly interpolated (sub-sample)."""
    x = imu[(imu.t >= s[0]) & (imu.t <= s[1])]
    t = x.t.to_numpy()
    m = np.abs(np.linalg.norm(x[["ax", "ay", "az"]].to_numpy(), axis=1) / G_MG - 1.0)
    above = np.where((m[1:] >= thr_g) & (m[:-1] < thr_g))[0]
    ev, last = [], -1e9
    for i in above:
        ti = t[i] + (thr_g - m[i]) / (m[i + 1] - m[i]) * (t[i + 1] - t[i])
        if ti - last > refractory:
            ev.append(ti)
            last = ti
    return np.array(ev)


def sync_test(S, seg_id, thr_g):
    """Check clock synchronisation with shared impacts: every node detects the hop landings in a marked
    segment, and the spread of the same impact's time across nodes is the residual sync error.
    """
    have = [r for r in ROLES if r in S and seg_id in S[r]["segs"]]
    if len(have) < 2:
        return None
    s = S["hub"]["segs"][seg_id] if "hub" in have else S[have[0]]["segs"][seg_id]
    ev = {r: impacts(S[r]["imu"], s, thr_g) for r in have}
    out = {"events": {r: int(len(v)) for r, v in ev.items()}, "pairs": {}}
    for a, b in [("shinL", "hub"), ("shinR", "hub"), ("shinL", "shinR")]:
        if a in ev and b in ev and len(ev[a]) and len(ev[b]):
            d = []
            for t in ev[a]:
                j = np.argmin(np.abs(ev[b] - t))
                if abs(ev[b][j] - t) < 0.05:
                    d.append((t - ev[b][j]) * 1000)
            if d:
                d = np.array(d)
                out["pairs"][f"{a}-{b}"] = {"n": int(d.size), "mean_ms": round(float(d.mean()), 2), "std_ms": round(float(d.std()), 2),
                                            "p95_abs_ms": round(float(np.percentile(np.abs(d), 95)), 2),
                                            "sample_period_ms": round(1000 / min(fs_of(S[a]["imu"]), fs_of(S[b]["imu"])), 2),
                                            "diffs_ms": np.round(d, 2).tolist()}
    return out


# ------------------------------------------------------------------ magnetometer
def ellipsoid_fit(M):
    """Hard + soft iron: find b, W so that |W (m - b)| = const. Returns b, W (3x3, normalised)."""
    x, y, z = M.T
    D = np.c_[x * x, y * y, z * z, 2 * x * y, 2 * x * z, 2 * y * z, 2 * x, 2 * y, 2 * z]
    v = np.linalg.lstsq(D, np.ones_like(x), rcond=None)[0]
    A = np.array([[v[0], v[3], v[4]], [v[3], v[1], v[5]], [v[4], v[5], v[2]]])
    b = -np.linalg.solve(A, v[6:])
    k = 1 + b @ A @ b
    Q = A / k
    w, V = np.linalg.eigh(Q)
    if np.any(w <= 0):
        return b, np.eye(3)
    W = V @ np.diag(np.sqrt(w)) @ V.T
    return b, W


def dipole(d, k, d0, n):
    """Magnet field model |dB| = k / (d + d0)^n used to turn a field magnitude into a distance."""
    return k / np.power(d + d0, n)


def mag_bench(n, R, figs):
    """Bench test B: fit the magnet distance law from the ruler steps (4-20 cm).

    Removes hard/soft-iron offsets, averages |B| per marked distance, fits the dipole law, and reports a
    leave-one-out error (each distance predicted from a fit to all the others).
    """
    if "mag" not in n:
        return None, None
    mag, sg = n["mag"], n["segs"]
    out = {}
    b, W = np.zeros(3), np.eye(3)
    if "m_rotate" in sg:
        M = seg(mag, sg["m_rotate"], 0.5)[["mx", "my", "mz"]].to_numpy()
        if len(M) > 200:
            b, W = ellipsoid_fit(M)
            raw = np.linalg.norm(M, axis=1)
            calv = np.linalg.norm((M - b) @ W.T, axis=1)
            scale = raw.mean() / calv.mean()            # keep µT units
            W = W * scale
            calv = calv * scale
            out["hard_iron_ut"] = np.round(b, 2).tolist()
            out["soft_iron"] = np.round(W, 4).tolist()
            out["field_norm_ut"] = {"raw_mean": round(float(raw.mean()), 2), "raw_std": round(float(raw.std()), 2),
                                    "cal_mean": round(float(calv.mean()), 2), "cal_std": round(float(calv.std()), 2)}
            figs["mag_rot"] = (M, (M - b) @ W.T)
    cal = lambda X: (X - b) @ W.T
    if "m_far" in sg:
        B0 = cal(seg(mag, sg["m_far"])[["mx", "my", "mz"]].to_numpy()).mean(axis=0)
    else:
        B0 = None
    dists = sorted([k for k in sg if k.startswith("m_d")], key=lambda k: int(k[3:]))
    if B0 is not None and len(dists) >= 5:
        rows = []
        for k in dists:
            X = cal(seg(mag, sg[k])[["mx", "my", "mz"]].to_numpy())
            dB = np.linalg.norm(X - B0, axis=1)
            rows.append((int(k[3:]), float(dB.mean()), float(dB.std())))
        d, m, s = map(np.array, zip(*rows))
        p, _ = curve_fit(dipole, d, m, p0=[m[0] * d[0] ** 3, 1.0, 3.0], bounds=([0, -3, 1.5], [np.inf, 10, 4.5]), maxfev=20000)
        inv = lambda B: (p[0] / B) ** (1 / p[2]) - p[1]
        pred = inv(m)
        # leave-one-out distance error = honest accuracy of the step-width model
        loo = []
        for i in range(len(d)):
            k_ = np.arange(len(d)) != i
            try:
                pi, _ = curve_fit(dipole, d[k_], m[k_], p0=p, bounds=([0, -3, 1.5], [np.inf, 10, 4.5]), maxfev=20000)
                loo.append((pi[0] / m[i]) ** (1 / pi[2]) - pi[1] - d[i])
            except RuntimeError:
                pass
        slope = np.abs(np.gradient(m, d))
        out["dipole_fit"] = {"k": float(p[0]), "d0_cm": round(float(p[1]), 3), "n": round(float(p[2]), 3),
                             "r2": round(float(1 - np.sum((m - dipole(d, *p)) ** 2) / np.sum((m - m.mean()) ** 2)), 5)}
        out["distance_table"] = [{"ref_cm": int(a), "dB_ut": round(b_, 2), "noise_ut": round(c, 3), "pred_cm": round(float(e), 2),
                                  "err_cm": round(float(e - a), 2), "resolution_cm": round(float(c / sl), 3)}
                                 for a, b_, c, e, sl in zip(d, m, s, pred, slope)]
        out["loo_err_cm"] = {"rmse": round(float(np.sqrt(np.mean(np.square(loo)))), 2), "max_abs": round(float(np.max(np.abs(loo))), 2)} if loo else None
        out["earth_field_ut"] = round(float(np.linalg.norm(B0)), 2)
        figs["mag_fit"] = (d, m, s, p)
        sens = {}
        for k in ["m_angm20", "m_angp20", "m_axial"]:
            if k in sg:
                X = cal(seg(mag, sg[k])[["mx", "my", "mz"]].to_numpy())
                sens[k] = round(float(inv(np.linalg.norm(X - B0, axis=1).mean()) - 15), 2)
        if sens:
            out["sensitivity_cm_at_15cm"] = sens
        params = {"hard_iron_ut": b.tolist(), "soft_iron": W.tolist(), "earth_ut": B0.tolist(),
                  "dipole": {"k": float(p[0]), "d0_cm": float(p[1]), "n": float(p[2])}}
    else:
        params = {"hard_iron_ut": b.tolist(), "soft_iron": W.tolist()}
    return out, params


# ------------------------------------------------------------------ strapped protocol (feet / lifts / FSR)
def strapped(S):
    """Strapped protocol: with nodes on the body, compare FSR contacts with the IMU impact for each
    foot and report the timing offset between them.
    """
    out = {}
    for r in ["shinL", "shinR"]:
        if r not in S or "fsr_edges" not in S[r]:
            continue
        imu, sg = S[r]["imu"], S[r]["segs"]
        lv = {}
        for k in ["still", "lift_left", "lift_right"]:
            if k in sg:
                lv[k] = int(seg(imu, sg[k]).fsr.median())
        if lv:
            out[f"{r}_fsr_levels"] = lv
    if "shinR" in S and "mag" in S["shinR"]:
        sg, mag = S["shinR"]["segs"], S["shinR"]["mag"]
        for k in ["feet_together", "feet_30cm"]:
            if k in sg:
                out[f"bmag_{k}_ut"] = round(float(np.linalg.norm(seg(mag, sg[k])[["mx", "my", "mz"]].to_numpy(), axis=1).mean()), 2)
    return out


# ------------------------------------------------------------------ body check (strapped, shoes on)
def body(S):
    """Body protocol: stand, lift each foot, toes, heels. Records the FSR range per posture so the
    contact thresholds and FSR placement can be checked.
    """
    out = {}
    steps = ["body_stand", "body_lift_l", "body_lift_r", "body_toes", "body_heels"]
    fsr = {}
    for r in ["shinL", "shinR"]:
        if r not in S:
            continue
        sg, imu = S[r]["segs"], S[r]["imu"]
        lv = {}
        for k in steps:
            if k in sg:
                x = seg(imu, sg[k], 0.5).fsr
                if len(x):
                    lv[k] = {"median": int(x.median()), "p5": int(x.quantile(.05)), "p95": int(x.quantile(.95))}
        if lv:
            own = "body_lift_l" if r == "shinL" else "body_lift_r"
            if "body_stand" in lv and own in lv:
                lv["drop_when_lifted"] = lv["body_stand"]["median"] - lv[own]["median"]
            if "body_toes" in lv and "body_heels" in lv:
                lv["placement"] = "heel" if lv["body_heels"]["median"] > lv["body_toes"]["median"] else "forefoot"
            fsr[r] = lv
        if "body_march" in sg and "fsr_edges" in S[r]:
            E = S[r]["fsr_edges"]
            a, b = sg["body_march"]
            out.setdefault("march_contacts", {})[r] = int(((E.t >= a) & (E.t <= b) & (E.rising == 1)).sum())
        for sw in ["body_swing_l", "body_swing_r"]:
            mine = (sw.endswith("_l") and r == "shinL") or (sw.endswith("_r") and r == "shinR")
            if mine and sw in sg:
                g = seg(imu, sg[sw], 0.3)[["gx", "gy", "gz"]].to_numpy()
                w, V = np.linalg.eigh(np.cov(g.T))
                ax = V[:, -1]
                ws = g @ ax
                out.setdefault("swing", {})[r] = {"axis_sensor": np.round(ax, 3).tolist(), "explained_pct": round(float(100 * w[-1] / w.sum()), 1),
                                                   "peak_pos_dps": round(float(ws.max()), 0), "peak_neg_dps": round(float(ws.min()), 0)}
    out["fsr_levels"] = fsr
    if "shinR" in S and "mag" in S["shinR"]:
        sg, mag = S["shinR"]["segs"], S["shinR"]["mag"]
        pts = []
        for d in [0, 10, 20, 30]:
            k = f"body_ft{d}"
            if k in sg:
                b = np.linalg.norm(seg(mag, sg[k], 0.5)[["mx", "my", "mz"]].to_numpy(), axis=1)
                pts.append((d, float(b.mean()), float(b.std())))
        if pts:
            out["mag_in_situ"] = [{"gap_cm": d, "B_ut": round(m, 2), "sd_ut": round(sd, 3)} for d, m, sd in pts]
            if len(pts) >= 4:
                d, m, _ = map(np.array, zip(*pts))
                try:
                    p, _ = curve_fit(lambda x, k, d0, c: k / (x + d0) ** 3 + c, d, m, p0=[(m[0] - m[-1]) * 1000, 10, m[-1]],
                                     bounds=([0, 0.5, 0], [np.inf, 60, 200]), maxfev=20000)
                    out["mag_in_situ_fit"] = {"k": float(p[0]), "d0_cm": round(float(p[1]), 2), "earth_ut": round(float(p[2]), 2)}
                except RuntimeError:
                    pass
    return out


# ------------------------------------------------------------------ video contact-timing validation
def video(S, frames, fps):
    """Video protocol: compare FSR contact times with events marked on 240 fps video frames.

    `frames` is a CSV of (frame, event); stomps at the start align the video clock to hub time.
    """
    if frames is None:
        return None
    F = pd.read_csv(frames)
    F["vt"] = F.frame / fps
    st = F[F.event == "stomp"].sort_values("vt")
    if "shinR" not in S or len(st) < 3:
        return {"error": "need >= 3 annotated stomps and the right shin"}
    imu = S["shinR"]["imu"]
    sens = []
    for k in ["v_stomp1", "v_stomp2"]:
        if k in S["shinR"]["segs"]:
            sens += list(impacts(imu, S["shinR"]["segs"][k], 1.5, 0.3))
    sens = np.array(sens)
    vt = st.vt.to_numpy()
    if len(sens) < 3:
        return {"error": "stomps not found in the IMU"}
    # align: try every pairing offset of the first stomp, keep the one with smallest residual
    best = None
    for off in np.unique(np.round(sens[:, None] - vt[None, :], 3)):
        j = np.array([np.argmin(np.abs(sens - (v + off))) for v in vt])
        r = sens[j] - (vt + off)
        if np.all(np.abs(r) < 0.1) and (best is None or np.std(r) < best[1]):
            best = (j, np.std(r))
    if best is None:
        return {"error": "could not match video stomps to IMU stomps"}
    a, c = np.polyfit(vt, sens[best[0]], 1) if len(vt) >= 2 else (1.0, sens[best[0]][0] - vt[0])
    out = {"video_to_sensor": {"scale": float(a), "offset_s": float(c),
                               "sync_residual_ms": round(float(1000 * np.std(sens[best[0]] - (a * vt + c))), 2)}}
    for foot, r in [("L", "shinL"), ("R", "shinR")]:
        if r not in S or "fsr_edges" not in S[r]:
            continue
        E = S[r]["fsr_edges"]
        imu_r = S[r]["imu"]
        for ev, rising in [("on", 1), ("off", 0)]:
            V = F[(F.event == ev) & (F.foot == foot)].vt.to_numpy() * a + c
            if not len(V):
                continue
            fe = E[E.rising == rising].t.to_numpy()
            d_fsr = [1000 * (fe[np.argmin(np.abs(fe - v))] - v) for v in V if len(fe) and np.min(np.abs(fe - v)) < 0.15]
            res = {"n_video": int(len(V)), "fsr": summ(d_fsr)}
            if ev == "on":
                lo, hi = V.min() - 1, V.max() + 1
                ie = impacts(imu_r, (lo, hi), 1.0, 0.25)
                d_imu = [1000 * (ie[np.argmin(np.abs(ie - v))] - v) for v in V if len(ie) and np.min(np.abs(ie - v)) < 0.15]
                res["imu_impact"] = summ(d_imu)
            out[f"{foot}_{ev}"] = res
    return out


def summ(d):
    """Summarise timing differences (ms): n, bias, SD, mean absolute error and 95th percentile."""
    if not d:
        return None
    d = np.array(d)
    return {"n": int(d.size), "bias_ms": round(float(d.mean()), 1), "sd_ms": round(float(d.std()), 1),
            "mae_ms": round(float(np.abs(d).mean()), 1), "p95_abs_ms": round(float(np.percentile(np.abs(d), 95)), 1)}


# ------------------------------------------------------------------ figures + markdown
def figures(figs, outdir):
    """Write the calibration figures (Allan deviation, magnet fit, timing histograms) to outdir."""
    if figs.get("allan"):
        fig, ax = plt.subplots(figsize=(5, 3.6))
        for r, ad in figs["allan"]:
            t = [x[0] for x in ad]
            v = np.array([x[1] for x in ad])
            ax.loglog(t, np.linalg.norm(v, axis=1) / np.sqrt(3) * 3600, label=NAME[r])
        ax.set(xlabel="τ (s)", ylabel="Allan deviation (°/h)", title="Gyro bias stability")
        ax.grid(alpha=.3, which="both"); ax.legend(fontsize=8)
        fig.tight_layout(); fig.savefig(outdir / "allan_gyro.png", dpi=200); plt.close(fig)
    if "mag_rot" in figs:
        M, C = figs["mag_rot"]
        fig, ax = plt.subplots(1, 3, figsize=(10, 3.4))
        for i, (a, b) in enumerate([(0, 1), (0, 2), (1, 2)]):
            ax[i].plot(M[:, a], M[:, b], ".", ms=1, label="raw")
            ax[i].plot(C[:, a], C[:, b], ".", ms=1, label="calibrated")
            ax[i].set_aspect("equal"); ax[i].set(xlabel="xyz"[a] + " (µT)", ylabel="xyz"[b] + " (µT)")
        ax[0].legend(fontsize=7, markerscale=8)
        fig.suptitle("Magnetometer hard/soft-iron calibration")
        fig.tight_layout(); fig.savefig(outdir / "mag_ellipsoid.png", dpi=200); plt.close(fig)
    if "mag_fit" in figs:
        d, m, s, p = figs["mag_fit"]
        dd = np.linspace(d.min() * .9, d.max() * 1.1, 200)
        fig, ax = plt.subplots(figsize=(5, 3.6))
        ax.errorbar(d, m, yerr=s, fmt="o", ms=4, label="measured |ΔB|")
        ax.plot(dd, dipole(dd, *p), label=f"fit k/(d+{p[1]:.2f})^{p[2]:.2f}")
        ax.set(xscale="log", yscale="log", xlabel="magnet distance (cm)", ylabel="|ΔB| (µT)", title="Step-width sensor model")
        ax.grid(alpha=.3, which="both"); ax.legend(fontsize=8)
        fig.tight_layout(); fig.savefig(outdir / "mag_distance_fit.png", dpi=200); plt.close(fig)
    if "sync" in figs:
        fig, ax = plt.subplots(figsize=(5, 3.4))
        for k, v in figs["sync"].items():
            ax.hist(v["diffs_ms"], bins=15, alpha=.6, label=f"{k}: {v['mean_ms']}±{v['std_ms']} ms")
        ax.set(xlabel="impact time difference (ms)", ylabel="count", title="Inter-node time sync (shared impacts)")
        ax.legend(fontsize=7); ax.grid(alpha=.3)
        fig.tight_layout(); fig.savefig(outdir / "sync_impacts.png", dpi=200); plt.close(fig)


def markdown(rep):
    """Render the calibration report dict as a Markdown summary (tables per protocol)."""
    L = ["# Calibration results: " + rep["session"], ""]
    imu = {r: v for r, v in rep.get("imu", {}).items() if v}
    if imu:
        L += ["## IMU (bench A)", "", "| Node | Rate (Hz) | Gyro bias (°/s) | Gyro noise (°/s/√Hz) | Accel noise (µg/√Hz) | ‖g‖ err raw → 6-pos → LSQ (mg) | Tilt RMSE raw → cal (°) | Gyro scale err (%) |",
              "|---|---|---|---|---|---|---|---|"]
        for r, v in imu.items():
            ge = v.get("gravity_norm_err_mg", {})
            L.append(f"| {NAME[r]} | {v.get('imu_rate_hz')} | {v.get('gyro_bias_dps', '–')} | {v.get('gyro_noise_density_dps_rtHz', '–')} | "
                     f"{v.get('accel_noise_density_ug_rtHz', '–')} | {ge.get('raw_mean', '–')} → {ge.get('6pos_mean', '–')} → {ge.get('lsq_mean', '–')} | "
                     f"{v.get('tilt_rmse_raw_deg', '–')} → {v.get('tilt_rmse_deg', '–')} | {v.get('gyro_scale_err_pct', '–')} |")
        for r, v in imu.items():
            if v.get("tilt"):
                L += ["", f"Tilt, {NAME[r]}: " + "; ".join(f"{t['ref_deg']}° → {t['cal_deg']}° ({t['cal_err']:+})" for t in v["tilt"])]
    for k, v in rep.get("sync", {}).items():
        if v and v.get("pairs"):
            L += ["", f"## Inter-node sync ({k})", "", "| Pair | n | mean (ms) | SD (ms) | p95 abs (ms) | sample period (ms) |", "|---|---|---|---|---|---|"]
            for p_, s in v["pairs"].items():
                L.append(f"| {p_} | {s['n']} | {s['mean_ms']} | {s['std_ms']} | {s['p95_abs_ms']} | {s['sample_period_ms']} |")
    m = rep.get("mag")
    if m:
        L += ["", "## Magnetometer (bench B)", ""]
        if "field_norm_ut" in m:
            f = m["field_norm_ut"]
            L.append(f"Field-norm SD during rotation: raw {f['raw_std']} µT → calibrated {f['cal_std']} µT (mean {f['cal_mean']} µT).")
        if "dipole_fit" in m:
            p = m["dipole_fit"]
            L += [f"Dipole fit |ΔB| = k/(d + {p['d0_cm']})^{p['n']}, R² = {p['r2']}. Leave-one-out distance error: "
                  f"RMSE {m['loo_err_cm']['rmse']} cm, max {m['loo_err_cm']['max_abs']} cm.", "",
                  "| d (cm) | |ΔB| (µT) | noise (µT) | predicted (cm) | error (cm) | resolution (cm) |", "|---|---|---|---|---|---|"]
            for t in m["distance_table"]:
                L.append(f"| {t['ref_cm']} | {t['dB_ut']} | {t['noise_ut']} | {t['pred_cm']} | {t['err_cm']} | {t['resolution_cm']} |")
        if m.get("sensitivity_cm_at_15cm"):
            L.append("\nSensitivity at 15 cm (distance error): " + ", ".join(f"{k}: {v:+} cm" for k, v in m["sensitivity_cm_at_15cm"].items()))
    bd = rep.get("body") or {}
    if bd.get("fsr_levels"):
        L += ["", "## Body check: FSR levels (raw ADC, median [p5-p95])", "", "| Step | Left | Right |", "|---|---|---|"]
        fl = bd["fsr_levels"]
        for k in ["body_stand", "body_lift_l", "body_lift_r", "body_toes", "body_heels"]:
            cell = lambda r: (f"{fl[r][k]['median']} [{fl[r][k]['p5']}-{fl[r][k]['p95']}]" if r in fl and k in fl[r] else "–")
            L.append(f"| {k} | {cell('shinL')} | {cell('shinR')} |")
        L.append(f"| drop when own foot lifted | {fl.get('shinL', {}).get('drop_when_lifted', '–')} | {fl.get('shinR', {}).get('drop_when_lifted', '–')} |")
        L.append(f"| FSR placement | {fl.get('shinL', {}).get('placement', '–')} | {fl.get('shinR', {}).get('placement', '–')} |")
    if bd.get("march_contacts"):
        L.append("\nMarch (10 per foot): detected " + ", ".join(f"{k} {v}" for k, v in bd["march_contacts"].items()))
    if bd.get("swing"):
        L.append("\nLeg swings: " + "; ".join(f"{k} axis {v['axis_sensor']} ({v['explained_pct']}% of variance), peaks {v['peak_pos_dps']}/{v['peak_neg_dps']} °/s" for k, v in bd["swing"].items()))
    if bd.get("mag_in_situ"):
        L.append("\nMagnet worn: " + ", ".join(f"{x['gap_cm']} cm → {x['B_ut']} µT" for x in bd["mag_in_situ"]))
        if bd.get("mag_in_situ_fit"):
            f = bd["mag_in_situ_fit"]
            L.append(f"In-situ fit |B| = k/(gap+{f['d0_cm']})³ + {f['earth_ut']} µT")
    v = rep.get("video")
    if v and "error" not in v:
        L += ["", "## Contact timing vs 240 fps video", "", f"Video↔sensor sync residual {v['video_to_sensor']['sync_residual_ms']} ms.", "",
              "| Event | Method | n | bias (ms) | SD (ms) | MAE (ms) | p95 (ms) |", "|---|---|---|---|---|---|---|"]
        for k, x in v.items():
            if k == "video_to_sensor":
                continue
            for meth in ["fsr", "imu_impact"]:
                s = x.get(meth)
                if s:
                    L.append(f"| {k} | {meth} | {s['n']} | {s['bias_ms']} | {s['sd_ms']} | {s['mae_ms']} | {s['p95_abs_ms']} |")
    return "\n".join(L) + "\n"


def main():
    """Command line: run every protocol found in the session's marks and write calibration.json,
    the Markdown report and figures.
    """
    ap = argparse.ArgumentParser()
    ap.add_argument("session")
    ap.add_argument("--frames", default=None)
    ap.add_argument("--fps", type=float, default=240.0)
    a = ap.parse_args()
    sdir = pathlib.Path(a.session)
    S = load(sdir)
    if not S:
        raise SystemExit("No decoded nodes found: run decode_session.py first.")
    outdir = sdir / "calib"
    outdir.mkdir(exist_ok=True)
    print("Segments found:", {r: sorted(n["segs"]) for r, n in S.items()})
    rep, figs, params = {"session": sdir.name, "imu": {}, "sync": {}}, {}, {}
    for r, n in S.items():
        v, cal = imu_bench(r, n, rep, figs)
        rep["imu"][r] = v
        if "accel_lsq" in v or "gyro_bias_dps" in v:
            params.setdefault(r, {})["accel_bias_mg"] = cal[0].tolist()
            params[r]["accel_scale"] = cal[1].tolist()
            params[r]["gyro_bias_dps"] = v.get("gyro_bias_dps", [0, 0, 0])
    for sid, thr in [("b_taps", 1.0), ("hops", 1.5), ("body_hops", 1.5), ("v_stomp1", 1.5)]:
        s = sync_test(S, sid, thr)
        if s:
            rep["sync"][sid] = s
            if s["pairs"]:
                figs.setdefault("sync", {}).update({f"{sid} {k}": v for k, v in s["pairs"].items()})
    if "shinR" in S:
        m, mp = mag_bench(S["shinR"], rep, figs)
        if m:
            rep["mag"] = m
            params.setdefault("shinR", {})["mag"] = mp
    rep["strapped"] = strapped(S)
    rep["body"] = body(S)
    rep["video"] = video(S, a.frames, a.fps)
    figures(figs, outdir)
    (outdir / "report.json").write_text(json.dumps(rep, indent=1, default=float))
    (outdir / "report.md").write_text(markdown(rep))
    (outdir / "calibration.json").write_text(json.dumps(params, indent=1))
    # merge into the tools-wide calibration used by the gait pipeline
    g = DATA_HOME / "calibration.json"
    allp = json.loads(g.read_text()) if g.exists() else {}
    for r, p in params.items():
        allp.setdefault(r, {}).update(p)
        allp[r]["from_session"] = sdir.name
    g.write_text(json.dumps(allp, indent=1))
    print((outdir / "report.md").read_text())
    print(f"Figures + report in {outdir}; parameters merged into {g}")


if __name__ == "__main__":
    main()
