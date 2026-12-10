#!/usr/bin/env python3
"""Copy the analysis pipeline into firebase/functions/stride_tools/ so the Cloud Function runs the same code.
Run before `firebase deploy --only functions` whenever a tool changes:  py tools/sync_functions.py"""
import pathlib, shutil
HERE = pathlib.Path(__file__).resolve().parent
DST = HERE.parent / "firebase" / "functions" / "stride_tools"
FILES = ["stride_server.py", "decode_session.py", "calibrate.py", "gait.py", "weather.py", "report_figs.py", "publish_run.py"]
DST.mkdir(exist_ok=True)
for f in FILES:
    shutil.copy2(HERE / f, DST / f)
(DST / "__init__.py").write_text("")
print("copied", len(FILES), "files ->", DST)
