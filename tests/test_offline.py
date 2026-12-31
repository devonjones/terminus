"""A computer with no network must still know where the Sun is."""

import os
import subprocess
import sys

SCRIPT = """
import socket

def offline(*a, **k):
    raise socket.gaierror("offline")

socket.getaddrinfo = offline
from astropy.time import Time
from terminus import Sky, sweep
from terminus.alpaca import icrs_to_jnow

when = Time("2040-12-31T19:00:00")
Time.now = sweep._now = lambda: when  # so any bundled table is too old for astropy
sky = Sky(40.0, -105.0)
print(*sky.sun(), *sky.altaz_to_radec(90.0, 40.0), *icrs_to_jnow(5.0, 20.0))
"""


def test_the_sun_can_be_placed_offline_with_no_downloaded_data(tmp_path):
    (tmp_path / "astropy").mkdir()  # an empty cache: nothing was ever downloaded
    env = {**os.environ, "XDG_CACHE_HOME": str(tmp_path), "XDG_CONFIG_HOME": str(tmp_path)}
    r = subprocess.run(
        [sys.executable, "-W", "ignore", "-c", SCRIPT],
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert r.returncode == 0, r.stderr[-800:]
    az, alt, *_ = map(float, r.stdout.split())
    assert abs(az - 179.1) < 0.5 and abs(alt - 27.0) < 0.5, "midday, low in the south"
