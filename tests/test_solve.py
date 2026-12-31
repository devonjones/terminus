"""Plate solving with the scope's own solver, against scripted replies. No hardware."""

from argparse import Namespace

import numpy as np
import pytest

from terminus import cli
from terminus.client import Seestar, SeestarError, jnow_to_icrs
from terminus.sweep import Sky

SOLVED = {"state": "complete", "ra_dec": [5.635809, 34.182613], "duration_ms": 3325}


def native(monkeypatch, results, start=None):
    """A native link whose get_solve_result gives `results` in turn, then the last one again."""
    monkeypatch.setattr("terminus.client.time.sleep", lambda s: None)
    sc, results = Seestar.__new__(Seestar), list(results)

    def call(method, params=None):
        if method == "start_solve":
            return start or {"result": 0, "code": 0}
        assert method == "get_solve_result"
        r = results.pop(0) if len(results) > 1 else results[0]
        return {"result": r, "code": 0} if r else {"error": "no solve data", "code": 215}

    sc.call = call
    return sc


def test_a_solve_waits_for_the_answer_and_converts_it_from_jnow(monkeypatch):
    sc = native(monkeypatch, [None, None, {"state": "solving", "star_number": 57}, SOLVED])
    assert np.allclose(sc.solve(), jnow_to_icrs(*SOLVED["ra_dec"]), atol=1e-5)


def test_the_previous_result_is_not_taken_for_the_new_one(monkeypatch):
    new = SOLVED | {"ra_dec": [6.0, 30.0]}
    sc = native(monkeypatch, [SOLVED, SOLVED, SOLVED, new])
    assert np.allclose(sc.solve(), jnow_to_icrs(6.0, 30.0), atol=1e-5)


def test_the_same_answer_twice_counts_once_a_new_solve_was_seen(monkeypatch):
    sc = native(monkeypatch, [SOLVED, {"state": "solving"}, SOLVED])
    assert np.allclose(sc.solve(), jnow_to_icrs(*SOLVED["ra_dec"]), atol=1e-5)


def test_a_failed_refused_or_silent_solve_is_an_error(monkeypatch):
    with pytest.raises(SeestarError, match="failed .12 stars"):
        native(monkeypatch, [None, {"state": "fail", "star_number": 12}]).solve()
    with pytest.raises(SeestarError, match="refused"):
        native(monkeypatch, [None], start={"error": "not supported", "code": 210}).solve()
    with pytest.raises(SeestarError, match="no plate solve"):
        native(monkeypatch, [SOLVED]).solve(timeout=0.05)


def test_the_polar_error_is_read_only_when_the_scope_has_one():
    sc = Seestar.__new__(Seestar)
    sc.call = lambda m: {"result": {"pa_error": {"total": 1.79, "x": -1.75, "y": 0.39}}}
    assert sc.polar_error() == (1.79, -1.75, 0.39)
    sc.call = lambda m: {"result": {"state": "idle"}}
    assert sc.polar_error() is None
    sc.call = lambda m: {"timeout": m}
    assert sc.polar_error() is None


class Scope:
    """Points at az 120 alt 50 by its own account; the stars say az 122 alt 49."""

    def __init__(self, sky, drift=0.0, fail=False):
        self.said, self.true = sky.altaz_to_radec(120, 50), sky.altaz_to_radec(122, 49)
        self.drift, self.fail, self.views = drift, fail, []

    def is_eq_mode(self):
        return True

    def equ_coord(self):
        ra, dec = self.said
        self.said = (ra + self.drift, dec)
        return ra, dec

    def polar_error(self):
        return (1.79, -1.75, 0.39)

    def start_view(self, mode):
        self.views.append(mode)

    def stop_view(self):
        self.views.append("stop")

    def solve(self):
        if self.fail:
            raise SeestarError("the plate solve failed")
        return self.true


@pytest.fixture
def preflight(monkeypatch):
    sky = Sky(40.0, -100.0)
    sky.sun = lambda when=None: (300.0, -30.0)
    monkeypatch.setattr(cli, "_sky", lambda sc, cfg: sky)
    monkeypatch.setattr("terminus.sweep.time.sleep", lambda s: None)
    sweep = {"sun_cone_deg": 30, "az_step": 90, "alt_min": 0, "alt_max": 60}

    def run(sc, **flags):
        args = Namespace(**({"solve": True, "dry_run": False} | flags))
        cli.cmd_preflight(sc, {"host": "h", "sweep": sweep}, args)

    return sky, run


def test_preflight_reports_the_error_as_sky_minus_mount(preflight, capsys):
    sky, run = preflight
    sc = Scope(sky)
    run(sc)
    out = capsys.readouterr().out
    assert "az +2.00, alt -1.00" in out and "off by 1.79 deg" in out
    assert "star" in sc.views and sc.views[-1] == "stop"


def test_preflight_without_the_flag_leaves_the_view_alone(preflight, capsys):
    sky, run = preflight
    for flags in ({"solve": False}, {"dry_run": True}):
        sc = Scope(sky)
        run(sc, **flags)
        assert not sc.views and "pointing error" not in capsys.readouterr().out


def test_preflight_stops_the_view_when_the_solve_fails(preflight):
    sky, run = preflight
    sc = Scope(sky, fail=True)
    with pytest.raises(SeestarError, match="failed"):
        run(sc)
    assert sc.views[-1] == "stop"


def test_preflight_will_not_solve_by_day_stowed_or_while_the_mount_drifts(preflight):
    sky, run = preflight
    with pytest.raises(SeestarError, match="tracking"):
        run(Scope(sky, drift=0.01))
    stowed = Scope(sky)
    stowed.said = (0.0, -90.0)
    with pytest.raises(SeestarError, match="arm open"):
        run(stowed)
    sky.sun = lambda when=None: (180.0, 5.0)
    day = Scope(sky)
    with pytest.raises(SeestarError, match="needs stars"):
        run(day)
    assert not stowed.views and not day.views
