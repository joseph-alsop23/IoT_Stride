#!/usr/bin/env python3
"""Stride gait pipeline: decoded session -> per-stride metrics, per-run summary, figures.

Per leg, per stride:  initial contact (FSR), stance/swing/stride time, cadence, shank angle at initial
contact (overstride proxy), contralateral pelvic drop during that leg's stance, IMU-vs-FSR contact
offset. Per step: ankle-passing distance from the magnet (step-width / crossover proxy).
Context: pace, gradient, heart rate from the Google Health TCX; weather / sleep / HRV from context/.

Orientation: 6-axis Madgwick and a 3-D complementary (Mahony-type) filter run side by side; the filter
comparison table goes into the report. Angles use only tilt (yaw-free), so 6-axis is sufficient.

Usage: python gait.py data/<session> [--cal tools/calibration.json] [--filters all|default]
Mounting convention: hub on the sacrum; shins on the outer side of each shin; all flat, USB up.
Axes are found from the data (standing still pose + run dynamics), not assumed per board.
"""
import argparse
import json
import math
import pathlib
import xml.etree.ElementTree as ET

import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
import numpy as np
import pandas as pd
from scipy.signal import butter, filtfilt

import calibrate as C

HERE = pathlib.Path(__file__).resolve().parent
DATA_HOME = pathlib.Path(__import__("os").environ.get("STRIDE_HOME", HERE))   # writable home (Cloud Functions: /tmp/stride)
LEGS = {"L": "shinL", "R": "shinR"}


# ------------------------------------------------------------------ orientation filters (scalar loops, fast enough)
def q_from_gravity(a):
    """Quaternion (w,x,y,z) rotating sensor->world so that the measured up-vector maps to +z."""
    a = a / np.linalg.norm(a)
    z = np.array([0.0, 0.0, 1.0])
    v = np.cross(a, z)
    c = float(a @ z)
    if np.linalg.norm(v) < 1e-9:
        return np.array([1.0, 0, 0, 0]) if c > 0 else np.array([0.0, 1, 0, 0])
    q = np.r_[1 + c, v]
    return q / np.linalg.norm(q)


def madgwick(acc, gyr, dt, beta, q0):
    """acc in g, gyr in rad/s, sensor->world quaternion per sample."""
    N = len(acc)
    out = np.empty((N, 4))
    q0_, q1, q2, q3 = map(float, q0)
    for i in range(N):
        gx, gy, gz = gyr[i]
        ax, ay, az = acc[i]
        qd0 = 0.5 * (-q1 * gx - q2 * gy - q3 * gz)
        qd1 = 0.5 * (q0_ * gx + q2 * gz - q3 * gy)
        qd2 = 0.5 * (q0_ * gy - q1 * gz + q3 * gx)
        qd3 = 0.5 * (q0_ * gz + q1 * gy - q2 * gx)
        n = math.sqrt(ax * ax + ay * ay + az * az)
        if n > 1e-6:
            ax, ay, az = ax / n, ay / n, az / n
            f1 = 2 * (q1 * q3 - q0_ * q2) - ax
            f2 = 2 * (q0_ * q1 + q2 * q3) - ay
            f3 = 2 * (0.5 - q1 * q1 - q2 * q2) - az
            s0 = -2 * q2 * f1 + 2 * q1 * f2
            s1 = 2 * q3 * f1 + 2 * q0_ * f2 - 4 * q1 * f3
            s2 = -2 * q0_ * f1 + 2 * q3 * f2 - 4 * q2 * f3
            s3 = 2 * q1 * f1 + 2 * q2 * f2
            sn = math.sqrt(s0 * s0 + s1 * s1 + s2 * s2 + s3 * s3)
            if sn > 1e-12:
                qd0 -= beta * s0 / sn
                qd1 -= beta * s1 / sn
                qd2 -= beta * s2 / sn
                qd3 -= beta * s3 / sn
        d = dt[i]
        q0_ += qd0 * d
        q1 += qd1 * d
        q2 += qd2 * d
        q3 += qd3 * d
        n = math.sqrt(q0_ * q0_ + q1 * q1 + q2 * q2 + q3 * q3)
        q0_, q1, q2, q3 = q0_ / n, q1 / n, q2 / n, q3 / n
        out[i] = (q0_, q1, q2, q3)
    return out


def complementary(acc, gyr, dt, tau, q0):
    """3-D complementary (Mahony, proportional only): gyro integration + accel tilt correction, time constant tau."""
    kp = 1.0 / tau
    N = len(acc)
    out = np.empty((N, 4))
    q0_, q1, q2, q3 = map(float, q0)
    for i in range(N):
        gx, gy, gz = gyr[i]
        ax, ay, az = acc[i]
        n = math.sqrt(ax * ax + ay * ay + az * az)
        if n > 1e-6:
            ax, ay, az = ax / n, ay / n, az / n
            # estimated up-vector in sensor frame = R^T z
            vx = 2 * (q1 * q3 - q0_ * q2)
            vy = 2 * (q0_ * q1 + q2 * q3)
            vz = q0_ * q0_ - q1 * q1 - q2 * q2 + q3 * q3
            gx += kp * (ay * vz - az * vy)
            gy += kp * (az * vx - ax * vz)
            gz += kp * (ax * vy - ay * vx)
        d = 0.5 * dt[i]
        a0, a1, a2, a3 = q0_, q1, q2, q3
        q0_ += (-a1 * gx - a2 * gy - a3 * gz) * d
        q1 += (a0 * gx + a2 * gz - a3 * gy) * d
        q2 += (a0 * gy - a1 * gz + a3 * gx) * d
        q3 += (a0 * gz + a1 * gy - a2 * gx) * d
        n = math.sqrt(q0_ * q0_ + q1 * q1 + q2 * q2 + q3 * q3)
        q0_, q1, q2, q3 = q0_ / n, q1 / n, q2 / n, q3 / n
        out[i] = (q0_, q1, q2, q3)
    return out


def rotate(q, v):
    """Rotate sensor-frame vector v (3,) by each quaternion in q (N,4) -> world (N,3)."""
    w, x, y, z = q.T
    vx, vy, vz = v
    tx = 2 * (y * vz - z * vy)
    ty = 2 * (z * vx - x * vz)
    tz = 2 * (x * vy - y * vx)
    return np.c_[vx + w * tx + y * tz - z * ty, vy + w * ty + z * tx - x * tz, vz + w * tz + x * ty - y * tx]


FILTERS = {
    "madgwick_b0.033": ("m", 0.033), "madgwick_b0.1": ("m", 0.1), "madgwick_b0.01": ("m", 0.01),
    "compl_tau0.5": ("c", 0.5), "compl_tau2": ("c", 2.0), "compl_tau5": ("c", 5.0),
}
DEFAULT_FILTER = "compl_tau2"


def run_filter(name, acc_g, gyr_rad, dt, q0):
    """Run one named orientation filter (Madgwick or complementary) over a whole recording."""
    kind, p = FILTERS[name]
    return madgwick(acc_g, gyr_rad, dt, p, q0) if kind == "m" else complementary(acc_g, gyr_rad, dt, p, q0)


# ------------------------------------------------------------------ helpers
def apply_cal(imu, p):
    """Apply a node's calibration (accelerometer bias and scale, gyro bias) to raw IMU columns.
    Returns (accel in g, gyro in deg/s) as numpy arrays.
    """
    a = imu[["ax", "ay", "az"]].to_numpy(float)
    g = imu[["gx", "gy", "gz"]].to_numpy(float)
    if p:
        a = (a - np.array(p.get("accel_bias_mg", [0, 0, 0]))) / np.array(p.get("accel_scale", [1, 1, 1]))
        g = g - np.array(p.get("gyro_bias_dps", [0, 0, 0]))
    return a / 1000.0, g


def quiet_window(t, g, t_end, win=3.0):
    """Most still 3 s before t_end (fallback when no 'still' calibration mark)."""
    m = t < t_end
    if m.sum() < 10:
        m = np.ones_like(t, bool)
    tt, gg = t[m], np.linalg.norm(g[m], axis=1)
    best, bs = None, np.inf
    step = max(1, int(len(tt) / 400))
    for i in range(0, len(tt), step):
        j = np.searchsorted(tt, tt[i] + win)
        if j >= len(tt):
            break
        s = gg[i:j].std() + gg[i:j].mean()
        if s < bs:
            bs, best = s, (tt[i], tt[j])
    return best


def bandpass(x, fs, lo, hi, order=2):
    """Zero-phase Butterworth band-pass filter (filtfilt, so no time shift is introduced)."""
    b, a = butter(order, [lo / (fs / 2), hi / (fs / 2)], "band")
    return filtfilt(b, a, x, axis=0)


def interp(t, tq, y):
    """Linear interpolation of y(t) at query times tq."""
    return np.interp(tq, t, y)


def utc_map(imu):
    """Linear map from node time to UTC milliseconds, fitted from the rows that carry a UTC stamp.
    Returns a function t -> utc_ms, or None if the session has no UTC reference.
    """
    m = imu.utc_ms.notna()
    if m.sum() < 2:
        return None
    a, b = np.polyfit(imu.t[m].to_numpy(), imu.utc_ms[m].to_numpy(float), 1)
    return lambda t: a * np.asarray(t) + b


# ------------------------------------------------------------------ contacts from the raw FSR column (offline, v2)
def contacts_from_raw(t, fsr, fs, on_frac=0.75, off_frac=0.55, win_s=5.0, min_ms=15):
    """Hysteresis detector on the FSR value logged with every IMU sample. Thresholds follow a rolling
    5th-95th percentile band, so they work for an unloaded FSR (0 in swing) and a preloaded one that
    saturates in stance and creeps up during swing. Crossing times are linearly interpolated."""
    x = pd.Series(np.asarray(fsr, float))
    w = max(int(win_s * fs), 10)
    lo = x.rolling(w, center=True, min_periods=w // 4).quantile(0.05).bfill().ffill().to_numpy()
    hi = x.rolling(w, center=True, min_periods=w // 4).quantile(0.95).bfill().ffill().to_numpy()
    rng = hi - lo
    on, off = lo + on_frac * rng, lo + off_frac * rng
    v = x.to_numpy()
    valid = rng > 300
    ic, to = [], []
    contact, cand, cand_t = False, 0, 0.0
    need = max(1, int(min_ms / 1000 * fs))
    for i in range(1, len(v)):
        if not valid[i]:
            cand = 0
            continue
        want = v[i] > (off[i] if contact else on[i])
        if want != contact:
            if cand == 0:
                th = on[i] if want else off[i]
                d = v[i] - v[i - 1]
                frac = (th - v[i - 1]) / d if d != 0 else 0.0
                cand_t = t[i - 1] + min(max(frac, 0.0), 1.0) * (t[i] - t[i - 1])
            cand += 1
            if cand >= need:
                contact = want
                (ic if want else to).append(cand_t)
                cand = 0
        else:
            cand = 0
    return np.array(ic), np.array(to)


def stance_stats(ic, to):
    """Median stance time, stride time, duty factor and stride CV from contact (ic) and toe-off (to)
    times, using only strides between 0.4 and 2 s.
    """
    st, sd = [], []
    for k in range(len(ic) - 1):
        tt = to[(to > ic[k]) & (to < ic[k + 1])]
        if len(tt) and 0.4 < ic[k + 1] - ic[k] < 2.0:
            st.append(1000 * (tt[0] - ic[k])); sd.append(1000 * (ic[k + 1] - ic[k]))
    st, sd = np.array(st), np.array(sd)
    if not len(st):
        return None
    return {"n": int(len(st)), "stance_ms": round(float(np.median(st)), 1), "stride_ms": round(float(np.median(sd)), 1),
            "duty_factor": round(float(np.median(st / sd)), 3), "stride_cv_pct": round(float(100 * sd.std() / sd.mean()), 1)}


# ------------------------------------------------------------------ TCX context
def load_tcx(path):
    """Read a Google Health / Garmin TCX file into a DataFrame of UTC time, distance, altitude, heart
    rate, speed (10 s centred difference) and gradient. Returns None if the file does not exist.
    """
    if not path.exists():
        return None
    ns = {"t": "http://www.garmin.com/xmlschemas/TrainingCenterDatabase/v2"}
    root = ET.parse(path).getroot()
    rows = []
    for tp in root.iter("{%s}Trackpoint" % ns["t"]):
        def f(tag):
            """Float value of a TCX child element, or NaN if it is missing."""
            e = tp.find("t:" + tag, ns)
            return float(e.text) if e is not None and e.text else np.nan
        tm = tp.find("t:Time", ns)
        hr = tp.find("t:HeartRateBpm/t:Value", ns)
        rows.append({"utc_ms": pd.Timestamp(tm.text).value / 1e6, "dist_m": f("DistanceMeters"), "alt_m": f("AltitudeMeters"),
                     "hr": float(hr.text) if hr is not None else np.nan})
    if not rows:
        return None
    d = pd.DataFrame(rows).sort_values("utc_ms").drop_duplicates("utc_ms")
    d["dist_m"] = d.dist_m.interpolate()
    ts = (d.utc_ms - d.utc_ms.iloc[0]) / 1000
    # speed: distance difference over a centred 10 s window; gradient over ~30 m of distance
    dd = d.dist_m.to_numpy()
    sp, gr = np.full(len(d), np.nan), np.full(len(d), np.nan)
    tt = ts.to_numpy()
    alt = d.alt_m.interpolate().to_numpy()
    for i in range(len(d)):
        j0, j1 = np.searchsorted(tt, tt[i] - 5), np.searchsorted(tt, tt[i] + 5) - 1
        if j1 > j0 and tt[j1] > tt[j0]:
            sp[i] = (dd[j1] - dd[j0]) / (tt[j1] - tt[j0])
        k0, k1 = np.searchsorted(dd, dd[i] - 15), np.searchsorted(dd, dd[i] + 15) - 1
        if k1 > k0 and dd[k1] - dd[k0] > 10:
            gr[i] = 100 * (alt[k1] - alt[k0]) / (dd[k1] - dd[k0])
    d["speed_ms"], d["grade_pct"] = sp, gr
    return d


# ------------------------------------------------------------------ main pipeline
def main():
    """Analyse one session: contacts, stride classification, orientation with every filter, landing
    angle, pelvic drop, step width and trends. Writes per-stride CSVs per leg, gait_summary.json,
    a Markdown summary and plots to <session>/gait/.
    """
    ap = argparse.ArgumentParser()
    ap.add_argument("session")
    ap.add_argument("--cal", default=str(DATA_HOME / "calibration.json"))
    ap.add_argument("--filters", default="all", choices=["all", "default"])
    ap.add_argument("--contacts", default="raw", choices=["raw", "firmware"], help="raw = offline v2 detector on the 208 Hz FSR column")
    a = ap.parse_args()
    sdir = pathlib.Path(a.session)
    out = sdir / "gait"
    out.mkdir(exist_ok=True)
    cal = json.loads(pathlib.Path(a.cal).read_text()) if pathlib.Path(a.cal).exists() else {}
    S = C.load(sdir)
    # drop a node whose log is far shorter than the others (e.g. its flash filled up during the run)
    dur = {r: float(n["imu"].t.iloc[-1] - n["imu"].t.iloc[0]) for r, n in S.items() if "imu" in n and len(n["imu"])}
    longest = max(dur.values()) if dur else 0
    for r in [r for r, d in dur.items() if d < 0.5 * longest]:
        print(f"Ignoring {r}: only {dur[r]:.0f} s of data vs {longest:.0f} s (flash full or node restarted)")
        S.pop(r)
    need = [r for r in ["hub", "shinL", "shinR"] if r not in S]
    if need:
        print("Missing nodes:", need, "(continuing with what's there)")
    summary = {"session": sdir.name, "calibration_used": {r: cal.get(r, {}).get("from_session") for r in S}}
    filt_names = list(FILTERS) if a.filters == "all" else [DEFAULT_FILTER]

    # run window from the hub's marks (run_start) to the end of data
    marks = S.get("hub", next(iter(S.values()))).get("marks")
    t_run0 = None
    if marks is not None:
        rs = marks[marks.label == "run_start"]
        if len(rs):
            t_run0 = float(rs.t.min())          # earliest: the phone stamp if the hub only got the command later
    t_end = min(float(n["imu"].t.iloc[-1]) for n in S.values())
    if t_run0 is None:
        t_run0 = max(float(n["imu"].t.iloc[0]) for n in S.values())
    summary["run_window_s"] = [round(t_run0, 2), round(t_end, 2), round(t_end - t_run0, 1)]
    umap = utc_map(S[next(iter(S))]["imu"])

    # ---------------- per-node orientation
    node = {}
    for r, n in S.items():
        imu = n["imu"]
        acc, gyr = apply_cal(imu, cal.get(r))
        t = imu.t.to_numpy()
        # flash-erase stalls leave 30-40 ms holes (~5 % of samples on 10 Dec); resample onto a uniform grid so the
        # orientation filters integrate the gyro across the hole instead of jumping
        fs0 = 1 / np.median(np.diff(t))
        dts = np.diff(t)
        gap_mask = dts > 2.5 / fs0
        tu = np.arange(t[0], t[-1], 1 / fs0)
        acc = np.c_[[np.interp(tu, t, acc[:, k]) for k in range(3)]].T
        gyr = np.c_[[np.interp(tu, t, gyr[:, k]) for k in range(3)]].T
        summary.setdefault("resampling", {})[r] = {"gaps": int(gap_mask.sum()), "missing_pct": round(float(100 * (1 - len(t) / len(tu))), 2),
                                                   "median_gap_ms": round(float(1000 * np.median(dts[gap_mask])), 1) if gap_mask.any() else 0}
        t = tu
        sg = n["segs"]
        still = sg.get("still") or quiet_window(t, gyr, t_run0)
        ms = (t >= still[0] + 0.5) & (t <= still[1] - 0.5)
        up = acc[ms].mean(axis=0)
        if r == "hub":
            # pelvis reference = mean running posture: the hub can settle/rotate on the belt once running starts
            # (10 Dec run: ~60 deg between standing and running), so the static pose is not a valid baseline
            run_m = t >= t_run0
            if run_m.sum() > 500:
                up = acc[run_m].mean(axis=0)
        up = up / np.linalg.norm(up)
        gyr_rad = np.radians(gyr)
        dt = np.r_[np.median(np.diff(t)), np.diff(t)]
        dt = np.clip(dt, 0, 0.05)
        q0 = q_from_gravity(acc[ms].mean(axis=0))
        Q = {}
        for fn in filt_names:
            Q[fn] = run_filter(fn, acc, gyr_rad, dt, q0)
        node[r] = {"t": t, "acc": acc, "gyr": gyr, "up": up, "Q": Q, "fs": 1 / np.median(np.diff(t)), "still": still}

    # ---------------- contacts from FSR
    contacts, detect_cmp = {}, {}
    for leg, r in LEGS.items():
        if r not in S:
            continue
        fw = None
        if "fsr_edges" in S[r]:
            E = S[r]["fsr_edges"]
            E = E[(E.t >= t_run0) & (E.t <= t_end)].sort_values("t")
            fw = (E[E.rising == 1].t.to_numpy(), E[E.rising == 0].t.to_numpy())
        imu = S[r]["imu"]
        m = (imu.t >= t_run0) & (imu.t <= t_end)
        raw = contacts_from_raw(imu.t[m].to_numpy(), imu.fsr[m].to_numpy(), node[r]["fs"]) if imu.fsr[m].std() > 50 else None
        use = raw if (a.contacts == "raw" and raw is not None and len(raw[0]) > 10) else fw
        if use is None:
            continue
        contacts[leg] = use
        detect_cmp[leg] = {"firmware_v1": stance_stats(*fw) if fw else None, "offline_v2": stance_stats(*raw) if raw is not None else None,
                           "used": "offline_v2" if use is raw else "firmware_v1"}
    summary["contact_detection"] = detect_cmp
    if not contacts:
        raise SystemExit("No FSR edges in the run window: check the FSR wiring/threshold (calibrate.py strapped levels).")

    # stride frequency for the pelvis ML-axis estimate
    all_ic = contacts.get("R", contacts.get("L"))[0]
    st = np.diff(all_ic)
    st = st[(st > 0.4) & (st < 2.0)]
    f_stride = 1 / np.median(st) if len(st) else 1.4
    summary["median_stride_s"] = round(1 / f_stride, 3)

    # ---------------- shank axes + angles
    shank = {}
    for leg, r in LEGS.items():
        if r not in node:
            continue
        nd = node[r]
        run = nd["t"] >= t_run0
        g = nd["gyr"][run]
        gp = g - np.outer(g @ nd["up"], nd["up"])           # remove rotation about the long axis
        w, V = np.linalg.eigh(np.cov(gp.T))
        ml = V[:, -1]
        ws = nd["gyr"] @ ml
        if abs(np.percentile(ws[run], 0.5)) > abs(np.percentile(ws[run], 99.5)):
            ml = -ml                                          # mid-swing forward rotation = large positive peak
            ws = -ws
        ang = {}
        for fn, q in nd["Q"].items():
            uw = rotate(q, nd["up"])
            mw = rotate(q, ml)
            incl = np.degrees(np.arccos(np.clip(uw[:, 2], -1, 1)))
            sgn = np.sign(np.einsum("ij,ij->i", np.cross(np.array([0, 0, 1.0])[None, :], uw), mw))
            th = incl * np.where(sgn == 0, 1, sgn)
            d = np.gradient(th, nd["t"])
            if np.corrcoef(d[run], ws[run])[0, 1] < 0:
                th = -th
            ang[fn] = th
        shank[leg] = {"ml": ml, "ws": ws, "ang": ang}

    # IMU-based initial contact (Aminian-style: first minimum of sagittal gyro after the mid-swing peak)
    def imu_ic(leg):
        """IMU-only initial contacts for one leg: peaks of the low-passed shank angular rate, used to
        measure the IMU-vs-FSR contact lag.
        """
        nd, ws = node[LEGS[leg]], shank[leg]["ws"]
        t = nd["t"]
        b, a_ = butter(2, 15 / (nd["fs"] / 2))
        w = filtfilt(b, a_, ws)
        thr = np.percentile(w[t >= t_run0], 95) * 0.5
        out, i, N = [], 1, len(w)
        while i < N - 1:
            if t[i] >= t_run0 and w[i] > thr and w[i] >= w[i - 1] and w[i] >= w[i + 1]:
                j = i + 1
                while j < N - 1 and j < i + int(0.3 * nd["fs"]) and not (w[j] <= w[j - 1] and w[j] <= w[j + 1]):
                    j += 1
                out.append(t[j])
                i = j + int(0.25 * nd["fs"])
            else:
                i += 1
        return np.array(out)

    # ---------------- pelvis obliquity
    pelvis = None
    if "hub" in node and contacts:
        nd = node["hub"]
        run = nd["t"] >= t_run0
        up = nd["up"]
        e1 = np.cross(up, [1, 0, 0]) if abs(up[0]) < 0.9 else np.cross(up, [0, 1, 0])
        e1 /= np.linalg.norm(e1)
        e2 = np.cross(up, e1)
        ah = np.c_[nd["acc"] @ e1, nd["acc"] @ e2]
        bp = bandpass(ah[run], nd["fs"], 0.6 * f_stride, 1.6 * f_stride)
        w, V = np.linalg.eigh(np.cov(bp.T))
        ml = V[0, -1] * e1 + V[1, -1] * e2                   # lateral sway is at stride frequency
        # sign: during single support the pelvis accelerates AWAY from the stance foot (sway peaks over that foot):
        # right stance -> toward the left; left stance -> toward the right
        sleg = "R" if "R" in contacts else "L"
        ic, to = contacts[sleg]
        a_ml = bandpass((nd["acc"] @ ml)[run], nd["fs"], 0.6 * f_stride, 1.6 * f_stride)
        tr = nd["t"][run]
        inR = np.zeros(len(tr), bool)
        for t0 in ic:
            k = to[(to > t0) & (to < t0 + 0.6)]
            if len(k):
                inR |= (tr >= t0) & (tr <= k[0])
        if (a_ml[inR].mean() > 0) == (sleg == "R"):
            ml = -ml                                          # ml now points to the runner's right
        obl = {}
        for fn, q in nd["Q"].items():
            mw = rotate(q, ml)
            obl[fn] = np.degrees(np.arcsin(np.clip(mw[:, 2], -1, 1)))   # + = right side up
        runm = nd["t"] >= t_run0
        pelvis = {"obl": obl, "base": {fn: float(np.median(v[runm])) for fn, v in obl.items()}}   # run-median posture

    # ---------------- per-stride table per leg
    tables = {}
    for leg, (ic, to) in contacts.items():
        other = "L" if leg == "R" else "R"
        rows = []
        for k in range(len(ic) - 1):
            t0, t1 = ic[k], ic[k + 1]
            tos = to[(to > t0) & (to < t1)]
            if not len(tos) or not (0.4 < t1 - t0 < 2.0):
                continue
            tt = tos[0]
            row = {"leg": leg, "t_ic": t0, "time_into_run_s": t0 - t_run0, "stride_ms": 1000 * (t1 - t0),
                   "stance_ms": 1000 * (tt - t0), "swing_ms": 1000 * (t1 - tt), "cadence_spm": 120 / (t1 - t0)}
            row["duty_factor"] = row["stance_ms"] / row["stride_ms"]
            if leg in shank:
                nd = node[LEGS[leg]]
                for fn, th in shank[leg]["ang"].items():
                    row[f"shank_ic_deg_{fn}"] = float(interp(nd["t"], t0, th))
                    # drift-free version: IC angle relative to the same stance's mid-point (shank near vertical)
                    row[f"shank_icrel_deg_{fn}"] = row[f"shank_ic_deg_{fn}"] - float(interp(nd["t"], t0 + 0.5 * (tt - t0), th))
                    m = (nd["t"] >= t0) & (nd["t"] <= t1)
                    row[f"shank_rom_deg_{fn}"] = float(th[m].max() - th[m].min()) if m.any() else np.nan
            if pelvis is not None:
                nd = node["hub"]
                m = (nd["t"] >= t0) & (nd["t"] <= tt)
                if m.sum() > 3:
                    sgn = 1 if leg == "R" else -1                 # contralateral side drops = stance side up
                    for fn, v in pelvis["obl"].items():
                        rel = sgn * (v[m] - pelvis["base"][fn])
                        row[f"pdrop_deg_{fn}"] = float(rel.max())
                        row[f"pdrop_exc_deg_{fn}"] = float((sgn * (v[m] - interp(nd["t"], t0, v))).max())
            rows.append(row)
        T = pd.DataFrame(rows)
        if len(T):   # running vs walking: a flight phase (duty factor < 0.5) and stride < 0.9 s
            # running = flight phase (duty < 0.5), plausible stride and contact; anything else (walking, standing,
            # turning, mis-detections such as a 5 ms "contact") is kept in the CSV but left out of the headline numbers
            T["activity"] = np.where((T.duty_factor.between(0.15, 0.5)) & (T.stride_ms.between(450, 900)) & (T.stance_ms >= 100), "run", "walk")
        if leg in shank and len(T):
            imu_ics = imu_ic(leg)
            if len(imu_ics):
                j = np.searchsorted(imu_ics, T.t_ic)
                best = []
                for i, tc in zip(j, T.t_ic):
                    c = [imu_ics[x] for x in (i - 1, i) if 0 <= x < len(imu_ics)]
                    d = min(c, key=lambda x: abs(x - tc)) - tc if c else np.nan
                    best.append(1000 * d if abs(d) < 0.15 else np.nan)
                T["imu_minus_fsr_ic_ms"] = best
        if umap is not None and len(T):
            T["utc_ms"] = umap(T.t_ic)
        tables[leg] = T

    # ---------------- magnet: gyro-propagated earth-field removal -> ankle-passing distance
    steps = None
    mp = cal.get("shinR", {}).get("mag")
    if "shinR" in S and "mag" in S["shinR"] and mp and "dipole" in mp:
        M = S["shinR"]["mag"]
        tm = M.t.to_numpy()
        B = (M[["mx", "my", "mz"]].to_numpy() - np.array(mp["hard_iron_ut"])) @ np.array(mp["soft_iron"]).T
        nd = node["shinR"]
        G = np.c_[[np.interp(tm, nd["t"], np.radians(nd["gyr"][:, i])) for i in range(3)]].T
        dip = mp["dipole"]
        inv = lambda b: (dip["k"] / max(b, 1e-6)) ** (1 / dip["n"]) - dip["d0_cm"]
        ev = sorted([(x, "R") for x in contacts.get("R", ([], []))[0]] + [(x, "L") for x in contacts.get("L", ([], []))[0]])
        rows = []
        for (t0, f0), (t1, f1) in zip(ev[:-1], ev[1:]):
            if f0 == f1 or not (0.15 < t1 - t0 < 1.0):
                continue
            i0, i1 = np.searchsorted(tm, t0), np.searchsorted(tm, t1)
            if i1 - i0 < 5:
                continue

            def prop(idx, b0, direction):
                """Propagate the Earth's magnetic field vector through a stride by rotating it with the gyroscope,
                starting from field b0 measured outside the passing window, forwards (+1) or backwards (-1).
                """
                v = b0.copy()
                outv = [v.copy()]
                for k in idx[1:]:
                    w = G[k] * direction
                    d = abs(tm[k] - tm[k - direction])
                    v = v - np.cross(w, v) * d                    # world-fixed vector seen from a rotating sensor
                    outv.append(v.copy())
                return np.array(outv)
            fw = prop(list(range(i0, i1 + 1)), B[i0], 1)
            bw = prop(list(range(i1, i0 - 1, -1)), B[i1], -1)[::-1]
            wgt = np.linspace(0, 1, i1 - i0 + 1)[:, None]
            pred = (1 - wgt) * fw + wgt * bw
            res = np.linalg.norm(B[i0:i1 + 1] - pred, axis=1)
            raw = np.abs(np.linalg.norm(B[i0:i1 + 1], axis=1) - 0.5 * (np.linalg.norm(B[i0]) + np.linalg.norm(B[i1])))
            k = int(np.argmax(res))
            rows.append({"t": tm[i0 + k], "time_into_run_s": tm[i0 + k] - t_run0, "stance_leg": f0,
                         "dB_comp_ut": float(res[k]), "dB_rawnorm_ut": float(raw.max()),
                         "pass_dist_cm": inv(float(res[k])), "pass_dist_rawnorm_cm": inv(float(raw.max()))})
        steps = pd.DataFrame(rows)
        if umap is not None and len(steps):
            steps["utc_ms"] = umap(steps.t)

    # ---------------- context: pace / grade / HR per stride
    tcx = load_tcx(sdir / "context" / "run.tcx")
    if tcx is None and umap is not None:            # fall back to a locally pulled Google Health route that overlaps the run
        u0, u1 = float(umap(t_run0)), float(umap(t_end))
        for f in sorted((DATA_HOME / "data" / "google").glob("*/*.tcx")):
            cand = load_tcx(f)
            if cand is not None and cand.utc_ms.iloc[0] < u1 and cand.utc_ms.iloc[-1] > u0:
                tcx = cand
                summary["tcx_file"] = str(f.relative_to(DATA_HOME))
                break
    if tcx is not None:
        for T in list(tables.values()) + ([steps] if steps is not None and len(steps) else []):
            if "utc_ms" in T:
                for c in ["speed_ms", "grade_pct", "hr"]:
                    v = tcx[["utc_ms", c]].dropna()
                    if len(v) > 2:
                        T[c] = np.interp(T.utc_ms, v.utc_ms, v[c], left=np.nan, right=np.nan)
                if "speed_ms" in T:
                    T["pace_min_km"] = 1000 / 60 / T.speed_ms.where(T.speed_ms > 1.0)
        summary["tcx_points"] = len(tcx)
    for name in ["weather.json", "sleep.json", "run_session.json"]:
        p = sdir / "context" / name
        if p.exists():
            summary.setdefault("context_files", []).append(name)

    # ---------------- outputs
    for leg, T in tables.items():
        T.to_csv(out / f"strides_{leg}.csv", index=False)
    if steps is not None:
        steps.to_csv(out / "steps_mag.csv", index=False)
    summary.update(summarise(tables, steps, filt_names))
    (out / "summary.json").write_text(json.dumps(summary, indent=1, default=float))
    (out / "summary.md").write_text(md(summary))
    plots(tables, steps, out, shank, node, t_run0)
    print((out / "summary.md").read_text())
    print("Wrote", out)


# ------------------------------------------------------------------ summaries
def desc(x):
    """Descriptive statistics of a column: n, mean, SD, CV, median, 5th and 95th percentiles."""
    x = pd.to_numeric(x, errors="coerce").dropna()
    if len(x) < 3:
        return None
    return {"n": int(len(x)), "mean": round(float(x.mean()), 2), "sd": round(float(x.std()), 2),
            "cv_pct": round(float(100 * x.std() / abs(x.mean())), 1) if x.mean() else None,
            "p5": round(float(x.quantile(.05)), 2), "p95": round(float(x.quantile(.95)), 2)}


def trend(T, col):
    """Change of a metric through the run: linear slope per 10 min, first vs last 20 % of strides and
    a Mann-Whitney U test between them. Needs at least 20 strides.
    """
    m = T[[col, "time_into_run_s"]].dropna()
    if len(m) < 20:
        return None
    k = np.polyfit(m.time_into_run_s / 600, m[col], 1)[0]
    n = len(m)
    first, last = m[col].iloc[: n // 5], m[col].iloc[-n // 5:]
    from scipy.stats import mannwhitneyu
    p = float(mannwhitneyu(first, last).pvalue)
    return {"slope_per_10min": round(float(k), 3), "first20_mean": round(float(first.mean()), 2),
            "last20_mean": round(float(last.mean()), 2), "p_mannwhitney": round(p, 4)}


def summarise(tables, steps, filt_names):
    """Build the summary dict: per-leg statistics for every metric (running strides only), left/right
    symmetry, per-filter stride-to-stride jitter, and trends.
    """
    s = {"legs": {}, "filters": {}}
    F = DEFAULT_FILTER if DEFAULT_FILTER in filt_names else filt_names[0]
    keys = ["stride_ms", "stance_ms", "swing_ms", "cadence_spm", "duty_factor", f"shank_ic_deg_{F}", f"shank_icrel_deg_{F}", f"pdrop_deg_{F}",
            f"pdrop_exc_deg_{F}", "imu_minus_fsr_ic_ms", "pace_min_km", "hr"]
    for leg, T in tables.items():
        s.setdefault("activity_counts", {})[leg] = T.activity.value_counts().to_dict() if "activity" in T else {}
        W = T[T.activity == "walk"] if "activity" in T else T.iloc[:0]
        if len(W) > 5:
            s.setdefault("walking", {})[leg] = {k: desc(W[k]) for k in ["stride_ms", "stance_ms", "cadence_spm", "duty_factor"] if k in W}
        T = T[T.activity == "run"] if "activity" in T else T      # headline metrics: running strides only
        s["legs"][leg] = {k: desc(T[k]) for k in keys if k in T}
        s["legs"][leg]["trend"] = {k: trend(T, k) for k in [f"shank_icrel_deg_{F}", f"pdrop_exc_deg_{F}", "stance_ms", "cadence_spm"] if k in T}
        if "pace_min_km" in T:
            m = T[["pace_min_km", f"shank_ic_deg_{F}"]].dropna() if f"shank_ic_deg_{F}" in T else pd.DataFrame()
            if len(m) > 20:
                s["legs"][leg]["shank_ic_vs_pace_r"] = round(float(np.corrcoef(m.iloc[:, 0], m.iloc[:, 1])[0, 1]), 3)
    if "L" in tables and "R" in tables:
        asym = {}
        for k in keys[:8]:
            if k in tables["L"] and k in tables["R"]:
                l, r = tables["L"][k].mean(), tables["R"][k].mean()
                if np.isfinite(l) and np.isfinite(r) and (l + r) != 0:
                    asym[k] = round(float(200 * (r - l) / (abs(r) + abs(l))), 1)
        s["symmetry_index_pct_R_minus_L"] = asym
    for fn in filt_names:
        row = {}
        for leg, T in tables.items():
            T = T[T.activity == "run"] if "activity" in T else T
            for base in ["shank_ic_deg", "shank_icrel_deg", "pdrop_deg"]:
                c = f"{base}_{fn}"
                if c in T and T[c].notna().sum() > 3:
                    x = T[c].dropna()
                    # stride-to-stride jitter: SD of successive differences / sqrt 2 (insensitive to slow trends)
                    row[f"{base}_{leg}"] = {"mean": round(float(x.mean()), 2), "sd": round(float(x.std()), 2),
                                            "succ_diff_sd": round(float(np.diff(x).std() / np.sqrt(2)), 2)}
        s["filters"][fn] = row
    if steps is not None and len(steps):
        s["magnet"] = {"pass_dist_cm": desc(steps.pass_dist_cm), "pass_dist_rawnorm_cm": desc(steps.pass_dist_rawnorm_cm),
                       "by_stance_leg": {k: desc(g.pass_dist_cm) for k, g in steps.groupby("stance_leg")},
                       "trend": trend(steps.rename(columns={"pass_dist_cm": "pd"}), "pd")}
    return s


def md(s):
    """Render the gait summary as Markdown (tables of per-leg statistics and filter comparison)."""
    F = DEFAULT_FILTER
    L = [f"# Gait summary: {s['session']}", "", f"Run window {s['run_window_s'][2]} s, median stride {s.get('median_stride_s')} s. "
         f"Strides by activity: {s.get('activity_counts')}. Table = running strides only.", ""]
    if s.get("resampling"):
        L.append("Sample gaps (flash-erase stalls) interpolated: " + "; ".join(f"{k} {v['gaps']} gaps, {v['missing_pct']} % missing, median {v['median_gap_ms']} ms" for k, v in s["resampling"].items()) + "\n")
    rows = [("Stride (ms)", "stride_ms"), ("Stance (ms)", "stance_ms"), ("Swing (ms)", "swing_ms"), ("Cadence (spm)", "cadence_spm"),
            ("Duty factor", "duty_factor"), ("Shank angle at IC (°)", f"shank_ic_deg_{F}"), ("Shank angle IC minus mid-stance (°)", f"shank_icrel_deg_{F}"), ("Pelvic drop vs run-median posture (°)", f"pdrop_deg_{F}"),
            ("Pelvic drop excursion (°)", f"pdrop_exc_deg_{F}"), ("IMU − FSR contact (ms)", "imu_minus_fsr_ic_ms"), ("Pace (min/km)", "pace_min_km"), ("HR (bpm)", "hr")]
    L += ["| Metric | Left mean ± SD (n) | Right mean ± SD (n) | SI % (R−L) |", "|---|---|---|---|"]
    for name, k in rows:
        cells = []
        for leg in ["L", "R"]:
            d = s["legs"].get(leg, {}).get(k)
            cells.append(f"{d['mean']} ± {d['sd']} ({d['n']})" if d else "–")
        L.append(f"| {name} | {cells[0]} | {cells[1]} | {s.get('symmetry_index_pct_R_minus_L', {}).get(k, '–')} |")
    if s.get("contact_detection"):
        L += ["", "## Contact detection: firmware v1 vs offline v2", "", "| Leg | Method | strides | stance (ms) | stride (ms) | duty factor | stride CV % |", "|---|---|---|---|---|---|---|"]
        for leg, d in s["contact_detection"].items():
            for k in ["firmware_v1", "offline_v2"]:
                v = d.get(k)
                if v:
                    L.append(f"| {leg} | {k}{' (used)' if d['used'] == k else ''} | {v['n']} | {v['stance_ms']} | {v['stride_ms']} | {v['duty_factor']} | {v['stride_cv_pct']} |")
    L += ["", "## Change through the run (first 20 % vs last 20 %)", "", "| Leg | Metric | slope /10 min | first | last | p |", "|---|---|---|---|---|---|"]
    for leg, d in s["legs"].items():
        for k, v in (d.get("trend") or {}).items():
            if v:
                L.append(f"| {leg} | {k} | {v['slope_per_10min']} | {v['first20_mean']} | {v['last20_mean']} | {v['p_mannwhitney']} |")
    L += ["", "## Orientation filter comparison", "", "| Filter | Metric | mean | SD | stride-to-stride jitter |", "|---|---|---|---|---|"]
    for fn, row in s["filters"].items():
        for k, v in row.items():
            L.append(f"| {fn} | {k} | {v['mean']} | {v['sd']} | {v['succ_diff_sd']} |")
    if s.get("magnet"):
        m = s["magnet"]
        L += ["", "## Magnet: ankle-passing distance", ""]
        if m["pass_dist_cm"]:
            L.append(f"Gyro-compensated: {m['pass_dist_cm']['mean']} ± {m['pass_dist_cm']['sd']} cm (n {m['pass_dist_cm']['n']}); "
                     f"naive |B| method: {m['pass_dist_rawnorm_cm']['mean'] if m['pass_dist_rawnorm_cm'] else '–'} ± "
                     f"{m['pass_dist_rawnorm_cm']['sd'] if m['pass_dist_rawnorm_cm'] else '–'} cm.")
        for k, v in (m.get("by_stance_leg") or {}).items():
            if v:
                L.append(f"- stance leg {k}: {v['mean']} ± {v['sd']} cm")
    return "\n".join(L) + "\n"


def plots(tables, steps, out, shank, node, t_run0):
    """Plot per-stride metrics through the run (and the live step stream and pace if present)."""
    F = DEFAULT_FILTER
    cols = [("cadence_spm", "cadence (spm)"), (f"shank_ic_deg_{F}", "shank angle at IC (°)"), (f"pdrop_deg_{F}", "pelvic drop (°)"),
            ("stance_ms", "stance (ms)")]
    have = [c for c in cols if any(c[0] in T for T in tables.values())]
    n = len(have) + (1 if steps is not None and len(steps) else 0) + (1 if any("pace_min_km" in T for T in tables.values()) else 0)
    if n:
        fig, ax = plt.subplots(n, 1, figsize=(9, 1.9 * n), sharex=True)
        ax = np.atleast_1d(ax)
        i = 0
        for c, lab in have:
            for leg, T in tables.items():
                if c in T:
                    x = T.time_into_run_s / 60
                    ax[i].plot(x, T[c], ".", ms=2, alpha=.35)
                    ax[i].plot(x, T[c].rolling(31, center=True, min_periods=5).median(), label=f"{leg} (31-stride median)")
            ax[i].set_ylabel(lab, fontsize=8); ax[i].legend(fontsize=7); ax[i].grid(alpha=.3)
            i += 1
        if steps is not None and len(steps):
            ax[i].plot(steps.time_into_run_s / 60, steps.pass_dist_cm, ".", ms=2, alpha=.4)
            ax[i].plot(steps.time_into_run_s / 60, steps.pass_dist_cm.rolling(31, center=True, min_periods=5).median())
            ax[i].set_ylabel("ankle pass dist (cm)", fontsize=8); ax[i].grid(alpha=.3)
            i += 1
        T = next((T for T in tables.values() if "pace_min_km" in T), None)
        if T is not None:
            ax[i].plot(T.time_into_run_s / 60, T.pace_min_km, lw=1)
            ax[i].invert_yaxis(); ax[i].set_ylabel("pace (min/km)", fontsize=8); ax[i].grid(alpha=.3)
        ax[-1].set_xlabel("time into run (min)")
        fig.tight_layout(); fig.savefig(out / "timeline.png", dpi=200); plt.close(fig)
    # metric vs pace
    T = [T for T in tables.values() if "pace_min_km" in T]
    if T:
        fig, ax = plt.subplots(1, 3, figsize=(12, 3.4))
        for j, (c, lab) in enumerate([("cadence_spm", "cadence (spm)"), (f"shank_ic_deg_{F}", "shank angle at IC (°)"), (f"pdrop_deg_{F}", "pelvic drop (°)")]):
            for leg, TT in tables.items():
                if c in TT and "pace_min_km" in TT:
                    ax[j].plot(TT.pace_min_km, TT[c], ".", ms=2, alpha=.4, label=leg)
            ax[j].set(xlabel="pace (min/km)", ylabel=lab); ax[j].invert_xaxis(); ax[j].grid(alpha=.3); ax[j].legend(fontsize=7)
        fig.tight_layout(); fig.savefig(out / "vs_pace.png", dpi=200); plt.close(fig)
    # example strides: shank angle + gyro with contacts
    for leg in shank:
        nd = node[LEGS[leg]]
        T = tables.get(leg)
        if T is None or len(T) < 12:
            continue
        t0 = T.t_ic.iloc[len(T) // 2]
        m = (nd["t"] >= t0 - 0.2) & (nd["t"] <= t0 + 2.2)
        fig, ax = plt.subplots(2, 1, figsize=(7, 4), sharex=True)
        for fn, th in shank[leg]["ang"].items():
            ax[0].plot(nd["t"][m] - t0, th[m], lw=1, label=fn)
        ax[1].plot(nd["t"][m] - t0, shank[leg]["ws"][m], lw=1)
        for x in T.t_ic[(T.t_ic >= t0 - 0.2) & (T.t_ic <= t0 + 2.2)]:
            for a_ in ax:
                a_.axvline(x - t0, color="k", lw=.6, ls="--")
        ax[0].set_ylabel("shank angle (°)"); ax[0].legend(fontsize=6, ncol=3); ax[1].set_ylabel("sagittal gyro (°/s)")
        ax[1].set_xlabel("time (s), dashed = FSR initial contact")
        fig.tight_layout(); fig.savefig(out / f"example_strides_{leg}.png", dpi=200); plt.close(fig)


if __name__ == "__main__":
    main()
