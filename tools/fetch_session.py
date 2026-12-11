#!/usr/bin/env python3
"""Download a Stride session from Firebase Storage, reassemble the 256 KB parts and verify MD5s.

Setup once: Firebase console > Project settings > Service accounts > Generate new private key
            -> save as tools/service-account.json (never commit it). pip install firebase-admin numpy
Usage:  python fetch_session.py --list
        python fetch_session.py 20261209-101530          (writes data/20261209-101530/<role>/...)
Then:   python decode_session.py data/20261209-101530
"""
import argparse
import base64
import hashlib
import json
import pathlib
import re
from collections import defaultdict

import firebase_admin
from firebase_admin import credentials, storage

HERE = pathlib.Path(__file__).resolve().parent


def init(bucket_name):
    """Initialise the Firebase Admin SDK from tools/service-account.json and return the Storage bucket."""
    key = HERE / "service-account.json"
    cred = credentials.Certificate(str(key))
    project = json.loads(key.read_text())["project_id"]
    firebase_admin.initialize_app(cred, {"storageBucket": bucket_name or f"{project}.firebasestorage.app"})
    return storage.bucket()


def main():
    """Command line: list sessions in Cloud Storage, or download one session's raw parts."""
    ap = argparse.ArgumentParser()
    ap.add_argument("session", nargs="?")
    ap.add_argument("--list", action="store_true")
    ap.add_argument("--bucket", default=None, help="defaults to <project>.firebasestorage.app")
    ap.add_argument("--out", default=str(HERE / "data"))
    a = ap.parse_args()
    b = init(a.bucket)
    if a.list or not a.session:
        sessions = sorted({blob.name.split("/")[1] for blob in b.list_blobs(prefix="raw/")})
        print("\n".join(sessions) or "no sessions")
        return
    parts = defaultdict(list)
    for blob in b.list_blobs(prefix=f"raw/{a.session}/"):
        m = re.match(rf"raw/{a.session}/([^/]+)/(.+)\.p(\d+)$", blob.name)
        if m:
            parts[(m.group(1), m.group(2))].append((int(m.group(3)), blob))
    if not parts:
        raise SystemExit("No raw files for that session.")
    for (role, fname), lst in sorted(parts.items()):
        lst.sort(key=lambda x: x[0])
        data = bytearray()
        for i, blob in lst:
            chunk = blob.download_as_bytes()
            if blob.md5_hash and base64.b64encode(hashlib.md5(chunk).digest()).decode() != blob.md5_hash:
                raise SystemExit(f"MD5 mismatch in {blob.name}")
            data += chunk
        out = pathlib.Path(a.out) / a.session / role / fname
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_bytes(data)
        print(f"{role}/{fname}: {len(lst)} parts, {len(data) / 1024:.0f} KB")
    for blob in b.list_blobs(prefix=f"context/{a.session}/"):
        out = pathlib.Path(a.out) / a.session / "context" / blob.name.split("/")[-1]
        out.parent.mkdir(parents=True, exist_ok=True)
        blob.download_to_filename(str(out))
        print(f"context/{out.name}")
    print(f"\nNext: python decode_session.py {pathlib.Path(a.out) / a.session}")


if __name__ == "__main__":
    main()
