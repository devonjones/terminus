"""Build a site from synthetic photographs with a frozen engine.

    python packaging/smoke_build.py <terminus-engine> [<hugin bin folder>]

Fails unless the engine, its own frozen child environment and Hugin together turn
overlapping views of one made-up scene into a panorama and a horizon. On Windows
the engine starts with no console, as the app starts it, and nothing it runs may
open a console window.
"""

import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request

import numpy as np
import yaml
from PIL import Image

HFOV = 65.0
W, H = 1200, 900
SKYLINE = 10  # degrees up, where the made-up ground meets the sky


def scene():
    """A 360 x 180 degree picture: blue sky over ground full of distinct blobs."""
    rng = np.random.default_rng(7)
    h, w = 1800, 3600
    img = np.empty((h, w, 3), np.uint8)
    img[:] = (110, 160, 230)
    top = (90 - SKYLINE) * 10
    img[top:] = (90, 80, 50)
    for _ in range(9000):
        x, y, r = rng.integers(0, w), rng.integers(top + 15, h - 15), rng.integers(3, 14)
        img[y - r : y + r, max(0, x - r) : x + r] = rng.integers(20, 200, 3)
    return img


def view(img, az, alt):
    """A rectilinear photograph of the scene, looking at (az, alt)."""
    f = W / 2 / np.tan(np.radians(HFOV / 2))
    x, y = np.meshgrid(np.arange(W) - W / 2 + 0.5, H / 2 - 0.5 - np.arange(H))
    a = np.radians(alt)
    north, up = f * np.cos(a) - y * np.sin(a), f * np.sin(a) + y * np.cos(a)
    lon = np.degrees(np.arctan2(x, north)) + az
    lat = np.degrees(np.arctan2(up, np.hypot(x, north)))
    rows = np.clip((90 - lat) * 10, 0, img.shape[0] - 1).astype(int)
    return img[rows, (lon * 10).astype(int) % img.shape[1]]


def consoles():
    """The titles of the visible console windows, by handle. Windows only."""
    found = {}
    if os.name != "nt":
        return found
    import ctypes
    from ctypes import wintypes

    user32 = ctypes.windll.user32

    def each(hwnd, _):
        hwnd, text = wintypes.HWND(hwnd), ctypes.create_unicode_buffer(256)
        user32.GetClassNameW(hwnd, text, 256)
        ours = text.value in ("ConsoleWindowClass", "CASCADIA_HOSTING_WINDOW_CLASS")
        if ours and user32.IsWindowVisible(hwnd):
            user32.GetWindowTextW(hwnd, text, 256)
            found[hwnd.value] = text.value
        return True

    user32.EnumWindows(ctypes.WINFUNCTYPE(ctypes.c_bool, wintypes.HWND, wintypes.LPARAM)(each), 0)
    return found


def build(engine, photos):
    """Have a running engine build a site of the photos. Returns its console windows."""
    timer = threading.Timer(120, engine.kill)  # an engine that never says hello
    timer.start()
    hello = engine.stdout.readline()
    timer.cancel()
    assert hello, "the engine did not start"
    hi = json.loads(hello)

    def call(path, body=None):
        req = urllib.request.Request(
            f"http://127.0.0.1:{hi['port']}{path}",
            body and json.dumps(body).encode(),
            {"Authorization": f"Bearer {hi['token']}", "Content-Type": "application/json"},
        )
        with urllib.request.urlopen(req, timeout=60) as r:
            return json.load(r)

    before, opened = consoles(), {}
    job = call("/sites", {"photos": photos})["job"]
    end = time.time() + 600
    while job["status"] == "running":
        assert time.time() < end, "the build took more than 10 minutes"
        opened |= {k: v for k, v in consoles().items() if k not in before}
        time.sleep(0.02)
        job = call("/state")["job"]
    assert job["status"] == "done", f"{job['error']}\n" + "\n".join(job["log"])
    return list(opened.values())


def main(engine, hugin=None):
    with tempfile.TemporaryDirectory() as tmp:
        root = os.path.join(tmp, "a user あ")  # as in some Windows user folders
        os.mkdir(root)
        photos = []
        exif = Image.Exif()
        ifd = exif.get_ifd(0x8769)
        ifd[0xA405] = round(18 / np.tan(np.radians(HFOV / 2)))  # focal length, 35 mm film
        ifd[0x920A] = float(ifd[0xA405])
        img = scene()
        for i, az in enumerate((100, 130, 160, 190)):
            photos.append(os.path.join(root, f"é{i}.jpg"))
            Image.fromarray(view(img, az, 0)).save(photos[-1], quality=95, exif=exif)
        cmd = [os.path.abspath(engine), "--sites", os.path.join(root, "sites")]
        if hugin:
            # Beside the sites: the app installs under the same user folder.
            tools = shutil.copytree(
                os.path.dirname(os.path.abspath(hugin)), os.path.join(root, "a hugin")
            )
            cmd += ["--hugin", os.path.join(tools, "bin")]
        # The engine exits when its stdin closes, so hold the pipe open.
        detached = getattr(subprocess, "DETACHED_PROCESS", 0)
        pipe = subprocess.PIPE
        with subprocess.Popen(cmd, stdin=pipe, stdout=pipe, creationflags=detached) as p:
            try:
                opened = build(p, photos)
                p.stdin.close()
                code = p.wait(timeout=60)
            finally:
                p.kill()  # a hung engine: leaving the block would wait for it again
        assert code == 0, f"the engine exited with {code}"
        assert not opened, f"console windows opened: {opened}"
        (slug,) = os.listdir(os.path.join(root, "sites"))
        site = os.path.join(root, "sites", slug)
        with open(os.path.join(site, "photo_mask.yaml"), encoding="utf-8") as fh:
            backend = yaml.safe_load(fh)["meta"]["backend"]
        assert backend.startswith("heuristic"), f"read by {backend}: no SegFormer may ship"
        with open(os.path.join(site, "horizon.yaml"), encoding="utf-8") as fh:
            alts = [c["alt"] for c in yaml.safe_load(fh)["horizon"].values()]
        # Four views 30 degrees apart cover about 155, and the ground starts at SKYLINE.
        assert len(alts) > 130, f"only {len(alts)} columns"
        assert abs(np.median(alts) - SKYLINE) < 2, f"skyline read at {np.median(alts)} degrees"
    print("smoke build: ok")


if __name__ == "__main__":
    main(*sys.argv[1:])
