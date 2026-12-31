"""Build a site from synthetic photographs with a frozen engine.

    python packaging/smoke_build.py <terminus-engine> [<hugin bin folder>]

Fails unless the engine, its own frozen child environment and Hugin together turn
overlapping views of one made-up scene into a panorama and a horizon.
"""

import os
import subprocess
import sys
import tempfile

import numpy as np
from PIL import Image

HFOV = 65.0
W, H = 1200, 900


def scene():
    """A 360 x 180 degree picture: blue sky over ground full of distinct blobs."""
    rng = np.random.default_rng(7)
    h, w = 1800, 3600
    img = np.empty((h, w, 3), np.uint8)
    img[:] = (110, 160, 230)
    img[800:] = (90, 80, 50)
    for _ in range(9000):
        x, y, r = rng.integers(0, w), rng.integers(815, h - 15), rng.integers(3, 14)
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
        site = os.path.join(tmp, "a site")  # a space, as in many Windows user folders
        os.makedirs(os.path.join(site, "photos"))
        exif = Image.Exif()
        ifd = exif.get_ifd(0x8769)
        ifd[0xA405] = round(18 / np.tan(np.radians(HFOV / 2)))  # focal length, 35 mm film
        ifd[0x920A] = float(ifd[0xA405])
        img = scene()
        for i, az in enumerate((100, 130, 160, 190)):
            path = os.path.join(site, "photos", f"p{i}.jpg")
            Image.fromarray(view(img, az, 0)).save(path, quality=95, exif=exif)
        cmd = [os.path.abspath(engine), "--pipeline", site]
        if hugin:
            cmd += ["--hugin", os.path.abspath(hugin)]
        # The engine exits when its stdin closes, so hold the pipe open.
        with subprocess.Popen(cmd, stdin=subprocess.PIPE) as p:
            code = p.wait(timeout=600)
        assert code == 0, f"the engine exited with {code}"
        for name in ("equirect.png", "photo_mask.yaml", "horizon.yaml"):
            assert os.path.getsize(os.path.join(site, name)) > 0, name
        with open(os.path.join(site, "horizon.yaml")) as fh:
            assert "heuristic" in fh.read(), "the installer must not carry the SegFormer backend"
    print("smoke build: ok")


if __name__ == "__main__":
    main(*sys.argv[1:])
