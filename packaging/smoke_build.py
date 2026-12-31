"""Build a site from synthetic photographs with a frozen engine.

    python packaging/smoke_build.py <terminus-engine> [<hugin bin folder>]

Fails unless the engine, its own frozen child environment and Hugin together turn
overlapping views of one made-up scene into a panorama and a horizon.
"""

import os
import shutil
import subprocess
import sys
import tempfile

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


def main(engine, hugin=None):
    with tempfile.TemporaryDirectory() as tmp:
        site = os.path.join(tmp, "a site あ")  # as in some Windows user folders
        os.makedirs(os.path.join(site, "photos"))
        exif = Image.Exif()
        ifd = exif.get_ifd(0x8769)
        ifd[0xA405] = round(18 / np.tan(np.radians(HFOV / 2)))  # focal length, 35 mm film
        ifd[0x920A] = float(ifd[0xA405])
        img = scene()
        for i, az in enumerate((100, 130, 160, 190)):
            path = os.path.join(site, "photos", f"é{i}.jpg")
            Image.fromarray(view(img, az, 0)).save(path, quality=95, exif=exif)
        cmd = [os.path.abspath(engine), "--pipeline", site]
        if hugin:
            # Beside the site: the app installs under the same user folder.
            tools = shutil.copytree(os.path.dirname(os.path.abspath(hugin)), site + " hugin")
            cmd += ["--hugin", os.path.join(tools, "bin")]
        # The engine exits when its stdin closes, so hold the pipe open.
        with subprocess.Popen(cmd, stdin=subprocess.PIPE) as p:
            try:
                code = p.wait(timeout=600)
            finally:
                p.kill()  # a hung engine: leaving the block would wait for it again
        assert code == 0, f"the engine exited with {code}"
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
