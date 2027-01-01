"""Plate solving with the scope's own solver, against scripted replies. No hardware."""

from argparse import Namespace

import numpy as np
import pytest

from terminus import cli
from terminus.client import Seestar, SeestarError, jnow_to_icrs
from terminus.sweep import Sky, ang_sep

SOLVED = {"state": "complete", "ra_dec": [5.635809, 34.182613], "duration_ms": 3325}
NO_DATA = {"error": "no solve data", "code": 215}

# What an S50 really answered on 2027-01-01 with M97 in view: the stack's earlier solve, then
# start_solve's as it first said "complete", and a second later, after another start_solve.
EARLIER = {
    "ra_dec": [11.271546, 54.899135],
    "fov": [0.714028, 1.269063],
    "focal_len": 251.384537,
    "angle": 0.339005,
    "image_id": 921,
    "state": "complete",
    "star_number": 1189,
    "duration_ms": 3302,
}
FINAL = {
    "ra_dec": [11.27219, 54.857846],
    "fov": [0.714177, 1.269025],
    "focal_len": 251.392136,
    "angle": 0.445999,
    "image_id": 65535,
    "state": "complete",
    "star_number": 1135,
    "duration_ms": 3331,
}
NOT_FINAL = FINAL | {"angle": 179.554001, "duration_ms": 0}
PA_IDLE = {
    "state": "idle",
    "state_code": 0,
    "auto_move": True,
    "auto_update": False,
    "paused": True,
}


def native(monkeypatch, before, after=(), start=None):
    """A native link. get_solve_result replies `before`, then `after` in turn once solving starts."""
    monkeypatch.setattr("terminus.client.time.sleep", lambda s: None)
    sc, after = Seestar.__new__(Seestar), list(after)
    sc.sent = []

    def call(method, params=None):
        sc.sent.append(method)
        if method == "start_solve":
            return start or {"result": 0, "code": 0}
        assert method == "get_solve_result"
        if "start_solve" not in sc.sent:
            return before
        return after.pop(0) if len(after) > 1 else after[0]

    sc.call = call
    return sc


def ok(result):
    return {"result": result, "code": 0}


def test_a_solve_waits_for_the_answer_and_converts_it_from_jnow(monkeypatch):
    solving = ok({"state": "solving", "ra_dec": [1.0, 1.0], "duration_ms": 900})
    nowhere = ok({"state": "complete", "duration_ms": 900})
    sc = native(monkeypatch, NO_DATA, [NO_DATA, {"timeout": "x"}, solving, nowhere, ok(SOLVED)])
    assert np.allclose(sc.solve(), jnow_to_icrs(*SOLVED["ra_dec"]), atol=1e-5)
    assert sc.sent[:2] == ["get_solve_result", "start_solve"]  # the old answer is read first


def test_the_previous_result_is_not_taken_for_the_new_one(monkeypatch):
    new = SOLVED | {"ra_dec": [6.0, 30.0]}
    sc = native(monkeypatch, ok(SOLVED), [{"timeout": "x"}, ok(SOLVED), ok(new)])
    assert np.allclose(sc.solve(), jnow_to_icrs(6.0, 30.0), atol=1e-5)


def test_the_same_answer_twice_counts_once_a_new_solve_was_seen(monkeypatch):
    sc = native(monkeypatch, ok(SOLVED), [ok({"state": "solving"}), ok(SOLVED)])
    assert np.allclose(sc.solve(), jnow_to_icrs(*SOLVED["ra_dec"]), atol=1e-5)


def test_a_real_solve_is_read_once_it_is_final_and_lands_on_its_target(monkeypatch):
    replies = [NO_DATA, NO_DATA, ok(NOT_FINAL), ok(NOT_FINAL), ok(FINAL)]
    sc = native(monkeypatch, ok(EARLIER), replies)
    ra, dec = sc.solve()
    assert sc.sent.count("get_solve_result") == 6  # the one before the start, then all five
    # M97, the target, in J2000. As if the answer were J2000 already it would be 0.27 deg off.
    assert ang_sep(ra * 15, dec, 11.24659 * 15, 55.019) < 0.1


def test_a_result_that_never_becomes_final_is_not_used(monkeypatch):
    with pytest.raises(SeestarError, match="no plate solve"):
        native(monkeypatch, NO_DATA, [ok(NOT_FINAL)]).solve(timeout=0.05)


@pytest.mark.parametrize(
    "before, why",
    [
        ({"timeout": "get_solve_result"}, "last solved"),
        ({"error": "fail to operate", "code": 207}, "last solved"),
        (ok({"state": "solving"}), "already"),
        (ok(NOT_FINAL), "already"),  # it turned into FINAL after the next start_solve
    ],
)
def test_no_solve_starts_while_old_and_new_cannot_be_told_apart(monkeypatch, before, why):
    sc = native(monkeypatch, before, [ok(SOLVED)])
    with pytest.raises(SeestarError, match=why):
        sc.solve()
    assert "start_solve" not in sc.sent


def test_the_same_failure_twice_is_told_as_a_failure(monkeypatch):
    """A stored failure is no solve in progress, and "no solve data" says it has been dropped."""
    failed = ok({"state": "fail", "star_number": 0, "duration_ms": 0})
    with pytest.raises(SeestarError, match="failed .0 stars"):
        native(monkeypatch, failed, [NO_DATA, failed]).solve()


def test_a_failed_refused_or_silent_solve_is_an_error(monkeypatch):
    with pytest.raises(SeestarError, match="failed .12 stars"):
        native(monkeypatch, NO_DATA, [ok({"state": "fail", "star_number": 12})]).solve()
    with pytest.raises(SeestarError, match="refused"):
        native(monkeypatch, NO_DATA, start={"error": "not supported", "code": 210}).solve()
    with pytest.raises(SeestarError, match="no plate solve"):
        native(monkeypatch, ok(SOLVED), [ok(SOLVED)]).solve(timeout=0.05)


def test_no_polar_error_is_not_confused_with_an_unread_one():
    sc = Seestar.__new__(Seestar)
    sc.call = lambda m: ok({"pa_error": {"total": 1.79, "x": -1.75, "y": 0.39}})
    assert sc.polar_error() == (1.79, -1.75, 0.39)
    sc.call = lambda m: ok(PA_IDLE)
    assert sc.polar_error() is None
    sc.call = lambda m: {"timeout": m}
    with pytest.raises(SeestarError, match="did not report"):
        sc.polar_error()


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
    assert "az +2.00, alt -1.00" in out and "off by 1.79 deg (x -1.75, y +0.39)" in out
    assert "star" in sc.views and sc.views[-1] == "stop"


def test_preflight_without_the_flag_leaves_the_view_alone(preflight, capsys):
    sky, run = preflight
    for flags in ({"solve": False}, {"dry_run": True}):
        sc = Scope(sky)
        run(sc, **flags)
        assert not sc.views and "pointing error" not in capsys.readouterr().out


def test_an_unreadable_polar_error_does_not_cost_the_solve(preflight, monkeypatch, capsys):
    sky, run = preflight
    sc = Scope(sky)

    def unread():
        raise SeestarError("no answer")

    monkeypatch.setattr(sc, "polar_error", unread)
    run(sc)
    out = capsys.readouterr().out
    assert "could not be read (no answer)" in out and "pointing error here" in out


def test_a_failed_solve_stops_the_view_and_stays_the_reported_error(preflight, capsys):
    sky, run = preflight
    sc = Scope(sky, fail=True)

    def stop_view():
        sc.views.append("stop")
        if sc.views.count("stop") == 2:  # the first stop is set_channel's
            raise OSError("link lost")

    sc.stop_view = stop_view
    with pytest.raises(SeestarError, match="plate solve failed"):
        run(sc)
    assert sc.views == ["stop", "star", "stop"] and "link lost" in capsys.readouterr().err


def test_the_command_line_flag_reaches_the_solve(preflight, monkeypatch, capsys):
    sky, _ = preflight
    sweep = {"sun_cone_deg": 30, "az_step": 90, "alt_min": 0, "alt_max": 60}
    sc = Scope(sky)
    sc.close = lambda: None
    monkeypatch.setattr(cli, "load_config", lambda path: {"host": "h", "sweep": sweep})
    monkeypatch.setattr(cli, "_connect", lambda cfg: sc)
    cli.main(["preflight"])
    assert not sc.views
    cli.main(["preflight", "--solve"])
    assert "pointing error here" in capsys.readouterr().out


def test_a_mount_that_reports_no_position_gives_no_error_figure(preflight, capsys):
    sky, run = preflight
    silent, lost = Scope(sky), Scope(sky)
    silent.equ_coord = lambda: None
    with pytest.raises(SeestarError, match="arm open"):
        run(silent)
    for answers in ([lost.said, lost.said, None], [lost.said, None, lost.said]):
        lost.equ_coord = lambda left=answers: left.pop(0)
        with pytest.raises(SeestarError, match="nothing to compare"):
            run(lost)
    assert "pointing error here" not in capsys.readouterr().out


def test_preflight_over_alpaca_says_solving_needs_the_native_link(preflight):
    sky, run = preflight

    class AlpacaLike:
        is_eq_mode, equ_coord = (lambda self: True), (lambda self: sky.altaz_to_radec(120, 50))

    with pytest.raises(SeestarError, match="native link"):
        run(AlpacaLike())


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
