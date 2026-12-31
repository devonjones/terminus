"""Windows: end the session under the app, as a shutdown does, and time the park.

    python packaging/probe_session_end.py [--after-close | --crash]

Run it from the repo root, after these in app/: npm ci, npx --no install-electron,
npm run build.

Sends the window WM_QUERYENDSESSION and, if it agrees, WM_ENDSESSION. A real
shutdown then also ends the engine after about 5 s, which this cannot do.

--crash kills the app's main process instead: the engine must still park, keep other
engines off the telescope meanwhile, then exit. It must not have opened a console.
"""

import ctypes
import json
import os
import socket
import subprocess
import sys
import threading
import time
import urllib.parse
import urllib.request
from ctypes import wintypes

from smoke_build import consoles

from terminus.client import SeestarError
from terminus.server.scope import claim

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


def serving(url):
    try:
        socket.create_connection((url.hostname, url.port), timeout=2).close()
        return True
    except OSError:
        return False


def claimed():
    """Whether an engine holds the telescope (app.getPath("userData")/sites)."""
    try:
        claim(os.path.join(os.environ["APPDATA"], "terminus", "sites")).close()
        return False
    except SeestarError:
        return True


def process_on(port):
    """A handle to the process that listens on a port."""
    ask = f"(Get-NetTCPConnection -State Listen -LocalPort {port}).OwningProcess"
    pid = subprocess.check_output(["powershell", "-NoProfile", "-Command", ask], timeout=60)
    handle = ctypes.windll.kernel32.OpenProcess(0x100000, False, int(pid))  # SYNCHRONIZE
    assert handle, f"cannot watch process {pid}"
    return handle


def crash(app, url):
    """Kill only the app's main process. The engine must park the scope and then go."""
    engine = process_on(url.port)
    asked = time.time()
    app.kill()
    app.wait(10)
    say("the app was killed; engine still serving:", serving(url))
    if not claimed():
        say("RESULT: another engine could have taken the telescope")
        return 1
    # The engine serves until it has parked, so once it is gone there is no more to see.
    while time.time() - asked < STOW_S + 60 and "stowed" not in seen and serving(url):
        time.sleep(0.5)
    time.sleep(1)  # for the mock's last line to arrive
    say("seconds after the crash:", {k: round(seen[k] - asked, 1) for k in ("parking", "stowed") if k in seen})  # fmt: skip
    if "stowed" not in seen:
        say("RESULT: the engine did NOT park after the app crashed")
        return 1
    if ctypes.windll.kernel32.WaitForSingleObject(engine, 30_000) or claimed():
        say("RESULT: the engine parked, but did not exit and let go of the telescope")
        return 1
    say("RESULT: the engine parked the scope after the app crashed, then exited")
    return 0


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
    before = consoles()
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
        if "--crash" in sys.argv:
            if new := {k: v for k, v in consoles().items() if k not in before}:
                say("RESULT: the engine opened a console window:", new)
                return 1
            return crash(app, urllib.parse.urlparse(s["sidecar"]))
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
