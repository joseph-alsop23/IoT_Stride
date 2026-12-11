#!/usr/bin/env python3
"""Report figures for one decoded session (measured data only).

  python report_figs.py tools/data/<sid>            -> <sid>/figs/*.png + figs/figs_summary.json

Figures
  fig_raw_signals   ~3 s of running: hub accel, shank gyro, raw FSR with v1 (firmware) and v2 (offline) thresholds
  fig_fsr_iteration stance-time and duty-factor distributions, firmware v1 vs offline v2 detector
  fig_sync          beacon clock sync: raw offset vs hub time, linear fit, residuals (min-delay filtered)
  fig_gaps          inter-sample interval histogram + gap positions (flash-erase stalls)
"""
import json, sys, pathlib
import numpy as np, pandas as pd
import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt

sys.path.insert(0, str(pathlib.Path(__file__).parent))
from gait import contacts_from_raw, stance_stats  # noqa: E402

plt.rcParams.update({"font.size": 8, "axes.grid": True, "grid.alpha": .3, "figure.dpi": 200,
                     "axes.spines.top": False, "axes.spines.right": False})
C = {"v1": "#c0392b", "v2": "#1f6fb2", "hub": "#555", "x": "#1f6fb2", "y": "#e08a1e", "z": "#2a9d55"}


def load(sdir, role, f):
    """Read one decoded CSV of a node, or None if it does not exist."""
    p = sdir / role / f
    return pd.read_csv(p) if p.exists() else None


def run_window(sdir):
    """Start and end of the run (hub time) from the run_start / run_stop marks."""
    marks = []
    for r in ["hub", "shinL", "shinR"]:
        m = load(sdir, r, "marks.csv")
        if m is not None:
            marks.append(m)
    M = pd.concat(marks) if marks else pd.DataFrame(columns=["hub_us", "label"])
    pm = sorted((sdir.parent).glob("phone_marks*.csv")) + sorted(sdir.glob("phone_marks*.csv"))
    hub = load(sdir, "hub", "imu.csv")
    t0 = t1 = None
    if len(pm):
        P = pd.concat([pd.read_csv(p) for p in pm])
        # utc -> hub time via the hub imu utc column
        fit = np.polyfit(hub.utc_ms, hub.hub_us / 1e6, 1)
        lo, hi = hub.utc_ms.min(), hub.utc_ms.max()
        col = "utc_ms" if "utc_ms" in P else P.columns[0]
        P = P[(P[col] >= lo) & (P[col] <= hi)]
        lab = "label" if "label" in P else P.columns[-1]
        s = P[P[lab] == "run_start"][col]; e = P[P[lab] == "run_stop"][col]
        if len(s): t0 = float(np.polyval(fit, s.min()))
        if len(e): t1 = float(np.polyval(fit, e.max()))
    s = M[M.label == "run_start"].hub_us
    if t0 is None and len(s): t0 = s.min() / 1e6
    e = M[M.label == "run_stop"].hub_us
    if t1 is None and len(e): t1 = e.max() / 1e6
    return t0 if t0 is not None else hub.hub_us.min() / 1e6, t1 if t1 is not None else hub.hub_us.max() / 1e6


def fw_contacts(E, t0, t1):
    """Firmware FSR contact and lift-off times inside a window, from the edge log."""
    E = E[(E.t >= t0) & (E.t <= t1)].sort_values("t")
    return E[E.rising == 1].t.to_numpy(), E[E.rising == 0].t.to_numpy()


def main(sdir):
    """Make the report figures for a session: raw signals, FSR detector iteration, clock sync and
    sample gaps.
    """
    sdir = pathlib.Path(sdir)
    out = sdir / "figs"; out.mkdir(exist_ok=True)
    S = {}
    t0, t1 = run_window(sdir)
    hub = load(sdir, "hub", "imu.csv"); hub["t"] = hub.hub_us / 1e6
    legs = {}
    for leg, r in [("L", "shinL"), ("R", "shinR")]:
        imu = load(sdir, r, "imu.csv")
        if imu is None or (imu.hub_us.max() - imu.hub_us.min()) / 1e6 < 0.5 * (t1 - t0):
            continue
        imu["t"] = imu.hub_us / 1e6
        E = load(sdir, r, "fsr_edges.csv")
        if E is not None: E["t"] = E.hub_us / 1e6
        fs = 1 / np.median(np.diff(imu.t))
        m = (imu.t >= t0) & (imu.t <= t1)
        raw = contacts_from_raw(imu.t[m].to_numpy(), imu.fsr[m].to_numpy(), fs)
        legs[leg] = dict(imu=imu, E=E, fs=fs, raw=raw, fw=fw_contacts(E, t0, t1) if E is not None else None, role=r)

    # ---- fig_raw_signals: pick a steady running window (shortest median stride)
    if legs:
        leg, d = next(iter(legs.items()))
        ic = d["raw"][0]
        sd = np.diff(ic)
        best, bt = 1e9, ic[len(ic) // 2]
        for k in range(len(sd) - 5):
            w = sd[k:k + 5]
            if w.max() < 0.9 and w.std() < best:
                best, bt = w.std(), ic[k + 1]
        a, b = bt - 0.3, bt + 2.7
        imu = d["imu"]; m = (imu.t >= a) & (imu.t <= b); hm = (hub.t >= a) & (hub.t <= b)
        fig, ax = plt.subplots(4, 1, figsize=(7, 6.4), sharex=True)
        for c, k in zip("xyz", ["ax_mg", "ay_mg", "az_mg"]):
            ax[0].plot(hub.t[hm] - a, hub[k][hm] / 1000, color=C[c], lw=.8, label=f"hub a{c}")
        ax[0].set_ylabel("sacrum accel (g)"); ax[0].legend(ncol=3, fontsize=6, loc="upper right")
        for c, k in zip("xyz", ["gx_dps10", "gy_dps10", "gz_dps10"]):
            ax[1].plot(imu.t[m] - a, imu[k][m] / 10, color=C[c], lw=.8, label=f"shank g{c}")
        ax[1].set_ylabel("shank gyro (°/s)"); ax[1].legend(ncol=3, fontsize=6, loc="upper right")
        for c, k in zip("xyz", ["ax_mg", "ay_mg", "az_mg"]):
            ax[2].plot(imu.t[m] - a, imu[k][m] / 1000, color=C[c], lw=.8)
        ax[2].set_ylabel("shank accel (g)")
        x = imu.fsr[m].to_numpy(); tt = imu.t[m].to_numpy() - a
        ax[3].plot(tt, x, color="k", lw=.9, label="FSR raw (12-bit ADC)")
        win = imu[(imu.t >= a - 3) & (imu.t <= b + 3)].fsr
        lo, hi = np.percentile(win, 5), np.percentile(win, 95)
        for f, lab, col, ls in [(0.35, "v1 on 0.35", C["v1"], "--"), (0.20, "v1 off 0.20", C["v1"], ":"),
                                (0.75, "v2 on 0.75", C["v2"], "--"), (0.55, "v2 off 0.55", C["v2"], ":")]:
            ax[3].axhline(lo + f * (hi - lo), color=col, ls=ls, lw=.8, label=lab)
        if d["fw"] is not None:
            for t_ in d["fw"][0][(d["fw"][0] >= a) & (d["fw"][0] <= b)]:
                ax[3].plot(t_ - a, 4300, "v", color=C["v1"], ms=5)
        for t_ in d["raw"][0][(d["raw"][0] >= a) & (d["raw"][0] <= b)]:
            ax[3].plot(t_ - a, 4500, "v", color=C["v2"], ms=5)
            for x_ in ax: x_.axvline(t_ - a, color=C["v2"], lw=.5, alpha=.5)
        ax[3].set_ylim(0, 4700); ax[3].set_ylabel("FSR (counts)"); ax[3].set_xlabel("time (s)")
        ax[3].legend(ncol=3, fontsize=6, loc="lower right")
        ax[0].set_title(f"Raw signals, steady running ({leg} leg). Triangles: initial contact, red = firmware v1, blue = offline v2", fontsize=8)
        fig.tight_layout(); fig.savefig(out / "fig_raw_signals.png"); plt.close(fig)

    # ---- fig_fsr_iteration
    if legs:
        fig, ax = plt.subplots(1, 2, figsize=(7, 2.6))
        S["contact_detection"] = {}
        for leg, d in legs.items():
            res = {}
            for name, cc, col in [("firmware v1 (0.35/0.20)", d["fw"], C["v1"]), ("offline v2 (0.75/0.55)", d["raw"], C["v2"])]:
                if cc is None: continue
                ic, to = cc; st, df = [], []
                for k in range(len(ic) - 1):
                    q = to[(to > ic[k]) & (to < ic[k + 1])]
                    if len(q) and 0.4 < ic[k + 1] - ic[k] < 0.9:      # running strides only
                        st.append(1000 * (q[0] - ic[k])); df.append((q[0] - ic[k]) / (ic[k + 1] - ic[k]))
                ax[0].hist(st, bins=np.arange(0, 800, 20), color=col, alpha=.6, label=f"{name}, n={len(st)}")
                ax[1].hist(df, bins=np.arange(0, 1.0, .025), color=col, alpha=.6, label=name)
                res[name] = {"n": len(st), "stance_ms_median": round(float(np.median(st)), 1) if st else None,
                             "duty_median": round(float(np.median(df)), 3) if df else None, "all": stance_stats(*cc)}
            S["contact_detection"][leg] = res
        ax[1].axvspan(0.2, 0.4, color="#2a9d55", alpha=.08, label="typical running 0.2–0.4")
        ax[0].set_xlabel("stance time (ms)"); ax[0].set_ylabel("strides"); ax[0].legend(fontsize=6)
        ax[1].set_xlabel("duty factor (stance / stride)"); ax[1].legend(fontsize=6)
        fig.suptitle("FSR contact detection, preloaded insole: threshold iteration (strides 0.4–0.9 s)", fontsize=8)
        fig.tight_layout(); fig.savefig(out / "fig_fsr_iteration.png"); plt.close(fig)

    # ---- fig_sync
    syncs = {}
    for leg, d in legs.items():
        B = load(sdir, d["role"], "beacons.csv")
        if B is None or len(B) < 10: continue
        hub_tx = B.iloc[:, 3].to_numpy() / 1e6           # hub_us at send (second hub_us column)
        loc = B.local_us.to_numpy() / 1e6
        off = (loc - hub_tx) * 1000                       # ms
        # min-delay (lower-envelope) fit: radio/queue delay only ever ADDS to the offset, so iterate a fit on the lowest 30 %
        keep = np.ones(len(off), bool)
        for _ in range(4):
            p2 = np.polyfit(hub_tx[keep], off[keep], 1); res2 = off - np.polyval(p2, hub_tx)
            keep = res2 <= np.percentile(res2, 30)
        res2 -= np.percentile(res2, 2)
        env_sd = float(np.std(res2[keep]))
        # mapping accuracy: fit each half separately (same min-delay method), compare predicted offset over the whole session
        h = len(off) // 2; preds = []
        for sl in [slice(0, h), slice(h, None)]:
            kk = np.ones(h if sl.stop else len(off) - h, bool); tx, of = hub_tx[sl], off[sl]
            for _ in range(4):
                pp = np.polyfit(tx[kk], of[kk], 1); rr = of - np.polyval(pp, tx); kk = rr <= np.percentile(rr, 30)
            preds.append(np.polyval(pp, hub_tx))
        split_ms = float(np.max(np.abs(preds[0] - preds[1])))
        syncs[leg] = dict(t=hub_tx, off=off, p=p2, res=res2, rssi=B.rssi.to_numpy())
        S.setdefault("sync", {})[leg] = {"beacons": int(len(B)), "drift_ppm": round(p2[0] * 1000, 2),
                                         "res_ms_median": round(float(np.median(res2)), 2), "res_ms_p95": round(float(np.percentile(res2, 95)), 2),
                                         "res_ms_max": round(float(res2.max()), 2), "envelope_sd_ms": round(env_sd, 3),
                                         "half_split_max_disagreement_ms": round(split_ms, 2), "rssi_dbm_median": float(np.median(B.rssi))}
    if syncs:
        fig, ax = plt.subplots(1, 3, figsize=(7.2, 2.4))
        for leg, s in syncs.items():
            tr = s["t"] - s["t"][0]
            ax[0].plot(tr, s["off"] - s["off"][0], ".", ms=2, label=f"{leg} offset")
            ax[0].plot(tr, np.polyval(s["p"], s["t"]) - s["off"][0], "-", lw=.8, label=f"fit {s['p'][0]*1000:.1f} ppm")
            ax[1].plot(tr, s["res"], ".", ms=2)
            ax[2].hist(s["res"], bins=np.arange(-1, 12, .25), alpha=.7)
        ax[0].set_xlabel("hub time (s)"); ax[0].set_ylabel("shin − hub clock (ms, rel.)"); ax[0].legend(fontsize=6)
        ax[1].set_xlabel("hub time (s)"); ax[1].set_ylabel("residual = radio delay (ms)")
        ax[2].set_xlabel("residual (ms)"); ax[2].set_ylabel("beacons")
        fig.suptitle("ESP-NOW beacon clock sync (1 Hz), min-delay linear fit", fontsize=8)
        fig.tight_layout(); fig.savefig(out / "fig_sync.png"); plt.close(fig)

    # ---- fig_gaps
    fig, ax = plt.subplots(1, 2, figsize=(7, 2.4))
    S["gaps"] = {}
    for name, df_, col in [("hub 104 Hz", hub, C["hub"])] + [(f"shin{l} 208 Hz", d["imu"], C["v2"]) for l, d in legs.items()]:
        dt = np.diff(df_.local_us.to_numpy()) / 1000
        nom = np.median(dt); g = dt > 2.5 * nom
        S["gaps"][name] = {"nominal_ms": round(float(nom), 2), "gaps": int(g.sum()), "gap_ms_median": round(float(np.median(dt[g])), 1) if g.any() else 0,
                           "gap_ms_max": round(float(dt.max()), 1), "lost_pct": round(float(100 * (dt[g] - nom).sum() / dt.sum()), 2),
                           "gaps_per_min": round(float(g.sum() / (dt.sum() / 60000)), 1)}
        ax[0].hist(dt, bins=np.logspace(0, 2.2, 60), color=col, alpha=.6, label=name)
        tt = df_.t.to_numpy()[1:] if "t" in df_ else df_.hub_us.to_numpy()[1:] / 1e6
        ax[1].plot(tt[g] - t0, dt[g], ".", ms=3, color=col, label=name)
    ax[0].set_xscale("log"); ax[0].set_yscale("log"); ax[0].set_xlabel("inter-sample interval (ms)"); ax[0].set_ylabel("count"); ax[0].legend(fontsize=6)
    ax[1].axvspan(0, t1 - t0, color="#2a9d55", alpha=.08, label="run"); ax[1].set_xlabel("time from run start (s)"); ax[1].set_ylabel("gap length (ms)")
    ax[1].legend(fontsize=6)
    fig.suptitle("Sample gaps: LittleFS 4 KB block write / flash erase stalls", fontsize=8)
    fig.tight_layout(); fig.savefig(out / "fig_gaps.png"); plt.close(fig)

    S["run_window_hub_s"] = [round(t0, 2), round(t1, 2), round(t1 - t0, 1)]
    json.dump(S, open(out / "figs_summary.json", "w"), indent=1)
    print(json.dumps(S, indent=1))


if __name__ == "__main__":
    main(sys.argv[1])
