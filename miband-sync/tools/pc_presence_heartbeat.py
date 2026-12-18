"""Lightweight Windows PC active/idle presence heartbeat for Mi Band 11 Desk Coach.

Privacy-minimal by design:
- Uses Win32 `GetLastInputInfo` for idle seconds since last keyboard/mouse input.
- Reads ONLY foreground executable basename (e.g. `Code.exe`) to detect video calls
  or lock screen (`LockApp.exe`). Never reads window titles, keystrokes, or screen content.
- Fails silently when NAS is unreachable (e.g. outside home LAN).

Usage:
  set MIBAND_NAS_URL=http://<YOUR_NAS_IP>:8788
  python pc_presence_heartbeat.py [--once] [--interval 60]
"""

from __future__ import annotations

import argparse
import ctypes
import ctypes.wintypes as wt
import json
import os
import socket
import sys
import time
import urllib.error
import urllib.request

MEETING_PROCS = frozenset({"zoom.exe", "teams.exe", "ms-teams.exe", "wemeetapp.exe", "tencentmeeting.exe"})
LOCK_PROCS = frozenset({"lockapp.exe", "logonui.exe"})


class _LASTINPUTINFO(ctypes.Structure):
    _fields_ = [("cbSize", wt.UINT), ("dwTime", wt.DWORD)]


def get_idle_seconds() -> int:
    if sys.platform != "win32":
        return 0
    lii = _LASTINPUTINFO()
    lii.cbSize = ctypes.sizeof(_LASTINPUTINFO)
    if not ctypes.windll.user32.GetLastInputInfo(ctypes.byref(lii)):
        return 0
    tick = ctypes.windll.kernel32.GetTickCount64() & 0xFFFFFFFF
    elapsed_ms = (tick - lii.dwTime) & 0xFFFFFFFF
    return int(elapsed_ms // 1000)


def get_foreground_exe() -> str:
    if sys.platform != "win32":
        return ""
    try:
        hwnd = ctypes.windll.user32.GetForegroundWindow()
        if not hwnd:
            return ""
        pid = wt.DWORD(0)
        ctypes.windll.user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        if not pid.value:
            return ""
        PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
        hproc = ctypes.windll.kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid.value)
        if not hproc:
            return ""
        try:
            buf = ctypes.create_unicode_buffer(512)
            size = wt.DWORD(512)
            if ctypes.windll.kernel32.QueryFullProcessImageNameW(hproc, 0, buf, ctypes.byref(size)):
                return os.path.basename(buf.value)
        finally:
            ctypes.windll.kernel32.CloseHandle(hproc)
    except Exception:
        return ""
    return ""


def is_workstation_locked(fg_exe: str) -> bool:
    if fg_exe.lower() in LOCK_PROCS:
        return True
    if sys.platform != "win32":
        return False
    try:
        hdesk = ctypes.windll.user32.OpenInputDesktop(0, False, 0x0100)
        if not hdesk:
            return True
        ctypes.windll.user32.CloseDesktop(hdesk)
        return False
    except Exception:
        return False


def build_heartbeat(host_name: str) -> dict:
    idle_sec = get_idle_seconds()
    fg = get_foreground_exe()
    locked = is_workstation_locked(fg)
    in_meeting = (not locked) and (fg.lower() in MEETING_PROCS)
    return {
        "host": host_name,
        "idleSec": idle_sec,
        "locked": locked,
        "active": (not locked) and (idle_sec < 300),
        "inMeeting": in_meeting,
        "app": fg,
    }


def _read_secret_file(path: str) -> str:
    if not path:
        return ""
    try:
        with open(path, "r", encoding="utf-8") as fh:
            return fh.read().strip()
    except OSError:
        return ""


def post_heartbeat(
    nas_url: str,
    payload: dict,
    token: str = "",
    bearer_token: str = "",
    timeout: float = 4.0,
) -> tuple[bool, str]:
    url = nas_url.rstrip("/") + "/api/pc-presence"
    headers = {"Content-Type": "application/json"}
    if bearer_token:
        headers["Authorization"] = f"Bearer {bearer_token}"
    if token:
        headers["X-Presence-Token"] = token
    req = urllib.request.Request(
        url,
        data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        headers=headers,
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return (200 <= resp.status < 300), resp.read().decode("utf-8", errors="replace")[:200]
    except Exception as exc:
        return False, str(exc)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Mi Band 11 Desk Coach Windows PC Presence Heartbeat")
    ap.add_argument("--nas-url", default=os.environ.get("MIBAND_NAS_URL", ""), help="NAS gateway URL (e.g. http://192.168.x.x:8780/_miband)")
    ap.add_argument("--token", default=os.environ.get("MIBAND_PRESENCE_TOKEN", ""), help="Optional X-Presence-Token")
    ap.add_argument("--bearer-token", default=os.environ.get("MIBAND_BEARER_TOKEN", ""), help="Unified gateway Authorization Bearer token")
    ap.add_argument("--bearer-token-file", default=os.environ.get("MIBAND_BEARER_TOKEN_FILE", ""), help="Path to local file containing unified gateway Owner Token")
    ap.add_argument("--host", default=os.environ.get("MIBAND_PC_HOST", socket.gethostname()), help="PC label")
    ap.add_argument("--interval", type=int, default=60, help="Heartbeat interval seconds (default 60)")
    ap.add_argument("--once", action="store_true", help="Send one heartbeat and exit")
    args = ap.parse_args(argv)

    if not args.nas_url:
        print("MIBAND_NAS_URL or --nas-url is required", file=sys.stderr)
        return 2

    bearer = (args.bearer_token or _read_secret_file(args.bearer_token_file)).strip()
    while True:
        hb = build_heartbeat(args.host)
        ok, detail = post_heartbeat(args.nas_url, hb, token=args.token, bearer_token=bearer)
        if args.once:
            print(json.dumps({"ok": ok, "sent": hb, "resp": detail}, ensure_ascii=False))
            return 0 if ok else 1
        time.sleep(max(15, args.interval))


if __name__ == "__main__":
    raise SystemExit(main())
