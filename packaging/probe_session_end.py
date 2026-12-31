"""Windows: end the session under the app, as a shutdown does, and time the park.

    python packaging/probe_session_end.py [--after-close]

Run it from the repo root, after these in app/: npm ci, npx --no install-electron,
npm run build.

Sends the window WM_QUERYENDSESSION and, if it agrees, WM_ENDSESSION. A real
shutdown then also ends the engine after about 5 s, which this cannot do.
"""

import ctypes
import json
import os
import subprocess
import sys
import threading
import time
import urllib.request
from ctypes import wintypes

STOW_S = 20
T0 = time.time()
seen = {}


def say(*a):
    print(f"[{time.time() - T0:6.1f}]", *a, flush=True)


def follow(p, name):
    for line in p.stdout:
        say(f"{name}: {line.rstrip()}")
        for word in ("ready", "parking", "stowed"):
            if line.startswith(f"mock scope: {word}"):
                seen[word] = time.time()


def until(test, seconds, what):
    end = time.time() + seconds
    while time.time() < end:
        if v := test():
            return v
        time.sleep(0.2)
    raise SystemExit(f"gave up waiting for {what}")


def window(user32, pid):
    found = []

    def each(hwnd, _):
        owner = wintypes.DWORD()
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(owner))
        if owner.value == pid and user32.IsWindowVisible(hwnd):
            found.append(hwnd)
        return True

    user32.EnumWindows(ctypes.WINFUNCTYPE(ctypes.c_bool, wintypes.HWND, wintypes.LPARAM)(each), 0)
    return found[0] if found else None


def main():
    user32 = ctypes.WinDLL("user32")
    user32.SendMessageW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
    user32.SendMessageW.restype = ctypes.c_ssize_t
    user32.IsWindow.argtypes = [wintypes.HWND]
    user32.PostMessageW.argtypes = user32.SendMessageW.argtypes
    session = os.path.join(os.environ["APPDATA"], "terminus", "dev", "session.json")
    if os.path.exists(session):
        os.remove(session)
    pipes = {"stdout": subprocess.PIPE, "stderr": subprocess.STDOUT, "text": True}
    mock = subprocess.Popen([sys.executable, "packaging/mock_scope.py", str(STOW_S)], **pipes)
    threading.Thread(target=follow, args=(mock, "mock"), daemon=True).start()
    until(lambda: "ready" in seen, 20, "the mock scope")
    exe = os.path.join("node_modules", "electron", "dist", "electron.exe")
    app = subprocess.Popen([os.path.join("app", exe), ".", "--dev"], cwd="app", **pipes)
    threading.Thread(target=follow, args=(app, "app"), daemon=True).start()
    try:
        until(lambda: os.path.exists(session), 90, "the app")
        hwnd = until(lambda: window(user32, app.pid), 30, "the window")
        time.sleep(1)
        with open(session, encoding="utf-8") as fh:
            s = json.load(fh)
        req = urllib.request.Request(
            s["sidecar"] + "/scope/connect",
            json.dumps({"host": "127.0.0.1"}).encode(),
            {"Authorization": f"Bearer {s['token']}", "Content-Type": "application/json"},
        )
        with urllib.request.urlopen(req, timeout=60) as r:
            say("linked:", r.read()[:160])
        asked = time.time()
        if "--after-close" in sys.argv:  # close the window, then shut down during the park
            user32.PostMessageW(hwnd, 0x0010, 0, 0)  # WM_CLOSE
            time.sleep(3)
            if not user32.IsWindow(hwnd):  # and a window that is gone would answer 0
                raise SystemExit("RESULT: the window closed without waiting for the park")
        agreed = user32.SendMessageW(hwnd, 0x0011, 0, 0)  # WM_QUERYENDSESSION, shutdown
        say("WM_QUERYENDSESSION answered", agreed, "(1: go ahead, 0: wait)")
        if agreed:
            user32.SendMessageW(hwnd, 0x0016, 1, 0)  # WM_ENDSESSION
        gone = stowed = None
        while time.time() - asked < STOW_S + 60 and not (gone and stowed):
            gone = gone or (time.time() if app.poll() is not None else None)
            stowed = seen.get("stowed")
            time.sleep(0.1)
        rel = {k: v and round(v - asked, 1) for k, v in (
            ("app gone", gone), ("park started", seen.get("parking")), ("stowed", stowed))}  # fmt: skip
        say("seconds after the shutdown began:", rel)
        ok = bool(stowed and gone and not agreed and gone >= stowed)
        say("RESULT:", "the app held the shutdown until the scope was parked" if ok else
            "the app did NOT hold the shutdown for the park")  # fmt: skip
        return 0 if ok else 1
    finally:
        for p in (app, mock):
            if p.poll() is None:
                subprocess.run(["taskkill", "/T", "/F", "/PID", str(p.pid)], capture_output=True)


if __name__ == "__main__":
    sys.exit(main())
