#!/usr/bin/env python3
"""Summarise a live_logger.py CSV: battery discharge + runtime estimate, Wi-Fi/ESP-NOW RSSI,
cloud write latency, link reliability. Writes <csv stem>_report.json and figures next to the CSV.

Usage: python live_report.py data/live_20261209_150000.csv [--cutoff-mv 3500]
"""
import argparse
import json
import pathlib

import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
import numpy as np
import pandas as pd

ROLES = {"hub": "Pelvis hub", "shinL": "Left shin", "shinR": "Right shin"}


def stats(x):
    """n, mean, SD, median and 95th percentile of a numeric column (None if empty)."""
    x = pd.to_numeric(x, errors="coerce").dropna()
    if x.empty:
        return None
    return {"n": int(x.size), "mean": round(float(x.mean()), 2), "std": round(float(x.std()), 2),
            "p50": round(float(x.median()), 2), "p95": round(float(x.quantile(.95)), 2),
            "p99": round(float(x.quantile(.99)), 2), "min": round(float(x.min()), 2), "max": round(float(x.max()), 2)}


def main():
    """Summarise a live_logger CSV: battery discharge and estimated runtime to the cut-off voltage per
    node, ESP-NOW and Wi-Fi RSSI, and Firebase write latency; also saves a summary figure.
    """
    ap = argparse.ArgumentParser()
    ap.add_argument("csv")
    ap.add_argument("--cutoff-mv", type=float, default=3500, help="usable-capacity cutoff for the runtime estimate")
    a = ap.parse_args()
    p = pathlib.Path(a.csv)
    d = pd.read_csv(p)
    t_h = (d.pc_utc_ms - d.pc_utc_ms.iloc[0]) / 3.6e6
    rep = {"file": p.name, "duration_h": round(float(t_h.iloc[-1]), 3), "rows": len(d)}

    # hub reachability: fraction of reads where the hub's last write was fresh
    age = pd.to_numeric(d.hub_age_s, errors="coerce")
    rep["hub_fresh_pct"] = round(100 * float((age < 8).mean()), 1)
    rep["cloud_write_latency_ms"] = stats(d.net_latencyMs)
    rep["wifi_rssi_dbm"] = stats(d.net_wifiRssi)

    fig, ax = plt.subplots(1, 3, figsize=(15, 4))
    for r, name in ROLES.items():
        mv = pd.to_numeric(d.get(f"{r}_battMv"), errors="coerce")
        if mv is None or mv.dropna().empty:
            continue
        ok = mv.notna() & (mv > 2500)
        node = {"batt_mv_start": float(mv[ok].iloc[0]), "batt_mv_end": float(mv[ok].iloc[-1])}
        # discharge slope over the last 80 % (skip the surface-charge drop right after unplugging)
        tt, vv = t_h[ok].to_numpy(), mv[ok].to_numpy()
        if tt.size > 20 and tt[-1] - tt[0] > 0.25:
            k = tt >= tt[0] + 0.2 * (tt[-1] - tt[0])
            slope, icpt = np.polyfit(tt[k], vv[k], 1)
            node["slope_mv_per_h"] = round(float(slope), 1)
            if slope < 0:
                node["est_hours_to_cutoff"] = round(float((a.cutoff_mv - vv[-1]) / slope + tt[-1]), 2)
        if r != "hub":
            node["espnow_rssi_dbm"] = stats(d[f"{r}_rssi"])
            node["status_age_ms"] = stats(d[f"{r}_ageMs"])
            br = pd.to_numeric(d[f"{r}_beaconsRx"], errors="coerce")
            sq = pd.to_numeric(d[f"{r}_lastBeaconSeq"], errors="coerce")
            m = br.notna() & sq.notna()
            if m.sum() > 2:
                db, ds = br[m].diff().clip(lower=0), sq[m].diff().clip(lower=0)
                good = ds > 0
                node["beacon_reception_pct"] = round(100 * float(db[good].sum() / ds[good].sum()), 2)
        drops = pd.to_numeric(d.get(f"{r}_drops"), errors="coerce")
        node["max_log_drops"] = int(drops.max()) if drops is not None and drops.notna().any() else 0
        rep[r] = node
        ax[0].plot(t_h[ok], mv[ok] / 1000, label=name)
        if r != "hub":
            ax[1].plot(t_h, pd.to_numeric(d[f"{r}_rssi"], errors="coerce"), ".", ms=2, label=f"{name} ESP-NOW")
    ax[1].plot(t_h, pd.to_numeric(d.net_wifiRssi, errors="coerce"), ".", ms=2, label="Hub Wi-Fi")
    lat = pd.to_numeric(d.net_latencyMs, errors="coerce").dropna()
    if not lat.empty:
        ax[2].hist(lat, bins=40)
    ax[0].set(xlabel="time (h)", ylabel="battery (V)", title="Battery")
    ax[1].set(xlabel="time (h)", ylabel="RSSI (dBm)", title="Radio")
    ax[2].set(xlabel="Firebase write latency (ms)", ylabel="count", title="Cloud latency")
    for x in ax[:2]:
        x.legend(fontsize=8)
        x.grid(alpha=.3)
    fig.tight_layout()
    fig.savefig(p.with_name(p.stem + "_report.png"), dpi=160)
    p.with_name(p.stem + "_report.json").write_text(json.dumps(rep, indent=1))
    print(json.dumps(rep, indent=1))


if __name__ == "__main__":
    main()
