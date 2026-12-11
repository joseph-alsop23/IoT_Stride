#!/usr/bin/env python3
"""Decode a Stride session (raw .bin logs) into CSV, with every sample on the hub clock and in UTC.

Usage:  python decode_session.py data/20261209-101530
Expects <session>/<role>/{meta.json, imu.bin, mag.bin, fsr_edges.bin, beacons.bin, marks.bin}
(as written by fetch_session.py). Writes <session>/<role>/*.csv and <session>/sync_report.json.

Clock model: each shin logs (local_us, hub_us) for every 1 Hz beacon. A straight-line fit
hub_us = a * local_us + b gives the offset and crystal drift; the fit residual is the sync accuracy.
Hub time -> UTC uses the hub's NTP (or web-app) time captured at "new session".
"""
import csv
import json
import pathlib
import struct
import sys
import zlib

import numpy as np

BLOCK = 4096
HDR = struct.Struct("<IBBHIHHqII")  # magic, stream, role, recSize, seq, count, flags, t0Us, crc, reserved
MAGIC = 0x31424D53
REC = {
    "imu.bin": (struct.Struct("<Hhhhhhh H".replace(" ", "")), True, ["ax_mg", "ay_mg", "az_mg", "gx_dps10", "gy_dps10", "gz_dps10", "fsr"]),
    "mag.bin": (struct.Struct("<Hhhh"), True, ["mx_ut10", "my_ut10", "mz_ut10"]),
    "fsr_edges.bin": (struct.Struct("<qHBB"), False, ["fsr", "rising", "_"]),
    "beacons.bin": (struct.Struct("<qqIb3x"), False, ["hub_us", "seq", "rssi"]),
    "marks.bin": (struct.Struct("<q24s"), False, ["label"]),
}


def read_blocks(path):
    """Read a log file as 4 KB blocks and keep the valid ones.

    A block is valid if its magic matches and its CRC-32 (computed with the CRC field zeroed) is
    correct. Returns ([(seq, t0_us, rec_size, count, body_bytes), ...], number_of_bad_blocks).
    """
    data = path.read_bytes()
    good, bad = [], 0
    for off in range(0, len(data) - BLOCK + 1, BLOCK):
        blk = bytearray(data[off:off + BLOCK])
        magic, stream, role, rec_size, seq, count, flags, t0, crc, _ = HDR.unpack_from(blk, 0)
        if magic != MAGIC:
            bad += 1
            continue
        struct.pack_into("<I", blk, 24, 0)
        if zlib.crc32(bytes(blk)) & 0xFFFFFFFF != crc:
            bad += 1
            continue
        good.append((seq, t0, rec_size, count, bytes(blk[HDR.size:])))
    good.sort(key=lambda b: b[0])
    return good, bad


def decode(path):
    """Decode one stream file into a DataFrame using the record layout in REC.

    Delta streams (IMU, magnetometer) rebuild absolute times from the block start time plus the
    cumulative per-record time deltas; event streams carry their own absolute times.
    """
    st, delta, cols = REC[path.name]
    blocks, bad = read_blocks(path)
    rows = []
    for seq, t0, rec_size, count, body in blocks:
        t = t0
        for i in range(count):
            v = st.unpack_from(body, i * rec_size)
            if delta:
                t += v[0]
                rows.append([t] + list(v[1:]))
            else:
                rows.append(list(v))
    return rows, cols, bad, len(blocks)


def main(sdir):
    """Decode every node folder of a session to CSV and fit each shin's clock to the hub.

    The beacon fit keeps the least-delayed 30 % of beacons and refits four times (upper envelope), so
    the always-positive radio delays do not bias the offset. Writes sync_report.json with the fit,
    drift and delay statistics.
    """
    sdir = pathlib.Path(sdir)
    report = {"session": sdir.name, "roles": {}}
    hub_meta = json.loads((sdir / "hub" / "meta.json").read_text()) if (sdir / "hub" / "meta.json").exists() else {}
    utc0, hub0 = hub_meta.get("utcMsAtHubUs"), hub_meta.get("hubUs")
    for rdir in sorted(p for p in sdir.iterdir() if p.is_dir()):
        role = rdir.name
        info = {}
        fit = (1.0, 0.0)  # hub_us = a*local + b ; identity for the hub
        if role != "hub" and (rdir / "beacons.bin").exists():
            b, _, bad, _ = decode(rdir / "beacons.bin")
            if len(b) >= 3:
                local = np.array([r[0] for r in b], float)
                hub = np.array([r[1] for r in b], float)
                # minimum-delay filtering. A beacon stamped hub_us arrives `delay` later, so
                # hub_us = a*local + c - delay: delayed beacons sit BELOW the line. Iterate the fit on the
                # upper envelope (least-delayed 30 %), so queueing/flash-stall delays cannot bias the mapping.
                keep = np.ones(len(hub), bool)
                for _ in range(4):
                    a, c = np.polyfit(local[keep], hub[keep], 1)
                    res_all = hub - (a * local + c)
                    keep = res_all >= np.percentile(res_all, 70)
                res = hub[keep] - (a * local[keep] + c)
                fit = (a, c)
                seqs = [r[2] for r in b]
                info["beacons"] = {"received": len(b), "expected": int(max(seqs) - min(seqs) + 1),
                                   "reception_pct": round(100 * len(b) / (max(seqs) - min(seqs) + 1), 1),
                                   "drift_ppm": round((a - 1) * 1e6, 2),
                                   "residual_ms_std": round(float(np.std(res)) / 1000, 3),
                                   "residual_ms_p95": round(float(np.percentile(np.abs(res), 95)) / 1000, 3),
                                   "delay_ms_median_all": round(float(np.median(-res_all)) / 1000, 3),
                                   "delay_ms_p95_all": round(float(np.percentile(-res_all, 95)) / 1000, 3)}
        for name in ["imu.bin", "mag.bin", "fsr_edges.bin", "beacons.bin", "marks.bin"]:
            p = rdir / name
            if not p.exists() or p.stat().st_size == 0:
                continue
            rows, cols, bad, nblk = decode(p)
            out = p.with_suffix(".csv")
            with out.open("w", newline="") as f:
                w = csv.writer(f)
                w.writerow(["local_us", "hub_us", "utc_ms"] + [c for c in cols if c != "_"])
                for r in rows:
                    hub_us = fit[0] * r[0] + fit[1]
                    utc = utc0 + (hub_us - hub0) / 1000 if utc0 is not None else ""
                    vals = [x.split(b"\0")[0].decode() if isinstance(x, bytes) else x for x in r[1:]]
                    vals = [v for v, c in zip(vals, cols) if c != "_"]
                    w.writerow([r[0], round(hub_us), round(utc, 1) if utc != "" else ""] + vals)
            info[name] = {"records": len(rows), "blocks": nblk, "bad_blocks": bad}
            if name == "imu.bin" and len(rows) > 2:
                dts = np.diff([r[0] for r in rows])
                info[name].update({"rate_hz": round(1e6 / float(np.median(dts)), 1),
                                   "gaps_over_20ms": int((dts > 20000).sum()),
                                   "duration_s": round((rows[-1][0] - rows[0][0]) / 1e6, 1)})
        report["roles"][role] = info
        print(role, json.dumps(info, indent=1))
    (sdir / "sync_report.json").write_text(json.dumps(report, indent=1))
    print(f"\nWrote CSVs and {sdir / 'sync_report.json'}")


if __name__ == "__main__":
    if len(sys.argv) != 2:
        sys.exit(__doc__)
    main(sys.argv[1])
