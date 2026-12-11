#!/usr/bin/env python3
"""Download Stride sessions from the nodes over USB (no Wi-Fi or cloud needed).

Plug in one or more nodes (hub and/or shins) with USB, close the Arduino Serial Monitor and the
USB console page (only one program can hold a port), then:

    py tools/usb_download.py                 # every Stride node plugged in: list + download new sessions
    py tools/usb_download.py --port COM5     # one node
    py tools/usb_download.py --delete        # also free the node's flash once every file is CRC-verified
    py tools/usb_download.py --list          # only show what is stored
    py tools/usb_download.py --set-time      # set each node's clock to this laptop's (do this before a run)

Files land in tools/data/<session>/<role>/ exactly as decode_session.py expects; sessions where all
three roles are present are decoded automatically (add --no-decode to skip).
Requires: py -m pip install pyserial
"""
import argparse
import pathlib
import subprocess
import sys
import time
import zlib

import serial
from serial.tools import list_ports

HERE = pathlib.Path(__file__).resolve().parent
DATA = HERE / "data"
ESPRESSIF_VID = 0x303A


def readline(ser, timeout=5.0):
    """Read one line from the serial port, giving up after `timeout` seconds."""
    end = time.time() + timeout
    buf = b""
    while time.time() < end:
        c = ser.read(1)
        if not c:
            continue
        if c == b"\n":
            return buf.decode("utf-8", "replace").strip()
        buf += c
    return None


def wait_for(ser, prefixes, timeout=10.0):
    """Read lines until one starts with one of prefixes (others are status chatter); returns the line."""
    end = time.time() + timeout
    while time.time() < end:
        line = readline(ser, max(0.1, end - time.time()))
        if line is None:
            break
        if line.startswith("ERR,"):
            raise RuntimeError(line[4:])
        for p in prefixes:
            if line.startswith(p):
                return line
    raise TimeoutError(f"no reply starting with {prefixes}")


def send(ser, text):
    """Send one console command to the node."""
    ser.reset_input_buffer()
    ser.write((text + "\n").encode())
    ser.flush()


def ls(ser):
    """Ask the node for its role, stored sessions and free flash (the `ls` console command)."""
    send(ser, "ls")
    role, sessions, free = None, [], None
    while True:
        line = wait_for(ser, ("ROLE ", "SESS ", "FREE ", "LS_END"), 10)
        if line.startswith("ROLE "):
            role = line.split()[1]
        elif line.startswith("SESS "):
            _, sid, nf, nb, op = line.split()
            sessions.append({"sid": sid, "files": int(nf), "bytes": int(nb), "open": op == "1"})
        elif line.startswith("FREE "):
            _, fk, tk = line.split()
            free = (int(fk), int(tk))
        else:
            return role, sessions, free


def dump(ser, sid, outdir):
    """Download one session over USB with the `dump` command, checking each file's CRC-32."""
    send(ser, f"dump {sid}")
    outdir.mkdir(parents=True, exist_ok=True)
    got, total = [], 0
    t0 = time.time()
    while True:
        line = wait_for(ser, ("FILE ", "DUMP_END"), 30)
        if line.startswith("DUMP_END"):
            break
        _, name, size = line.split()
        size = int(size)
        data = bytearray()
        deadline = time.time() + 30 + size / 50_000
        while len(data) < size and time.time() < deadline:
            chunk = ser.read(min(65536, size - len(data)))
            data += chunk
        if len(data) != size:
            raise RuntimeError(f"{name}: got {len(data)} of {size} bytes")
        crc_line = wait_for(ser, ("CRC ",), 10)
        want = int(crc_line.split()[1], 16)
        have = zlib.crc32(bytes(data)) & 0xFFFFFFFF
        if have != want:
            raise RuntimeError(f"{name}: CRC mismatch (node {want:08x}, laptop {have:08x})")
        (outdir / name).write_bytes(data)
        got.append(name)
        total += size
    dt = time.time() - t0
    return got, total, dt


def ports(arg_port):
    """Serial ports to try: the one given, or every port with Espressif's USB vendor ID."""
    if arg_port:
        return [arg_port]
    found = [p.device for p in list_ports.comports() if p.vid == ESPRESSIF_VID]
    if not found:
        print("No Stride node found on USB. Plugged in? Is the Serial Monitor or console page holding the port?")
        print("Ports seen:", [f"{p.device} ({p.description})" for p in list_ports.comports()])
    return found


def main():
    """Command line: list or download sessions from every Stride node plugged in over USB, optionally
    setting its clock or deleting sessions after a verified download.
    """
    ap = argparse.ArgumentParser()
    ap.add_argument("--port")
    ap.add_argument("--list", action="store_true")
    ap.add_argument("--delete", action="store_true", help="remove a session from the node after a verified download")
    ap.add_argument("--set-time", action="store_true")
    ap.add_argument("--no-decode", action="store_true")
    a = ap.parse_args()
    touched = set()
    for dev in ports(a.port):
        try:
            ser = serial.Serial(dev, 115200, timeout=0.2)
        except serial.SerialException as e:
            print(f"{dev}: cannot open ({e}). Close the Serial Monitor / console page.")
            continue
        time.sleep(0.3)
        try:
            if a.set_time:
                send(ser, f"time {int(time.time() * 1000)}")
                print(f"{dev}: {wait_for(ser, ('TIME_OK',), 5)}")
            role, sessions, free = ls(ser)
            fr = f"{free[0] / 1024:.1f} of {free[1] / 1024:.1f} MB free" if free else ""
            print(f"\n{dev}: {role}  {len(sessions)} stored session(s)  {fr}")
            for s in sessions:
                print(f"   {s['sid']:<18} {s['files']} files  {s['bytes'] / 1024:8.1f} KB {'(OPEN: stop it first)' if s['open'] else ''}")
            if a.list:
                continue
            for s in sessions:
                if s["open"]:
                    continue
                out = DATA / s["sid"] / role
                names, total, dt = dump(ser, s["sid"], out)
                print(f"   downloaded {s['sid']} -> {out}  ({total / 1024:.0f} KB in {dt:.1f} s, "
                      f"{total / 1024 / max(dt, 1e-3):.0f} KB/s, CRC ok x{len(names)})")
                touched.add(s["sid"])
                if a.delete:
                    send(ser, f"rm {s['sid']}")
                    print("   " + wait_for(ser, ("RM_OK",), 10))
        except (RuntimeError, TimeoutError) as e:
            print(f"{dev}: ERROR {e}")
        finally:
            ser.close()
    if not a.no_decode:
        for sid in sorted(touched):
            sdir = DATA / sid
            roles = [d.name for d in sdir.iterdir() if d.is_dir() and (d / "imu.bin").exists()]
            if "hub" in roles and len(roles) >= 2:
                print(f"\nDecoding {sid} ({', '.join(sorted(roles))})")
                subprocess.run([sys.executable, str(HERE / "decode_session.py"), str(sdir)])
            else:
                print(f"\n{sid}: have {roles}; plug in the other node(s) and run again to decode")


if __name__ == "__main__":
    main()
