#!/usr/bin/env python3
"""Export one decoded session as two plain CSVs (for sharing or other tools).

  py tools/export_run.py tools/data/<session>

Writes into tools/data/<session>/export/:
  <session>_per_stride.csv       one row per stride, both legs (needs gait.py run first; runs it if missing)
  <session>_timeseries_100hz.csv all nodes on the hub clock at 100 Hz: pelvis + shin accel/gyro, FSR raw,
                                 foot contact (offline v2 detector), magnetometer, phase (setup / run / after)
"""
import pathlib, subprocess, sys
import numpy as np, pandas as pd

HERE = pathlib.Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
from gait import contacts_from_raw  # noqa: E402

F = "compl_tau2"


def main(sdir):
    """Export a session as CSVs for sharing: per-stride table (both legs), step widths and a 100 Hz
    time series with every node on the hub clock. Decodes and analyses the session first if needed.
    """
    sdir = pathlib.Path(sdir).resolve()
    sid = sdir.name
    out = sdir / "export"; out.mkdir(exist_ok=True)
    if not (sdir / "hub" / "imu.csv").exists():
        subprocess.run([sys.executable, str(HERE / "decode_session.py"), str(sdir)], check=True)
    if not list((sdir / "gait").glob("strides_*.csv")):
        subprocess.run([sys.executable, str(HERE / "gait.py"), str(sdir), "--filters", "default"], check=False)

    # ---- per stride, both legs
    rows = []
    for leg, name in [("L", "left"), ("R", "right")]:
        p = sdir / "gait" / f"strides_{leg}.csv"
        if not p.exists():
            continue
        S = pd.read_csv(p)
        col = lambda c: S[c].round(2) if c in S else np.nan  # noqa: E731
        rows.append(pd.DataFrame({
            "leg": name,
            "utc_iso": pd.to_datetime(S.utc_ms, unit="ms", utc=True).dt.strftime("%Y-%m-%dT%H:%M:%S.%f").str[:-3] + "Z" if "utc_ms" in S else "",
            "time_into_run_s": S.time_into_run_s.round(3), "activity": S.get("activity", ""),
            "stride_ms": S.stride_ms.round(1), "stance_ms": S.stance_ms.round(1), "swing_ms": S.swing_ms.round(1),
            "cadence_spm": S.cadence_spm.round(1), "duty_factor": S.duty_factor.round(3),
            "landing_angle_deg": col(f"shank_icrel_deg_{F}"), "shank_angle_at_contact_deg": col(f"shank_ic_deg_{F}"),
            "shank_range_of_motion_deg": col(f"shank_rom_deg_{F}"), "pelvic_drop_deg": col(f"pdrop_exc_deg_{F}"),
            "pelvic_obliquity_vs_run_median_deg": col(f"pdrop_deg_{F}"),
            "imu_minus_fsr_contact_ms": S.imu_minus_fsr_ic_ms.round(1) if "imu_minus_fsr_ic_ms" in S else np.nan,
            "pace_min_km": col("pace_min_km"), "heart_rate_bpm": col("hr"),
        }))
    if rows:
        st = pd.concat(rows).sort_values("time_into_run_s")
        st.to_csv(out / f"{sid}_per_stride.csv", index=False)
        print(f"per stride: {len(st)} rows", st.groupby(["leg", "activity"]).size().to_dict())
    sw = sdir / "gait" / "steps_mag.csv"
    if sw.exists():
        pd.read_csv(sw).to_csv(out / f"{sid}_step_width.csv", index=False)

    # ---- synchronised time series at 100 Hz
    nodes = {}
    for r in ["hub", "shinL", "shinR"]:
        p = sdir / r / "imu.csv"
        if p.exists():
            D = pd.read_csv(p); D["t"] = D.hub_us / 1e6
            nodes[r] = D
    H = nodes["hub"]
    dur = {r: D.t.iloc[-1] - D.t.iloc[0] for r, D in nodes.items()}
    nodes = {r: D for r, D in nodes.items() if dur[r] > 0.5 * max(dur.values())}       # skip a truncated node
    t0 = max(D.t.min() for D in nodes.values()); t1 = min(D.t.max() for D in nodes.values())
    tt = np.arange(np.ceil(t0 * 100) / 100, t1, 0.01)
    fit = np.polyfit(H.t, H.utc_ms, 1)
    utc = np.polyval(fit, tt)
    o = pd.DataFrame({"utc_iso": pd.to_datetime(utc, unit="ms", utc=True).strftime("%Y-%m-%dT%H:%M:%S.%f").str[:-3] + "Z",
                      "t_session_s": np.round(tt - tt[0], 2)})
    name = {"hub": "pelvis", "shinL": "shinL", "shinR": "shinR"}
    for r, D in nodes.items():
        for c, sc, nm in [("ax_mg", 1000, "ax_g"), ("ay_mg", 1000, "ay_g"), ("az_mg", 1000, "az_g"),
                          ("gx_dps10", 10, "gx_dps"), ("gy_dps10", 10, "gy_dps"), ("gz_dps10", 10, "gz_dps")]:
            o[f"{name[r]}_{nm}"] = np.round(np.interp(tt, D.t, D[c] / sc), 4 if sc == 1000 else 2)
        if r != "hub" and D.fsr.std() > 0:
            o[f"{r}_fsr_raw"] = np.round(np.interp(tt, D.t, D.fsr)).astype(int)
            ic, to = contacts_from_raw(D.t.to_numpy(), D.fsr.to_numpy(), 1 / np.median(np.diff(D.t)))
            c = np.zeros(len(tt), dtype=int)
            for a in ic:
                b = to[to > a]
                if len(b) and b[0] - a < 1.5:
                    c[(tt >= a) & (tt < b[0])] = 1
            o[f"{r}_foot_contact"] = c
    mp = sdir / "shinR" / "mag.csv"
    if mp.exists() and "shinR" in nodes:
        M = pd.read_csv(mp); M["t"] = M.hub_us / 1e6
        for c in [k for k in M.columns if k.startswith(("mx", "my", "mz"))]:
            o[f"shinR_{c.replace('_ut10', '_uT')}"] = np.round(np.interp(tt, M.t, M[c] / (10 if c.endswith("ut10") else 1)), 2)
    # phase from the hub's own marks (falls back to the whole session)
    phase = np.array(["setup"] * len(tt), dtype=object)
    mk = sdir / "hub" / "marks.csv"
    if mk.exists():
        K = pd.read_csv(mk)
        s = K[K.label == "run_start"].utc_ms; e = K[K.label.isin(["stop", "run_stop"])].utc_ms
        if len(s):
            a = s.min(); b = e[e > a].min() if len(e[e > a]) else utc[-1]
            phase[(utc >= a) & (utc <= b)] = "run"; phase[utc > b] = "after"
    o["phase"] = phase
    o.to_csv(out / f"{sid}_timeseries_100hz.csv", index=False)
    print(f"time series: {o.shape[0]} rows x {o.shape[1]} cols, nodes {list(nodes)}, run {int((phase == 'run').sum() / 100)} s -> {out}")


if __name__ == "__main__":
    main(sys.argv[1])
