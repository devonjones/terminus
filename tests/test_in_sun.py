"""The telescope in direct sun: nothing within 90 deg of the Sun's azimuth (terminus-pt8).

Simulated mounts only. What is checked is where the mount goes, sampled here and not by the
planner's code. Devon's rule: 2026-10-05, and its one exception, turning away, 2027-01-01.
"""

import os
import sys
import types
from types import SimpleNamespace
from unittest.mock import MagicMock

import numpy as np
import pytest
from astropy import units as u
from astropy.time import Time
from test_scope_link import _closest_to_sun, _flown_paths, _Mount, _record_flight, _SloppyMount
from test_server import _sidecar_process, call
from test_server import serve as serve  # the fixture

import terminus
from terminus import cli, sweep
from terminus import server as server_module
from terminus.client import SeestarError
from terminus.server import scope as scopes
from terminus.sweep import (
    Pointer,
    PointingError,
    Sky,
    SunGuard,
    ang_sep,
    column_touches_sun,
    sun_clearance,
)

AFTERNOON = "2026-10-05T20:00:00Z"  # Sun az 204 alt 42
NOON = "2026-06-21T19:00:00Z"  # Sun az 178 alt 73
NIGHT = "2026-10-06T05:00:00Z"


def _off(az, sun_az):
    return np.abs((np.asarray(az) - sun_az + 180.0) % 360.0 - 180.0)


def _in_sun(monkeypatch, off, alt, when=AFTERNOON, mount=_Mount):
    """A pointer whose tube is `off` deg of azimuth from the Sun."""
    monkeypatch.setattr(sweep, "_now", lambda: Time(when))
    monkeypatch.setattr(sweep.time, "sleep", lambda s: None)
    sky = Sky(40.0, -105.0)
    start = sky.altaz_to_radec((sky.sun()[0] + off) % 360.0, alt)
    return Pointer(mount(tuple(map(float, start))), sky, 30.0, 5.0, in_sun=True)


def _az(ptr, off):
    return float((ptr.sky.sun()[0] + off) % 360.0)


def _seps(ptr, points):
    return [ang_sep(*ptr.sky.radec_to_altaz(*rd), *ptr.sky.sun()) for rd in points]


@pytest.mark.parametrize("sun", [(204.0, 42.0), (178.0, 73.0)])  # high: the cone reaches over
def test_the_ban_is_the_suns_half_of_the_sky_at_any_altitude(sun):
    for off in range(-180, 180, 7):
        for alt in range(-85, 90, 7):
            at = (sun[0] + off, alt)
            banned = abs(off) < 90 or ang_sep(*at, *sun) < 30
            assert (sun_clearance(*at, *sun, 30.0, True) < 30.0) is banned, at
            assert sun_clearance(*at, *sun, 30.0, False) == ang_sep(*at, *sun)


@pytest.mark.parametrize("off, alt", [(60, 20), (-85, 5), (89, 60), (0, 85), (10, -3)])
def test_a_target_on_the_suns_side_is_refused(monkeypatch, off, alt):
    ptr = _in_sun(monkeypatch, 150, 30)
    with pytest.raises(SunGuard, match="direct sun"):
        ptr.point_to(_az(ptr, off), alt)
    assert ptr.sc.gotos == []
    with pytest.raises(SunGuard, match="direct sun"):
        ptr.dry = True
        ptr.point_to(_az(ptr, off), alt)


@pytest.mark.parametrize("mount", [_Mount, _SloppyMount])
@pytest.mark.parametrize(
    "start, target",
    [((150, 30), (-150, 30)), ((110, 30), (-110, 30)), ((110, 75), (-110, 75))],
)
def test_no_part_of_a_slew_crosses_the_suns_side(monkeypatch, mount, start, target):
    ptr = _in_sun(monkeypatch, *start, mount=mount)
    flown = _record_flight(monkeypatch, ptr)
    az, alt = ptr.point_to(_az(ptr, target[0]), target[1])
    assert ang_sep(az, alt, _az(ptr, target[0]), target[1]) < 0.6
    assert min(_off(az, ptr.sky.sun()[0]).min() for az, _alt in _flown_paths(ptr.sky, flown)) >= 90


@pytest.mark.parametrize("mount", [_Mount, _SloppyMount])
@pytest.mark.parametrize(
    "when, off, alt",
    [
        (AFTERNOON, 60, 42),  # sunshine.py drove this one straight across the Sun
        (AFTERNOON, -60, 42),
        (AFTERNOON, 75, 3),  # by level turns only
        (AFTERNOON, 89, 20),  # overtaken by the Sun a moment ago
        (AFTERNOON, -89, 20),
        (AFTERNOON, 10, 60),
        (AFTERNOON, 0, 80),  # near overhead, above the Sun
        (NOON, 60, 60),
        (NOON, 0, 80),
        (NOON, -85, 60),
    ],
)
def test_a_tube_on_the_suns_side_turns_away_from_it(monkeypatch, caplog, when, off, alt, mount):
    ptr = _in_sun(monkeypatch, off, alt, when, mount)
    flown = _record_flight(monkeypatch, ptr)
    ptr._leave_ban()
    seps = _seps(ptr, flown)
    assert len(seps) > 1 and all(b > a for a, b in zip(seps, seps[1:], strict=False)), seps
    assert _closest_to_sun(ptr.sky, flown) > seps[0] - 2 * sweep.ARRIVE_DEG
    steps = [
        ang_sep(a[0] * 15, a[1], b[0] * 15, b[1]) for a, b in zip(flown, flown[1:], strict=False)
    ]
    assert max(steps) < 5 * 2**0.5 + 0.7
    at, sun = ptr.sky.radec_to_altaz(*ptr.sc.rd), ptr.sky.sun()
    # Out by a margin, and not about to be overtaken: the slew that follows starts here.
    assert sun_clearance(*at, *sun, 30.0, True) >= 30.0 + ptr.ESCAPE_MARGIN_DEG
    assert ptr._clearance(*at, *sun) >= 30.0 + ptr.ESCAPE_MARGIN_DEG
    assert "turned away from the Sun" in ptr.notice and "turning it away" in caplog.text


def test_after_turning_away_the_slew_goes_on(monkeypatch):
    ptr = _in_sun(monkeypatch, 60, 42)
    az, alt = ptr.point_to(_az(ptr, 180), 30.0)
    assert ang_sep(az, alt, _az(ptr, 180), 30.0) < 0.6 and ptr.notice
    ptr.point_to(_az(ptr, 170), 30.0)
    assert ptr.notice is None  # said once


def test_the_sun_overtaking_the_tube_between_slews_turns_it_away(monkeypatch):
    ptr = _in_sun(monkeypatch, 92, 30)
    ptr.point_to(_az(ptr, 100), 30.0)
    there = ptr.sky.radec_to_altaz(*ptr.sc.rd)
    monkeypatch.setattr(sweep, "_now", lambda: Time("2026-10-05T21:30:00Z"))
    ptr.sc.rd = tuple(map(float, ptr.sky.altaz_to_radec(*there)))  # the tube stood still
    assert _off(there[0], ptr.sky.sun()[0]) < 90
    flown = _record_flight(monkeypatch, ptr)
    ptr.point_to(_az(ptr, 180), 30.0)
    assert min(_seps(ptr, flown)) == _seps(ptr, flown)[0]


@pytest.mark.parametrize(
    "when, off, alt",
    [(AFTERNOON, 0, 20), (AFTERNOON, -60, 3), (NOON, 30, 20), (NOON, 0, 3), (NOON, 0, 60)],
)
def test_a_tube_that_cannot_surely_turn_away_stays_still(monkeypatch, when, off, alt):
    """Low under the Sun, and at Alpaca's floors: going down is out, and going up or
    sideways does not surely lead away."""
    ptr = _in_sun(monkeypatch, off, alt, when)
    with pytest.raises(SunGuard, match="not moving.*still open.*by hand"):
        ptr.point_to(_az(ptr, 180), 30.0)
    assert ptr.sc.gotos == [] and ptr.notice is None


def test_a_climb_to_the_escape_floor_must_lead_away_too(monkeypatch):
    """The link's driver refuses targets under 5 deg, so a low tube may be sent up first."""
    ptr = _in_sun(monkeypatch, 75, 3, "2026-12-21T16:00:00Z")  # Sun alt 14
    flown = _record_flight(monkeypatch, ptr)
    ptr._leave_ban()
    seps = _seps(ptr, flown)
    assert all(b > a for a, b in zip(seps, seps[1:], strict=False))
    assert ptr.sky.radec_to_altaz(*flown[1])[1] >= 5.0


def test_a_refused_target_or_a_dry_run_moves_no_tube_out_of_the_ban(monkeypatch):
    ptr = _in_sun(monkeypatch, 60, 42)
    with pytest.raises(SunGuard, match="refused"):
        ptr.point_to(_az(ptr, 20), 30.0)
    ptr.dry = True
    ptr.point_to(_az(ptr, 180), 30.0)
    assert ptr.sc.gotos == [] and ptr.notice is None


def test_turning_away_outside_the_ban_goes_further_from_it(monkeypatch):
    """`_turn_away`, when a tube near the edge has no way to its target."""
    ptr = _in_sun(monkeypatch, 96, 30)
    flown = _record_flight(monkeypatch, ptr)
    assert ptr._turn_away(_az(ptr, 180), 30.0) is True
    clear = [ptr._clearance(*ptr.sky.radec_to_altaz(*rd), *ptr.sky.sun()) for rd in flown]
    assert len(clear) > 1 and all(b > a for a, b in zip(clear, clear[1:], strict=False))
    sun = ptr.sky.sun()[0]
    assert min(_off(az, sun).min() for az, _alt in _flown_paths(ptr.sky, flown)) >= 90


@pytest.mark.parametrize("way, gain, goes", [(31, 1, True), (29, 1, False), (31, 0, False)])
def test_no_step_away_through_the_ban_or_without_gain(monkeypatch, way, gain, goes):
    ptr = _in_sun(monkeypatch, 92, 30)
    sep = ptr._clearance(*ptr.sky.radec_to_altaz(*ptr.sc.rd), *ptr.sky.sun())
    monkeypatch.setattr(ptr, "_worst_landing", lambda *a: (way, sep + gain, 30.0))
    monkeypatch.setattr(ptr, "TURN_AWAY_STEPS", 1)
    ptr._turn_away(_az(ptr, 180), 30.0)
    assert bool(ptr.sc.gotos) is goes


def test_of_the_steps_away_the_one_that_gains_most_is_taken(monkeypatch):
    ptr = _in_sun(monkeypatch, 92, 30)
    dec = ptr.sc.rd[1]
    monkeypatch.setattr(ptr, "_worst_landing", lambda rd0, rd1, *a: (31, 90 + rd1[1], 30.0))
    monkeypatch.setattr(ptr, "TURN_AWAY_STEPS", 1)
    ptr._turn_away(_az(ptr, 180), 30.0)
    assert ptr.sc.gotos[0][1] == pytest.approx(dec + 5)


def test_turning_away_stops_when_the_mount_is_not_where_it_was_sent(monkeypatch):
    ptr = _in_sun(monkeypatch, 60, 42)
    wait = ptr._goto_wait

    def slips(*args):
        wait(*args)
        ptr.sc.rd = (ptr.sc.rd[0], ptr.sc.rd[1] - 3.0)

    monkeypatch.setattr(ptr, "_goto_wait", slips)
    with pytest.raises(SunGuard, match="not where it was sent.*by hand"):
        ptr.point_to(_az(ptr, 180), 30.0)
    assert len(ptr.sc.gotos) == 1 and ptr.notice is None  # it is not out


def test_turning_away_stops_when_the_rest_of_the_way_is_no_longer_sure(monkeypatch):
    ptr = _in_sun(monkeypatch, 60, 42)
    plan, seen = ptr._plan_leaving, []

    def once(cur):
        seen.append(cur)
        return plan(cur) if len(seen) == 1 else None

    monkeypatch.setattr(ptr, "_plan_leaving", once)
    with pytest.raises(SunGuard, match="stopped turning away.*by hand"):
        ptr.point_to(_az(ptr, 180), 30.0)
    assert len(ptr.sc.gotos) == 1


@pytest.mark.parametrize("error", [PointingError, SeestarError, OSError])
def test_a_mount_that_fails_while_turning_away_says_what_to_do(monkeypatch, error):
    ptr = _in_sun(monkeypatch, 60, 42)

    def stuck(*args):
        raise error("goto did not arrive")

    monkeypatch.setattr(ptr, "_goto_wait", stuck)
    with pytest.raises(error, match="stopped turning away.*did not arrive.*by hand"):
        ptr.point_to(_az(ptr, 180), 30.0)
    assert ptr.notice is None


@pytest.mark.parametrize("when", [AFTERNOON, NOON])
def test_the_first_step_away_never_has_the_sun_between_its_ends(monkeypatch, when):
    """From close to the Sun a step can look clear on every edge and still hold the Sun."""
    ptr = _in_sun(monkeypatch, 60, 42, when)
    sun_ra, sun_dec = ptr.sky.altaz_to_radec(*ptr.sky.sun())
    went = 0
    for away in (0.7, 1.5, 2.5):
        for turn in range(0, 360, 30):
            d = np.radians(turn)
            x, y = away * np.sin(d), away * np.cos(d)
            start = float(sun_ra + x / np.cos(np.radians(sun_dec)) / 15), float(sun_dec + y)
            to = ptr._step_away(start, 0.0, leaving=True)
            if to is None:
                continue
            went += 1
            cos = np.cos(np.radians(to[1]))
            for lra, ldec in [(0, 0), (0.55, 0), (-0.55, 0), (0, 0.55), (0, -0.55)]:
                ends = [(start[0], start[1]), (to[0] + lra / cos / 15, to[1] + ldec)]
                ra = [sweep.wrap_ra(e[0] - sun_ra) for e in ends]
                dec = [e[1] - sun_dec for e in ends]
                assert not (min(ra) <= 0 <= max(ra) and min(dec) <= 0 <= max(dec))
    assert went
    # Near the Sun the limit on what a step may lose catches this too; the check stands alone.
    ends = [(sun_ra - 0.2, sun_dec - 3.0), (sun_ra + 0.2, sun_dec + 3.0)]
    assert ptr._worst_landing(*ends)[0] == -180.0
    assert ptr._worst_landing(ends[0], (sun_ra - 0.4, sun_dec - 6.0))[0] > -180.0


def test_a_slew_leaves_room_for_the_ban_to_move_with_the_sun(monkeypatch):
    """At noon the Sun's azimuth, and the ban's edge with it, turns by degrees in a slew."""
    ptr = _in_sun(monkeypatch, 180, 30, NOON)
    sun = ptr.sky.sun()
    later = ptr.sky.sun(Time(NOON) + 5 * u.min)
    assert 3 < sweep.wrap180(later[0] - sun[0]) < 10
    ahead, behind = _az(ptr, 91), _az(ptr, -91)
    assert ptr._clearance(ahead, 10, *sun) < ptr.cone <= ptr._clearance(behind, 10, *sun)
    assert ptr._clearance(ahead, 10, *sun) == pytest.approx(
        sun_clearance(ahead, 10, *later, ptr.cone, True), abs=0.5
    )
    ptr.sc.rd = tuple(map(float, ptr.sky.altaz_to_radec(ahead, 30)))
    assert ptr._inside_ban() is None
    ptr._leave_ban()
    assert ptr.sc.gotos  # turned away before the ban is there


@pytest.mark.parametrize("off, alt", [(91.5, 10), (92.5, 3), (93.5, 3)])
def test_a_tube_the_ban_is_catching_up_with_can_still_slew_away(monkeypatch, off, alt):
    """Low under a high Sun no turn surely gains on it, but the tube is outside the ban."""
    ptr = _in_sun(monkeypatch, off, alt, NOON)
    assert ptr._inside_ban() is None and ptr._plan_leaving(ptr.sc.rd) is None
    ptr._leave_ban()
    assert ptr.sc.gotos == [] and ptr.notice is None  # not turned, so not said
    flown = _record_flight(monkeypatch, ptr)
    az, _alt = ptr.point_to(_az(ptr, 180), 40.0)
    assert _off(az, _az(ptr, 180)) < 2  # the target is beside the pole
    assert min(_off(a, ptr.sky.sun()[0]).min() for a, _alt in _flown_paths(ptr.sky, flown)) >= 90


@pytest.mark.parametrize("alt", [41, 55])
def test_no_slew_ends_where_the_next_would_turn_the_tube_away(monkeypatch, alt):
    """However short: 94 deg ahead of the noon Sun the ban arrives within the 5 minutes."""
    ptr = _in_sun(monkeypatch, 94, alt - 1, NOON)
    assert ptr._inside_ban() is None and ptr._inside_ban(soon=True)
    near, far = (ptr.sky.altaz_to_radec(_az(ptr, off), alt) for off in (94, 110))
    assert ptr.path_min_sep(ptr.sc.rd, near, margin=0.0) < ptr.cone
    assert ptr.route_min_sep(ptr.sc.rd, [near]) < ptr.cone
    ptr.sc.rd = tuple(map(float, far))
    with pytest.raises(SunGuard):
        ptr.point_to(_az(ptr, 94), alt)
    ptr.point_to(_az(ptr, 105), alt)
    assert ptr._inside_ban(soon=True) is None


def test_once_outside_the_ban_a_turn_without_a_way_on_is_over(monkeypatch):
    """Also after some steps: what is left is for the slew itself to find."""
    ptr = _in_sun(monkeypatch, 88, 30)
    plan = ptr._plan_leaving
    monkeypatch.setattr(ptr, "_plan_leaving", lambda cur: None if ptr.sc.gotos else plan(cur))
    ptr._leave_ban()
    assert len(ptr.sc.gotos) == 1 and ptr._inside_ban() is None and ptr.notice


@pytest.mark.parametrize(
    "when, lat", [(NOON, 40.0), (NOON, 23.45), (NOON, 23.3), ("2026-12-21T17:00:00Z", -34.0)]
)
def test_the_suns_swing_is_the_real_one(monkeypatch, when, lat):
    """Also as it passes the zenith, where its azimuth turns half round in minutes."""
    monkeypatch.setattr(sweep, "_now", lambda: Time(when))
    sky = sweep.Sky(lat, -105.0)
    least, most = Pointer(None, sky, 30.0, 5.0)._sun_swing(*sky.sun())
    az = [sky.sun(Time(when) + m * u.min)[0] for m in np.linspace(0, 5, 11)]
    turned = np.append(0.0, np.cumsum(sweep.wrap180(np.diff(az))))
    assert (least[-1], most[-1]) == pytest.approx((turned.min(), turned.max()), abs=0.3)


def test_the_room_on_a_path_grows_from_nothing_to_whole(monkeypatch):
    """Both checks of a path. 91 deg ahead of the noon Sun is outside the ban for a minute."""
    ptr = _in_sun(monkeypatch, 150, 30, NOON)
    edge, far = (ptr.sky.altaz_to_radec(_az(ptr, off), 30) for off in (91, 150))
    for check in (
        lambda a, b: ptr.route_min_sep(a, [b]),
        lambda a, b: ptr.path_min_sep(a, b, margin=0.0),
    ):
        arriving, leaving = check(far, edge), check(edge, far)
        assert arriving == pytest.approx(ptr._clearance(_az(ptr, 91), 30, *ptr.sky.sun()), abs=0.01)
        assert arriving < ptr.cone <= leaving
    assert ptr._sun_room([0, 15, 30, 90]) == [0, 0.5, 1, 1]
    # Two legs of 10 deg: counted on from leg to leg, and whole where the tube stops.
    route = ptr._route_room((0.0, 0.0), [(10 / 15, 0.0), (10 / 15, 10.0)], 2)
    assert route == pytest.approx([0, 1 / 6, 1 / 3, 1 / 3, 1 / 2, 1])


@pytest.mark.parametrize(
    "lat, suns",
    [
        (40.0, [(178.5, 73.4), (80.0, 89.6), (200.0, 89.6), (178.5, 73.4)]),
        (-34.0, [(2.0, 75.0), (355.0, 60.0), (80.0, 40.0)]),  # swings back over north
    ],
)
def test_the_clearance_is_the_least_of_the_whole_swing(lat, suns):
    """Against every position of the Sun on the way, for several Suns in turn."""
    sky = sweep.Sky(lat, -105.0)
    ptr = Pointer(None, sky, 30.0, 5.0)
    for sun in suns:
        swing = Pointer(None, sky, 30.0, 5.0)._sun_swing(*sun)  # a fresh one remembers nothing
        for room, half_minutes in ((0.0, 0), (0.45, 5), (1.0, 10)):
            least, most = (side[half_minutes] for side in swing)
            for az in range(0, 360, 15):
                worst = min(
                    sun_clearance(az, 20, sun[0] + t, sun[1], 30.0, True)
                    for t in np.append(np.linspace(least, most, 400), 0.0)
                )
                assert ptr._clearance(az, 20, *sun, room) == pytest.approx(
                    worst, abs=0.05 + most / 400 - least / 400
                )


def test_a_step_leaves_room_for_the_sun_too(monkeypatch):
    ptr = _in_sun(monkeypatch, 100, 30, NOON)
    to = ptr.sky.altaz_to_radec(_az(ptr, 93), 30)
    way = ptr._worst_landing(ptr.sc.rd, to)[0]
    ptr.SUN_ROOM_MIN, ptr._swing = 0.0, (None, None)
    assert way < ptr._worst_landing(ptr.sc.rd, to)[0] - 0.3


def test_close_to_the_sun_a_step_loses_a_quarter_at_most(monkeypatch):
    """Judged on a grid over all the rectangle a step may cross, for every landing."""
    ptr = _in_sun(monkeypatch, 60, 42)
    sun = np.array(ptr.sky.altaz_to_radec(*ptr.sky.sun()), float)
    cos = np.cos(np.radians(sun[1]))
    went, grid = 0, np.linspace(0, 1, 301)
    for away in (0.4, 0.8, 1.6):
        for turn in np.radians(np.arange(10, 360, 60)):
            x, y = away * np.sin(turn), away * np.cos(turn)
            start = sun[0] + x / cos / 15, sun[1] + y
            to = ptr._step_away(start, 0.0, leaving=True)
            if to is None:
                continue
            went += 1
            for land in np.radians(np.arange(0, 360, 30)):
                end_x = sweep.wrap_ra(to[0] - sun[0]) * 15 * cos + 0.6 * np.sin(land)
                end_y = to[1] - sun[1] + 0.6 * np.cos(land)
                # Flat is near enough: what counts is within 3 deg of the Sun.
                near = np.hypot(
                    (x + (end_x - x) * grid)[:, None], (y + (end_y - y) * grid)[None, :]
                ).min()
                assert near >= away - min(0.6, away / 4) - 0.05, (away, turn, to)
    assert went


def test_a_long_slew_step_makes_no_longer_turn(monkeypatch):
    """From just outside the ban, 10 deg steps went through it."""
    ptr = _in_sun(monkeypatch, 60, 42)
    to = ptr._step_away(ptr.sc.rd, 0.0, leaving=True)
    ptr.slew_step = 20.0
    assert ptr._step_away(ptr.sc.rd, 0.0, leaving=True) == to


def test_a_gain_on_the_sun_must_last(monkeypatch):
    """Counted against the Sun 10 minutes on too: one that it eats up is no gain."""
    ptr = _in_sun(monkeypatch, 60, 42)
    now, later = ptr.sky.sun(), ptr.sky.sun(Time(AFTERNOON) + 10 * u.min)
    here = (now[0] + 60, 42.0)
    gain = ptr._gain_from(ptr.sky.altaz_to_radec(*here))
    gains = [ang_sep(*here, *sun) for sun in (now, later)]
    for to in ((here[0] + 5, 42.0), (here[0], 47.0), (here[0], 37.0)):
        each = [ang_sep(*to, *sun) - g for sun, g in zip((now, later), gains, strict=True)]
        assert gain(*to) == pytest.approx(min(each), abs=0.01)
    assert each[1] < each[0] - 0.05 or each[0] < each[1] - 0.05


def test_only_a_person_says_shade(monkeypatch, tmp_path):
    assert Pointer(None, None, 30.0, 5.0).in_sun is True
    config = tmp_path / "config.toml"
    text = '[scope]\nhost = "h"\npem = "k"\n[site]\nlat = 40.0\nlon = -105.0\n[sweep]\n'
    config.write_text(text + "in_sun = false\n")
    with pytest.raises(terminus.ConfigError, match="--in-shade"):
        terminus.load_config(config)
    config.write_text(text)
    seen = []
    monkeypatch.setattr(terminus, "Seestar", MagicMock())
    monkeypatch.setattr(
        terminus,
        "run_sweep",
        lambda sc, sky, cfg, *a, **k: seen.append(cfg["in_sun"]) or ({0: (1.0, "tree")}, [], {}),
    )
    monkeypatch.setattr(terminus, "export_all", lambda *a: None)
    for shade in ({}, {"in_shade": True}):
        terminus.measure_horizon(config, out=str(tmp_path / "m.yaml"), **shade)
    assert seen == [True, False]


def test_switching_to_direct_sun_in_the_middle_of_a_slew_stops_it(monkeypatch):
    ptr = _in_sun(monkeypatch, 60, 42)
    ptr.in_sun = False
    goto = ptr.sc.goto

    def told_meanwhile(ra, dec):
        goto(ra, dec)
        ptr.in_sun = True

    monkeypatch.setattr(ptr.sc, "goto", told_meanwhile)
    # Clear of the 30 deg cone all the way, and still on the Sun's side after the first leg.
    legs = [ptr.sky.altaz_to_radec(_az(ptr, off), 42.0) for off in (75, 180)]
    monkeypatch.setattr(ptr, "_one_goto_sep", lambda a, b: 0.0)
    monkeypatch.setattr(ptr, "plan_route", lambda a, b: ("test", legs, 0.0))
    with pytest.raises(SunGuard):
        ptr.point_to(_az(ptr, 180), 30.0)
    assert len(ptr.sc.gotos) == 1


def test_no_goto_starts_from_the_suns_side_except_to_leave_it(monkeypatch):
    ptr = _in_sun(monkeypatch, 60, 42)
    with pytest.raises(SunGuard, match="stopped.*by hand"):
        ptr._goto_wait(0.0, 0.0, 0.3)
    assert ptr.sc.gotos == []


@pytest.mark.parametrize("off", [60, 150])
def test_parking_in_direct_sun_is_refused_and_moves_nothing(monkeypatch, off):
    ptr = _in_sun(monkeypatch, off, 30)
    with pytest.raises(SunGuard) as e:
        ptr.park()
    said = str(e.value)
    assert "not parking" in said and said.count("The arm is still open. Cover the telescope") == 1
    assert ptr.sc.gotos == [] and ptr.sc.parks == 0


def test_switching_to_direct_sun_while_parking_says_why_it_stops(monkeypatch):
    ptr = _in_sun(monkeypatch, 150, 30)
    ptr.in_sun = False

    def there(az, alt):
        ptr.sc.rd, ptr.in_sun = ptr.sky.altaz_to_radec(az, alt), True

    monkeypatch.setattr(ptr, "point_to", there)
    with pytest.raises(SunGuard, match="not parking: the telescope is in direct sun"):
        ptr.park()
    assert ptr.sc.parks == 0


def test_a_closed_arm_is_parked_already_and_cannot_be_pointed(monkeypatch):
    ptr = _in_sun(monkeypatch, 150, 30)
    ptr.sc.rd = (4.0, -90.0)
    ptr.park()
    with pytest.raises(PointingError, match="arm is closed"):
        ptr.point_to(_az(ptr, 180), 30.0)
    assert ptr.sc.gotos == []


def test_after_sunset_the_ban_is_over(monkeypatch):
    ptr = _in_sun(monkeypatch, 10, 30, NIGHT)
    ptr.point_to(_az(ptr, 20), 30.0)
    ptr.park()
    assert ptr.sc.parks == 1 and ptr.notice is None


def test_columns_know_the_ban(monkeypatch):
    ptr = _in_sun(monkeypatch, 150, 30)
    at = _az(ptr, 70)
    assert not column_touches_sun(ptr.sky, at, 0, 20, 30.0)
    assert column_touches_sun(ptr.sky, at, 0, 20, 30.0, in_sun=True)


@pytest.mark.parametrize("flags, in_sun", [([], True), (["--in-shade"], False)])
def test_the_command_line_counts_as_in_direct_sun_unless_told(monkeypatch, tmp_path, flags, in_sun):
    config = tmp_path / "config.toml"
    config.write_text('[scope]\nhost = "h"\n')
    ptr = _in_sun(monkeypatch, 150, 30)
    made = []
    ptr.sc.close = lambda: None
    monkeypatch.setattr(cli, "_connect", lambda cfg: ptr.sc)
    monkeypatch.setattr(cli, "_sky", lambda sc, cfg: ptr.sky)
    monkeypatch.setattr(cli, "Pointer", lambda *a, **k: made.append(Pointer(*a, **k)) or made[-1])
    cli.main(["--config", str(config), *flags, "point", "0", "40"])
    assert made[0].in_sun is in_sun


def test_a_sweep_skips_the_suns_half_unless_in_shade(monkeypatch):
    ptr = _in_sun(monkeypatch, 150, 30)
    cfg = {**terminus.config.SWEEP_DEFAULTS, "az_step": 30}
    skipped = {}
    for in_sun in (True, False):
        lines = []
        skipped[in_sun] = sweep.run_sweep(
            None, ptr.sky, {**cfg, "in_sun": in_sun}, 0, 330, dry=True,
            log=lambda *a, lines=lines, **k: lines.append(a[0]),
        )[1]  # fmt: skip
        assert any("direct sun" in line for line in lines) is in_sun
    sun = ptr.sky.sun()[0]
    assert set(skipped[True]) >= {az for az in range(0, 360, 30) if _off(az, sun) < 90}
    assert len(skipped[False]) < 4


def test_orient_chooses_no_column_in_the_suns_half(monkeypatch):
    ptr = _in_sun(monkeypatch, 150, 30)
    monkeypatch.setattr(cli, "_sky", lambda sc, cfg: ptr.sky)
    sw = {**terminus.config.SWEEP_DEFAULTS}
    args = SimpleNamespace(dry_run=True, uncertainty=1.0, stop_above_sun_alt=None)
    for in_sun in (True, False):
        reachable = cli._scope_measure(ptr.sc, {"sweep": {**sw, "in_sun": in_sun}}, args)[1]
        assert bool(reachable(_az(ptr, 70))) is not in_sun and reachable(_az(ptr, 150))


def test_preflight_says_what_direct_sun_blocks(monkeypatch, capsys):
    ptr = _in_sun(monkeypatch, 150, 30)
    monkeypatch.setattr(cli, "_sky", lambda sc, cfg: ptr.sky)
    sw = {"sun_cone_deg": 30.0, "az_step": 45, "alt_min": 0, "alt_max": 20, "slew_step_deg": 5}
    for in_sun, says in ((True, True), (False, False)):
        cfg = {"host": "h", "sweep": {**sw, "in_sun": in_sun}}
        cli.cmd_preflight(ptr.sc, cfg, types.SimpleNamespace(dry_run=False))
        out = capsys.readouterr().out
        assert ("--in-shade" in out) is says
        assert ("[135, 180, 225, 270]" in out) is says


def test_a_sweep_passes_the_switch_on(monkeypatch):
    """run_sweep makes its own Pointer; a caller that says nothing gets direct sun."""
    made = []

    def stop(*args):
        made.append(args)
        raise KeyboardInterrupt

    monkeypatch.setattr(sweep, "Pointer", stop)
    cfg = {"sun_cone_deg": 30.0, "slew_step_deg": 5.0}
    for extra, in_sun in (({}, True), ({"in_sun": False}, False)):
        with pytest.raises(KeyboardInterrupt):
            sweep.run_sweep(None, None, {**cfg, **extra}, 0, 10, dry=True)
        assert made[-1][-1] is in_sun


def test_the_switch_reaches_the_telescope_whenever_it_is_linked(
    serve, monkeypatch, tmp_path
):  # noqa: F811
    s = serve(sites_root=str(tmp_path))
    monkeypatch.setattr(
        scopes, "AlpacaScope", lambda host, real=scopes.AlpacaScope: real(host, connect=_Linked)
    )
    server_module._hear(s, "shade\n")
    assert call(s, "POST", "/scope/connect", {"host": "h"})[0] == 200
    assert s.scope.ptr.in_sun is False
    server_module._hear(s, "sun\n")
    assert s.scope.ptr.in_sun is True and call(s, "GET", "/state")[1]["sun_mode"] == "sun"
    server_module._hear(s, "moon\n")
    assert s.scope.ptr.in_sun is True
    assert scopes.AlpacaScope("h").ptr.in_sun is True  # until told


class _Linked(_Mount):
    def __init__(self, host, port):
        super().__init__((0.0, 0.0))


def test_the_app_switches_on_stdin(tmp_path):
    p, s, watchdog = _sidecar_process(tmp_path)
    try:
        for mode in ("shade", "sun"):
            p.stdin.write(mode + "\n")
            p.stdin.flush()
            for _ in range(50):
                if call(s, "GET", "/state")[1]["sun_mode"] == mode:
                    break
                sweep.time.sleep(0.1)
            assert call(s, "GET", "/state")[1]["sun_mode"] == mode
        p.stdin.close()
        assert p.wait(timeout=15) == 0
    finally:
        watchdog.cancel()
        p.kill()


def test_the_status_says_that_the_tube_was_turned_away():
    scope = scopes.AlpacaScope("h", connect=_Linked)
    assert scope.status()["notice"] is None
    scope.ptr.notice = "turned"
    assert scope.status()["notice"] == "turned"


def test_the_windows_pipe_is_read_only_when_it_holds_something(monkeypatch):
    import ctypes

    r, w = os.pipe()
    held = [0, 6, 0, None]  # bytes waiting at each look; None: the app has gone

    def peek(handle, a, b, c, avail, d):
        n = held.pop(0)
        if n:
            os.write(w, b"shade\n")
        avail._obj.value = n or 0
        return n is not None

    monkeypatch.setitem(sys.modules, "msvcrt", SimpleNamespace(get_osfhandle=lambda fd: fd))
    kernel = SimpleNamespace(PeekNamedPipe=peek)
    monkeypatch.setattr(ctypes, "WinDLL", lambda *a, **k: kernel, raising=False)
    monkeypatch.setattr(ctypes, "get_last_error", lambda: 109, raising=False)
    monkeypatch.setattr(sys, "stdin", SimpleNamespace(fileno=lambda: r))
    got = []
    try:
        server_module.sites._poll_until_closed(0.0, got.append)
    finally:
        os.close(r)
        os.close(w)
    assert got == [b"shade\n"] and held == []


def test_windows_reads_the_switch_without_blocking(serve, monkeypatch):  # noqa: F811
    """What the pipe holds comes in pieces; only whole lines count (E-19)."""
    s = serve()

    def poll(every_s, on_bytes):
        for piece in (b"sha", b"de\nsu"):
            on_bytes(piece)

    monkeypatch.setattr(server_module, "os", types.SimpleNamespace(name="nt"))
    monkeypatch.setattr(server_module.sites, "_poll_until_closed", poll)
    server_module._stop_on_eof(s)
    assert s.state["sun_mode"] == "shade"
