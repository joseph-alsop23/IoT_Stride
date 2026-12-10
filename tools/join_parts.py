#!/usr/bin/env python3
"""Rebuild a node's log files from parts downloaded by hand from Firebase Storage.

Firebase console > Storage > raw/<session>/<node>/ : download every file (imu.bin.p000, imu.bin.p001, ...,
meta.json.p000, ...) into tools/data/<session>/<node>/ , then:

  py tools/join_parts.py tools/data/<session>/<node>

Each <name>.pNNN set is joined in order into <name> and the parts are moved to a parts/ subfolder.
Then decode as usual:  py tools/decode_session.py tools/data/<session>
"""
import pathlib, re, sys
from collections import defaultdict

d = pathlib.Path(sys.argv[1])
groups = defaultdict(list)
for f in d.iterdir():
    m = re.fullmatch(r"(.+)\.p(\d{3})", f.name)
    if m:
        groups[m.group(1)].append((int(m.group(2)), f))
if not groups:
    sys.exit("no *.pNNN parts found in " + str(d))
(d / "parts").mkdir(exist_ok=True)
for name, parts in sorted(groups.items()):
    parts.sort()
    idx = [i for i, _ in parts]
    if idx != list(range(len(idx))):
        print(f"WARNING {name}: parts {idx} are not 0..{len(idx) - 1}, a part is missing")
    data = b"".join(f.read_bytes() for _, f in parts)
    (d / name).write_bytes(data)
    for _, f in parts:
        f.rename(d / "parts" / f.name)
    print(f"{name}: {len(parts)} parts, {len(data)} bytes")
