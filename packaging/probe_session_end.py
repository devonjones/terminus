"""Windows: end the session under the app, as a shutdown does, and time the park.

    python packaging/probe_session_end.py [--after-close | --crash]

Run it from the repo root, after these in app/: npm ci, npx --no install-electron,
npm run build.

Sends the window WM_QUERYENDSESSION and, if it agrees, WM_ENDSESSION. A real
shutdown then also ends the engine after about 5 s, which this cannot do.

--crash starts a site build, which must open no console window, then kills the app's
main process: the engine must still park, then exit.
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


def consoles(user32):
    """The visible console windows: conhost's own, or Windows Terminal's."""
    found = set()

    def each(hwnd, _):
        name = ctypes.create_unicode_buffer(256)
        user32.GetClassNameW(wintypes.HWND(hwnd), name, 256)
        if user32.IsWindowVisible(wintypes.HWND(hwnd)) and name.value in (
            "ConsoleWindowClass",
            "CASCADIA_HOSTING_WINDOW_CLASS",
        ):
            found.add(hwnd)
        return True

    user32.EnumWindows(ctypes.WINFUNCTYPE(ctypes.c_bool, wintypes.HWND, wintypes.LPARAM)(each), 0)
    return found


def build_opens_console(user32, post):
    """Start a build (of one photo, so it soon fails) and watch for a console window."""
    before = consoles(user32)
    photo = os.path.abspath("app/e2e/fixtures/site-fixture/photos/frame.jpg")
    say("build:", post("/sites", {"photos": [photo]})[:160])
    end = time.time() + 10
    while time.time() < end:
        if new := consoles(user32) - before:
            say("console windows opened:", len(new))
            return True
        time.sleep(0.02)
    return False


def serving(url):
    try:
        socket.create_connection((url.hostname, url.port), timeout=2).close()
        return True
    except OSError:
        return False


def crash(app, url):
    """Kill only the app's main process. The engine must park the scope and then go."""
    asked = time.time()
    app.kill()
    app.wait(10)
    say("the app was killed; engine still serving:", serving(url))
    while time.time() - asked < STOW_S + 60 and "stowed" not in seen:
        time.sleep(0.1)
    say("seconds after the crash:", {k: round(seen[k] - asked, 1) for k in ("parking", "stowed") if k in seen})  # fmt: skip
    if "stowed" not in seen:
        say("RESULT: the engine did NOT park after the app crashed")
        return 1
    until(lambda: not serving(url), 30, "the engine to stop after its park")
    say("RESULT: the engine parked the scope after the app crashed, then stopped")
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
    exe = os.path.join("node_modules", "electron", "dist", "electron.exe")
    app = subprocess.Popen([os.path.join("app", exe), ".", "--dev"], cwd="app", **pipes)
    threading.Thread(target=follow, args=(app, "app"), daemon=True).start()
    try:
        until(lambda: os.path.exists(session), 90, "the app")
        hwnd = until(lambda: window(user32, app.pid), 30, "the window")
        time.sleep(1)
        with open(session, encoding="utf-8") as fh:
            s = json.load(fh)

        def post(path, body):
            req = urllib.request.Request(
                s["sidecar"] + path,
                json.dumps(body).encode(),
                {"Authorization": f"Bearer {s['token']}", "Content-Type": "application/json"},
            )
            with urllib.request.urlopen(req, timeout=60) as r:
                return r.read()

        say("linked:", post("/scope/connect", {"host": "127.0.0.1"})[:160])
        if "--crash" in sys.argv:
            opened = build_opens_console(user32, post)
            say("RESULT: a build opened a console window" if opened else "no console window opened")
            return crash(app, urllib.parse.urlparse(s["sidecar"])) or int(opened)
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
