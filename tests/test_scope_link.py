"""The app's telescope link: sidecar routes, status, discovery and park. No hardware."""

import json
import socket
import threading
import time
from contextlib import nullcontext

import numpy as np
import pytest
from test_server import call, conforms, serve  # noqa: F401 (serve is a fixture)

from terminus.client import SeestarError
from terminus.server import scope as scopes
from terminus.sweep import (
    Pointer,
    PointingError,
    PointingUnreadable,
    Sky,
    SunGuard,
    ang_sep,
)


class FakeMount:
    """The client.Seestar subset AlpacaScope uses: south at 30 deg, arm open."""

    def __init__(self, host="h", port=0):
        self.host, self.rd, self.closed, self.parks = host, (0.0, 0.0), False, 0

    def location(self):
        return (-104.894, 39.791)  # (lon, lat)

    def equ_coord(self):
        return self.rd

    def is_eq_mode(self):
        return True

    def moving(self):
        return False

    def park(self):
        self.parks += 1
        self.rd = (0.0, -90.0)

    def close(self):
        self.closed = True


class FakeLink:
    """What the sidecar holds once linked; park and status are recorded."""

    link = "alpaca"

    def __init__(self, host, fail=None):
        self.host, self.fail, self.calls = host, fail, []

    def status(self):
        return {"link": "alpaca", "host": self.host, "eq": True, "az": 180.0, "alt": 30.0,
                "stowed": False, "moving": False, "sun": {"az": 290.0, "alt": -30.0}, "cone": 30.0}  # fmt: skip

    def set_in_sun(self, in_sun):
        self.in_sun = in_sun

    def park(self):
        self.calls.append("park")
        if self.fail:
            raise self.fail

    def close(self):
        self.calls.append("close")


@pytest.fixture
def linked(serve, monkeypatch, tmp_path):  # noqa: F811
    made = []

    def make(host):
        made.append(FakeLink(host))
        return made[-1]

    monkeypatch.setattr(scopes, "AlpacaScope", make)
    return serve(sites_root=str(tmp_path)), made


@pytest.mark.parametrize("host", ["", "http://10.5.2.65", "10.5.2.65:32323", "a b", 7, None])
def test_connect_refuses_anything_but_a_host(linked, host):
    s, made = linked
    code, body = call(s, "POST", "/scope/connect", {"host": host})
    assert code == 400 and not made


def test_connect_links_once_and_the_state_says_where(linked):
    s, made = linked
    code, st = call(s, "POST", "/scope/connect", {"host": "10.5.2.65"})
    assert code == 200 and st["scope"] == {"link": "alpaca", "host": "10.5.2.65"}
    conforms("AppState", st)
    assert call(s, "POST", "/scope/connect", {"host": "10.5.2.66"})[0] == 409
    assert len(made) == 1


def test_status_conforms_linked_and_not(linked):
    s, _ = linked
    code, st = call(s, "GET", "/scope/status")
    assert code == 200 and st == {"link": "none"}
    conforms("ScopeStatus", st)
    call(s, "POST", "/scope/connect", {"host": "10.5.2.65"})
    conforms("ScopeStatus", call(s, "GET", "/scope/status")[1])


def test_park_route_parks_the_linked_scope(linked):
    s, made = linked
    call(s, "POST", "/scope/connect", {"host": "10.5.2.65"})
    code, st = call(s, "POST", "/scope/park", {})
    assert code == 200 and made[0].calls == ["park"]
    conforms("ScopeStatus", st)


@pytest.mark.parametrize(
    "fail, why",
    [
        (SunGuard("no Sun-safe path to (0,25)"), "Sun-safe"),
        (PointingError("park did not stow in 90 s"), "did not stow"),
        (SeestarError("Alpaca request failed after 3 tries"), "3 tries"),
    ],
)
def test_a_refused_park_says_why(linked, fail, why):
    s, made = linked
    call(s, "POST", "/scope/connect", {"host": "10.5.2.65"})
    made[0].fail = fail
    code, body = call(s, "POST", "/scope/park", {})
    assert code == 502 and why in body["error"]


def test_disconnect_parks_then_unlinks(linked):
    s, made = linked
    call(s, "POST", "/scope/connect", {"host": "10.5.2.65"})
    code, st = call(s, "POST", "/scope/disconnect", {})
    assert code == 200 and made[0].calls == ["park", "close"]
    assert st["scope"] == {"link": "none", "host": None}


def test_a_failed_park_keeps_the_link(linked):
    """Dropping the link would leave the scope open with nothing able to close it."""
    s, made = linked
    call(s, "POST", "/scope/connect", {"host": "10.5.2.65"})
    made[0].fail = SeestarError("Alpaca request failed after 3 tries")
    assert call(s, "POST", "/scope/disconnect", {})[0] == 502
    assert call(s, "GET", "/state")[1]["scope"]["link"] == "alpaca"
    assert made[0].calls == ["park"]


@pytest.mark.parametrize("path", ["/scope/connect", "/scope/park", "/scope/disconnect"])
def test_scope_routes_need_the_token(linked, path):
    s, made = linked
    assert call(s, "POST", path, {"host": "10.5.2.65"}, token=False)[0] == 401
    assert not made


def test_status_reads_pointing_from_ra_dec_and_sees_a_stowed_arm():
    link = scopes.AlpacaScope("h", connect=FakeMount)
    link.sc.rd = link.sky.altaz_to_radec(180.0, 30.0)
    st = link.status()
    assert abs(st["az"] - 180.0) < 0.05 and abs(st["alt"] - 30.0) < 0.05
    assert st["stowed"] is False and st["eq"] is True
    conforms("ScopeStatus", st)
    link.sc.rd = (4.0, -90.0)
    assert link.status()["stowed"] is True


def test_discover_finds_an_alpaca_reply_and_ignores_noise():
    srv = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    srv.bind(("127.0.0.1", 0))

    def answer():
        msg, addr = srv.recvfrom(64)
        assert msg == b"alpacadiscovery1"
        srv.sendto(b"not json", addr)
        srv.sendto(json.dumps({"AlpacaPort": 32323}).encode(), addr)

    threading.Thread(target=answer, daemon=True).start()
    found = scopes.discover(timeout=0.5, to=srv.getsockname())
    srv.close()
    assert found == [{"host": "127.0.0.1", "port": 32323}]
    conforms("ScopeList", {"scopes": found})


@pytest.mark.parametrize("how", ["disconnect", "exit"])
def test_only_a_park_that_succeeds_clears_the_open_telescope_note(linked, tmp_path, caplog, how):
    """The app warns the user while the note is there (terminus-74)."""
    import terminus.server as server_module

    s, made = linked
    note, other = (tmp_path / f"telescope-open-10.5.2.{n}" for n in (65, 66))  # as in main.ts
    other.touch()  # left open earlier

    def let_go():
        if how == "exit":
            server_module._shutdown(s)
        else:
            assert call(s, "POST", "/scope/disconnect", {})[0] in (200, 502)

    call(s, "POST", "/scope/connect", {"host": "10.5.2.65"})
    assert note.exists()
    made[0].fail = SeestarError("no answer")
    if how == "exit":
        with pytest.raises(SeestarError):
            let_go()
        assert "may still be open" in caplog.text
    else:
        let_go()
    assert note.exists()
    made[0].fail = None
    let_go()
    assert not note.exists() and other.exists()
    if how == "disconnect":
        assert call(s, "POST", "/scope/disconnect", {})[0] == 200, "again, with nothing linked"


def test_disconnecting_nothing_keeps_an_earlier_engines_note(linked, tmp_path):
    s, _ = linked
    note = tmp_path / (scopes.OPEN + "10.5.2.65")
    note.touch()
    assert call(s, "POST", "/scope/disconnect", {})[0] == 200
    assert note.exists()


def test_a_good_park_leaves_another_engines_note_and_bears_its_own_gone(linked, tmp_path, caplog):
    s, _ = linked
    note = tmp_path / (scopes.OPEN + "10.5.2.65")
    call(s, "POST", "/scope/connect", {"host": "10.5.2.65"})
    note.write_text("1")  # an engine started since has linked the same telescope
    assert call(s, "POST", "/scope/disconnect", {})[0] == 200
    assert note.read_text() == "1"
    call(s, "POST", "/scope/connect", {"host": "10.5.2.65"})
    note.unlink()  # the user answered the app's warning
    assert call(s, "POST", "/scope/disconnect", {})[0] == 200
    assert "could not clear" not in caplog.text


def test_a_note_that_cannot_be_written_or_cleared(linked, tmp_path):
    """Unwritten refuses the link; uncleared does not undo a good park."""
    s, made = linked
    host = {"host": "10.5.2.65"}
    note = tmp_path / (scopes.OPEN + "10.5.2.65")
    note.mkdir()  # neither open() nor os.remove() works on a folder
    code, body = call(s, "POST", "/scope/connect", host)
    assert code == 502 and "could not record" in body["error"] and made[0].calls == ["close"]
    note.rmdir()
    assert call(s, "POST", "/scope/connect", host)[0] == 200
    note.unlink()
    note.mkdir()
    assert call(s, "POST", "/scope/disconnect", {})[0] == 200
    note.rmdir()
    assert call(s, "POST", "/scope/connect", host)[0] == 200, "and linking works again"


class _Ptr(Pointer):
    """Pointer with the slew recorded and the stow's Sun separation chosen."""

    def __init__(self, sc, lat=39.8, stow_sep=180.0):
        self.sc, self.dry, self.cone, self.route = sc, False, 30.0, []
        self.in_sun = False
        self.sky = Sky(lat, -104.9)
        self.stow_sep = stow_sep

    def point_to(self, az, alt):
        self.route.append((az, alt))

    def path_min_sep(self, rd0, rd1, margin=None):
        assert rd1[1] == -90.0, "the stow leg runs to Dec -90"
        assert margin == 0.0, "a landing margin at Dec -90 would refuse every stow"
        return self.stow_sep


def test_park_goes_via_the_up_pole_then_stows():
    sc = FakeMount()
    ptr = _Ptr(sc)
    ptr.park()
    assert ptr.route == [(0.0, Pointer.PARK_VIA_ALT)] and sc.parks == 1


def test_a_southern_park_goes_via_south():
    """Due north is where the southern midday Sun is."""
    sc = FakeMount()
    ptr = _Ptr(sc, lat=-33.9)
    ptr.park()
    assert ptr.route == [(180.0, Pointer.PARK_VIA_ALT)]


def test_a_stow_that_would_pass_the_sun_is_refused():
    """The firmware picks the stow's path; it is checked like any slew."""
    sc = FakeMount()
    with pytest.raises(SunGuard, match="stow would pass"):
        _Ptr(sc, stow_sep=5.0).park()
    assert sc.parks == 0


def test_parking_a_stowed_scope_does_nothing():
    """Park and disconnect must work on a closed scope."""
    sc = FakeMount()
    sc.rd = (4.0, -90.0)
    ptr = _Ptr(sc)
    ptr.park()
    assert ptr.route == [] and sc.parks == 0


def test_a_park_that_never_stows_says_so(monkeypatch):
    sc = FakeMount()
    sc.park = lambda: None  # the mount accepts and never closes
    monkeypatch.setattr(Pointer, "PARK_TIMEOUT_S", 0)
    monkeypatch.setattr(time, "sleep", lambda s: None)
    with pytest.raises(PointingError, match="did not stow"):
        _Ptr(sc).park()


def test_shutdown_waits_for_a_park_already_under_way():
    """Two parks driving the mount at once is what the lock prevents."""
    import types

    import terminus.server as server_module

    running, most = [0], [0]

    def park():
        running[0] += 1
        most[0] = max(most[0], running[0])
        time.sleep(0.2)
        running[0] -= 1

    server = types.SimpleNamespace(
        linking=threading.Lock(),
        scope=types.SimpleNamespace(link="none", park=park, close=lambda: None),
        jobs=types.SimpleNamespace(stop=lambda: None),
        server_close=lambda: None,
    )

    def route_park():
        with server.linking:
            park()

    t = threading.Thread(target=route_park)
    t.start()
    time.sleep(0.05)
    server_module._shutdown(server)
    t.join()
    assert most[0] == 1


def test_a_failed_search_is_a_scope_error_not_a_site_error(linked, monkeypatch):
    s, _ = linked

    def no_network(*a, **k):
        raise OSError("Network is unreachable")

    monkeypatch.setattr(scopes, "_broadcast", no_network)
    code, body = call(s, "GET", "/scope/discover")
    assert code == 502 and "search for telescopes" in body["error"]


@pytest.mark.parametrize("path", ["/scope/discover", "/scope/status"])
@pytest.mark.parametrize(
    "bad",
    [
        {"token": False},
        {"headers": {"Host": "evil.example"}},
        {"headers": {"Origin": "https://evil.example"}},
    ],
)
def test_scope_reads_refuse_strangers(linked, monkeypatch, path, bad):
    s, _ = linked
    monkeypatch.setattr(scopes, "_broadcast", lambda *a: pytest.fail("searched for a stranger"))
    assert call(s, "GET", path, **bad)[0] in (401, 403)


def test_discover_through_the_sidecar(linked, monkeypatch):
    s, _ = linked
    monkeypatch.setattr(scopes, "_broadcast", lambda *a: [{"host": "10.5.2.65", "port": 32323}])
    code, body = call(s, "GET", "/scope/discover")
    assert code == 200 and body == {"scopes": [{"host": "10.5.2.65", "port": 32323}]}
    conforms("ScopeList", body)


def test_a_failed_connect_leaves_nothing_linked(serve, monkeypatch, tmp_path):  # noqa: F811
    def unreachable(host):
        raise SeestarError("Alpaca request failed after 3 tries")

    monkeypatch.setattr(scopes, "AlpacaScope", unreachable)
    s = serve(sites_root=str(tmp_path))
    code, body = call(s, "POST", "/scope/connect", {"host": "10.5.2.65"})
    assert code == 502 and "3 tries" in body["error"]
    assert call(s, "GET", "/state")[1]["scope"] == {"link": "none", "host": None}


def test_status_says_so_when_the_pointing_cannot_be_read():
    link = scopes.AlpacaScope("h", connect=FakeMount)
    link.sc.rd = None
    with pytest.raises(SeestarError, match="where it is pointing"):
        link.status()


def test_the_cli_links_over_alpaca_without_a_key(monkeypatch):
    from terminus import alpaca, cli

    monkeypatch.setattr(alpaca, "Alpaca", lambda host: ("alpaca", host))
    assert cli._connect({"link": "alpaca", "host": "10.5.2.65"}) == ("alpaca", "10.5.2.65")


def test_cli_park_reports_a_sun_refusal_plainly(monkeypatch):
    from terminus import cli

    def refuse(self):
        raise SunGuard("the stow would pass 5.0 deg from the Sun")

    monkeypatch.setattr(cli, "_sky", lambda sc, cfg: Sky(39.8, -104.9))
    monkeypatch.setattr(Pointer, "park", refuse)
    cfg = {"sweep": {"sun_cone_deg": 30.0, "slew_step_deg": 5.0}}
    with pytest.raises(SeestarError, match="park: the stow would pass"):
        cli.cmd_park(FakeMount(), cfg, None)


def test_a_dec_that_rounds_past_the_pole_still_converts():
    """Interpolating a path to Dec -90 lands on -90.00000000000001 for about a fifth
    of northern daytime parks; astropy refused it and the stow-leg check crashed."""
    az, alt = Sky(39.79, -104.89).radec_to_altaz(6.0407, -90.00000000000001)
    assert abs(alt + 39.79) < 0.1  # the south pole, below a northern horizon


def test_only_the_south_pole_is_stowed():
    """The stow is Dec -90; a scope near the north pole is pointing, not parked."""
    from terminus.sweep import is_stowed

    assert is_stowed((4.0, -90.0)) and is_stowed((4.0, -89.85))
    assert not is_stowed((4.0, 89.8)) and not is_stowed(None)


def test_an_unreadable_pointing_is_not_taken_for_the_zenith():
    sc = FakeMount()
    sc.rd = None
    ptr = Pointer(sc, Sky(39.79, -104.89), 30, 5, in_sun=False)
    with pytest.raises(PointingUnreadable):
        ptr.current_azalt()


def test_a_park_that_loses_the_pointing_before_the_stow_refuses():
    sc = FakeMount()
    ptr = _Ptr(sc)

    def lose_it(az, alt):
        sc.rd = None

    ptr.point_to = lose_it
    with pytest.raises(PointingUnreadable, match="before the stow"):
        ptr.park()
    assert sc.parks == 0


MORNING = "2026-10-07T14:25:00Z"  # Sun about az 110 alt 14 at the S50 spot


class _Mount(FakeMount):
    """Arrives wherever it is sent, at once, and records each goto. Declares
    Alpaca's floors."""

    min_alt_deg, escape_floor_deg = 0.0, 5.0

    def __init__(self, rd):
        super().__init__()
        self.rd, self.gotos = rd, []

    def goto(self, ra, dec):
        self.gotos.append((ra, dec))
        self.rd = (ra, dec)


def _morning(monkeypatch, when=MORNING):
    from astropy.time import Time

    from terminus import sweep

    monkeypatch.setattr(sweep, "_now", lambda: Time(when))
    monkeypatch.setattr(sweep.time, "sleep", lambda s: None)
    return Sky(39.791668, -104.894165)


def test_routes_stay_above_the_mounts_floor(monkeypatch):
    """2026-10-07: the only Sun-safe route west ran the RA axis the long way, through
    alt -36.6, and Alpaca refused it as below the horizon."""
    sky = _morning(monkeypatch)
    ptr = Pointer(_Mount(None), sky, 30.0, 5.0, in_sun=False)
    here = sky.altaz_to_radec(75.8, 1.2)
    west = sky.altaz_to_radec(260.0, 30.0)
    ptr.MIN_ALT_DEG = -90.0
    assert ptr.plan_route(here, west) is not None  # control: below the floor it plans
    ptr.MIN_ALT_DEG = 0.0
    assert ptr._safe_routes(here, ptr.routes(here, west)) == []
    _name, detour, _cost = ptr.plan_route(here, west)
    assert ptr.route_min_alt(here, detour) >= -0.5
    ptr.MIN_ALT_DEG = 25.0  # above where the tube is: nothing can be promised
    assert ptr.plan_route(here, west) is None


def test_a_link_declares_its_mounts_floors():
    from unittest.mock import MagicMock

    from terminus.alpaca import Alpaca

    assert (Alpaca.min_alt_deg, Alpaca.escape_floor_deg) == (0.0, 5.0)

    class AlpacaLike(FakeMount):
        min_alt_deg, escape_floor_deg = Alpaca.min_alt_deg, Alpaca.escape_floor_deg

    link = scopes.AlpacaScope("h", connect=AlpacaLike)
    assert (link.ptr.MIN_ALT_DEG, link.ptr.ESCAPE_TURN_FLOOR_DEG) == (0.0, 5.0)
    plain = Pointer(
        MagicMock(), Sky(39.8, -104.9), 30, 5, in_sun=False
    )  # the native link declares nothing
    assert (plain.MIN_ALT_DEG, plain.ESCAPE_TURN_FLOOR_DEG) == (-5.0, None)


class FrameLink(FakeLink):
    def __init__(self, host):
        super().__init__(host)
        self.points, self.exposures = [], []

    def point(self, az, alt):
        self.points.append((az, alt))

    def frame(self, exposure_s):
        self.exposures.append(exposure_s)
        return {"exposure_ms": exposure_s * 1000, "median": 19360.0, "saturated": 0.0}

    def preview_jpeg(self):
        return scopes.preview_jpeg(np.full((4, 4), 1000, np.uint16)) if self.exposures else None


@pytest.fixture
def framed(serve, monkeypatch, tmp_path):  # noqa: F811
    made = []
    monkeypatch.setattr(
        scopes, "AlpacaScope", lambda host: made.append(FrameLink(host)) or made[-1]
    )
    s = serve(sites_root=str(tmp_path))
    call(s, "POST", "/scope/connect", {"host": "10.5.2.65"})
    return s, made


def test_point_goes_to_the_link_and_answers_with_status(framed):
    s, made = framed
    code, st = call(s, "POST", "/scope/point", {"az": 260, "alt": 30.5})
    assert code == 200 and made[0].points == [(260.0, 30.5)]
    conforms("ScopeStatus", st)


@pytest.mark.parametrize(
    "body", [{"az": 360, "alt": 30}, {"az": -1, "alt": 30}, {"az": 10, "alt": -6},
             {"az": 10, "alt": 91}, {"az": "10", "alt": 30}, {"az": True, "alt": 30}, {}],
)  # fmt: skip
def test_point_refuses_a_bad_target(framed, body):
    s, made = framed
    assert call(s, "POST", "/scope/point", body)[0] == 400 and made[0].points == []


def test_a_sun_refusal_on_point_says_why(framed):
    s, made = framed

    def refuse(az, alt):
        raise SunGuard("(110,15) is 3.0 deg from Sun (< 30.0)")

    made[0].point = refuse
    code, body = call(s, "POST", "/scope/point", {"az": 110, "alt": 15})
    assert code == 502 and "from Sun" in body["error"]


def test_a_frame_and_its_preview(framed):
    s, made = framed
    assert call(s, "GET", "/scope/frame.jpg")[0] == 204  # nothing taken yet
    code, f = call(s, "POST", "/scope/frame", {"exposure_ms": 2})
    assert code == 200 and made[0].exposures == [0.002]
    conforms("ScopeFrame", f)
    code, jpg = call(s, "GET", "/scope/frame.jpg")
    assert code == 200 and jpg[:2] == b"\xff\xd8"


@pytest.mark.parametrize("ms", [0, 0.01, 20_000, "2", None])
def test_a_frame_refuses_a_bad_exposure(framed, ms):
    s, made = framed
    assert call(s, "POST", "/scope/frame", {"exposure_ms": ms})[0] == 400 and not made[0].exposures


def test_nothing_linked_means_no_point_and_no_frame(serve):  # noqa: F811
    s = serve()
    assert call(s, "POST", "/scope/point", {"az": 260, "alt": 30})[0] == 502
    assert call(s, "POST", "/scope/frame", {"exposure_ms": 2})[0] == 502
    assert call(s, "GET", "/scope/frame.jpg")[0] == 204


def test_the_preview_is_in_colour_red_where_grbg_puts_it():
    """GRBG: red at [0,1], blue at [1,0]. A frame bright only on the red sites is red."""
    import io

    from PIL import Image

    raw = np.zeros((8, 8), np.uint16)
    raw[0::2, 1::2] = 40000
    px = np.asarray(Image.open(io.BytesIO(scopes.preview_jpeg(raw))).convert("RGB")).mean((0, 1))
    assert px[0] > 200 and px[1] < 60 and px[2] < 60


def test_the_link_frame_keeps_the_raw_for_the_preview():
    link = scopes.AlpacaScope("h", connect=FakeMount)
    raw = np.full((4, 4), 1000, np.uint16)
    raw[0, :3] = 65504  # 3 of 16 saturated
    raw[1, 0] = scopes.SATURATED - 1  # bright but not saturated
    link.sc.capture_raw16 = lambda s: raw
    f = link.frame(0.002)
    assert f == {"exposure_ms": 2.0, "median": 1000.0, "saturated": 0.1875}
    assert link.preview_jpeg()[:2] == b"\xff\xd8"


def test_an_escape_never_climbs_toward_the_sun(monkeypatch):
    """The floor's climb has no promise of gaining separation, unlike the turn: from
    alt 2.7 under a Sun at alt 14 it would close in, so the escape refuses."""
    sky = _morning(monkeypatch)
    mount = _Mount(sky.altaz_to_radec(86.8, 2.7))
    with pytest.raises(SunGuard, match="nearer the Sun"):
        Pointer(mount, sky, 30.0, 5.0, in_sun=False).escape()
    assert mount.gotos == []


def test_an_escape_gains_separation_at_every_step(monkeypatch):
    """With the Sun just above the horizon and below the floor, the climb moves
    away from it, and every step after does too."""
    from terminus.sweep import ang_sep

    sky = _morning(monkeypatch, "2026-10-07T13:00:00Z")  # Sun about 1 deg below the horizon
    saz, salt = sky.sun()
    assert -3.0 < salt < 1.0
    mount = _Mount(sky.altaz_to_radec(saz - 10.0, 1.0))
    start = ang_sep(saz - 10.0, 1.0, saz, salt)
    Pointer(mount, sky, 30.0, 5.0, in_sun=False).escape()
    seps = [ang_sep(*sky.radec_to_altaz(*g), saz, salt) for g in mount.gotos]
    assert mount.gotos and min(seps) >= start
    assert seps == sorted(seps)


def test_an_escape_turn_stops_at_the_first_step_clear_at_the_altitude_it_flies(monkeypatch):
    """The turn is judged where it flies (the floor), not where the tube started:
    judged at the start, nearer the Sun, it would turn on past the point it was clear."""
    from terminus.sweep import ang_sep

    sky = _morning(monkeypatch, "2026-10-07T13:00:00Z")
    saz, salt = sky.sun()
    mount = _Mount(sky.altaz_to_radec(saz - 9.5, 1.0))  # one step lands between the two
    ptr = Pointer(mount, sky, 30.0, 1.0, in_sun=False)
    ptr.escape()
    pts = [sky.radec_to_altaz(*g) for g in mount.gotos]
    climb = [p for p in pts if abs(((p[0] - saz + 9.5 + 180) % 360) - 180) < 0.05]
    assert pts[: len(climb)] == climb and abs(climb[-1][1] - 5.0) < 0.1  # straight up first
    turn = pts[len(climb) :]
    clear = ptr.cone + ptr.ESCAPE_MARGIN_DEG
    seps = [ang_sep(az, alt, saz, salt) for az, alt in turn]
    assert all(abs(alt - 5.0) < 0.1 for _, alt in turn)
    assert seps[-1] >= clear and all(s < clear for s in seps[:-1])


def test_the_links_point_is_sun_checked_and_stepped(monkeypatch):
    """AlpacaScope.point is the app's one commanded slew: through Pointer, never a
    bare goto. Into the Sun it refuses before moving; elsewhere it arrives."""
    sky = _morning(monkeypatch)  # Sun about az 110 alt 14
    mount = _Mount(sky.altaz_to_radec(200.0, 30.0))
    link = scopes.AlpacaScope("h", connect=lambda host, port: mount)
    with pytest.raises(SunGuard):
        link.point(110.0, 15.0)
    assert mount.gotos == []
    link.point(240.0, 30.0)
    az, alt = sky.radec_to_altaz(*mount.rd)
    assert mount.gotos and abs(az - 240.0) < 0.5 and abs(alt - 30.0) < 0.5


def test_a_preview_is_never_of_somewhere_else():
    """A failed capture, or a slew, leaves no older frame to show as the current one."""
    link = scopes.AlpacaScope("h", connect=FakeMount)
    link.sc.capture_raw16 = lambda s: np.full((4, 4), 1000, np.uint16)
    link.frame(0.002)

    def fail(s):
        raise SeestarError("capture failed")

    link.sc.capture_raw16 = fail
    with pytest.raises(SeestarError):
        link.frame(0.002)
    assert link.preview_jpeg() is None
    link.sc.capture_raw16 = lambda s: np.full((4, 4), 1000, np.uint16)
    link.frame(0.002)
    link.ptr.point_to = lambda az, alt: None
    link.point(10.0, 20.0)
    assert link.preview_jpeg() is None


REFUSED_BEFORE_DETOURS = [
    ("2026-10-10T21:04:00Z", (290, 5), (180, 40)),
    ("2026-12-21T19:44:00Z", (255, 25), (105, 20)),
    ("2026-12-21T18:58:00Z", (125, 35), (270, 10)),
    ("2026-08-05T15:06:00Z", (215, 60), (55, 35)),
    ("2026-06-21T23:22:00Z", (45, 10), (230, 15)),
]


class _SloppyMount(_Mount):
    """Lands 0.55 deg off every goto, which `_goto_wait` accepts, each time in a new direction."""

    def goto(self, ra, dec):
        turn = np.radians(137.5 * len(self.gotos))
        super().goto(ra, dec)
        off_ra = 0.55 * np.cos(turn) / np.cos(np.radians(dec)) / 15
        self.rd = (float((ra + off_ra) % 24), float(dec + 0.55 * np.sin(turn)))


def _record_flight(monkeypatch, ptr):
    """The pointings the mount really reaches, the start included."""
    flown, wait = [ptr.sc.rd], ptr._goto_wait

    def record(*args):
        wait(*args)
        flown.append(ptr.sc.rd)

    monkeypatch.setattr(ptr, "_goto_wait", record)
    return flown


def _flown_paths(sky, flown):
    """Every way the mount could have moved between them, as (az, alt) arrays."""
    t = np.linspace(0, 1, 200)
    late, early = np.maximum(0, 2 * t - 1), np.minimum(1, 2 * t)
    for (ra0, dec0), (ra1, dec1) in zip(flown, flown[1:], strict=False):
        dra = (ra1 - ra0 + 12) % 24 - 12
        for i, j in ((t, t), (early, late), (late, early)):  # together, RA first, Dec first
            yield sky.radec_to_altaz((ra0 + dra * i) % 24, dec0 + (dec1 - dec0) * j)


def _closest_to_sun(sky, flown):
    sun = sky.sun()
    return min(
        ang_sep(a, e, *sun) for path in _flown_paths(sky, flown) for a, e in zip(*path, strict=True)
    )


@pytest.mark.parametrize("mount_type", [_Mount, _SloppyMount])
@pytest.mark.parametrize("when, start, target", REFUSED_BEFORE_DETOURS)
def test_a_detour_reaches_what_was_refused(monkeypatch, when, start, target, mount_type):
    """Slews terminus refused in simulation, at the Alpaca floor, the stricter one (terminus-54).
    What is checked is the path the mount flies, sampled apart from the planner's code."""
    _morning(monkeypatch, when)
    sky = Sky(40.0, -105.0)
    mount = mount_type(tuple(map(float, sky.altaz_to_radec(*start))))
    ptr = Pointer(mount, sky, 30.0, 5.0, in_sun=False)
    ptr.MIN_ALT_DEG = 0.0
    flown = _record_flight(monkeypatch, ptr)
    az, alt = ptr.point_to(*target)
    assert ang_sep(az, alt, *target) < 0.6
    assert _closest_to_sun(sky, flown) >= 30.0
    assert min(alts.min() for _az, alts in _flown_paths(sky, flown)) >= -1.1
    if mount_type is _Mount:
        for (ra0, dec0), (ra1, dec1) in zip(flown, flown[1:], strict=False):
            dra = (ra1 - ra0 + 12) % 24 - 12
            assert abs(dra) < 1e-9 or abs(dec1 - dec0) < 1e-9, "one axis at a time"
            assert abs(dra) <= 6.0 + 1e-9, "the mount could go the other way round"


def _unit(ra_deg, dec):
    ra, dec = np.radians(ra_deg), np.radians(dec)
    return np.stack([np.cos(dec) * np.cos(ra), np.cos(dec) * np.sin(ra), np.sin(dec)], axis=-1)


def _landings(ra_deg, dec, off=0.6):
    """Points a true `off` degrees from a waypoint, one every 30 deg of bearing."""
    b, d, o = np.radians(np.arange(0, 360, 30)), np.radians(dec), np.radians(off)
    sin_dec = np.sin(d) * np.cos(o) + np.cos(d) * np.sin(o) * np.cos(b)
    dra = np.arctan2(np.sin(b) * np.sin(o) * np.cos(d), np.cos(o) - np.sin(d) * sin_dec)
    return list(zip(ra_deg + np.degrees(dra), np.degrees(np.arcsin(sin_dec)), strict=True))


@pytest.mark.parametrize(
    "dec_from, dec_to, ra_to",
    [
        (-15, 80, 100),
        (80, -15, 100),
        (15, -80, 100),  # the southern end counts too
        (-15, 88.5, 100),  # where 0.6 / cos(Dec) is already 0.7 deg short
        (-5, 5, 100),  # where the Dec error counts as much as the RA error
        (0, 0, 150),
        (60, 60, 150),
    ],
)
def test_the_landing_error_bounds_what_a_bad_landing_does(dec_from, dec_to, ra_to):
    """Both ends of a leg land ARRIVE_DEG off, each in any direction, and the mount moves in
    any axis order: no point of it is further from the planned leg than `landing_error` says."""
    t = np.linspace(0, 1, 400)
    planned = _unit(100 + (ra_to - 100) * t, dec_from + (dec_to - dec_from) * t)
    t = np.linspace(0, 1, 101)
    late, early = np.maximum(0, 2 * t - 1), np.minimum(1, 2 * t)
    worst = 0.0
    for ra0, dec0 in _landings(100, dec_from):
        for ra1, dec1 in _landings(ra_to, dec_to):
            for i, j in ((t, t), (early, late), (late, early)):
                flown = _unit(ra0 + (ra1 - ra0) * i, dec0 + (dec1 - dec0) * j)
                nearest = (flown @ planned.T).max(axis=1).min()
                worst = max(worst, np.degrees(np.arccos(min(1.0, nearest))))
    assert worst <= Pointer.landing_error([(0.0, dec_from), (0.0, dec_to)]) + 0.02  # sampling


def test_a_landing_that_can_reach_the_pole_has_no_useful_bound():
    assert Pointer.landing_error([(0.0, 89.5)]) == Pointer.landing_error([(0.0, -90.0)]) == 180.0


def _work_in_radec(monkeypatch, sky, sun):
    """Replace alt/az by RA/Dec, since the sphere is the same one, with the Sun at `sun`."""
    monkeypatch.setattr(sky, "radec_to_altaz", lambda ra, dec, when=None: (ra * 15.0, dec))
    monkeypatch.setattr(sky, "altaz_to_radec", lambda az, alt, when=None: (az / 15.0, alt))
    monkeypatch.setattr(sky, "sun", lambda when=None: (sun[0] * 15.0, sun[1]))


def _fly_this_route(monkeypatch, sky, sun, waypoints):
    """Make `point_to` drive `waypoints` with the Sun at `sun`, all in (RA hours, Dec)."""
    _work_in_radec(monkeypatch, sky, sun)
    monkeypatch.setattr(Pointer, "_safe_routes", lambda *a: [(0, 0, "a", waypoints)])
    monkeypatch.setattr(Pointer, "path_min_sep", lambda *a: 0.0)  # not one direct slew


@pytest.mark.parametrize("nearest", ["ra_first", "dec_first", "together"])
def test_each_leg_is_checked_in_every_axis_order(monkeypatch, nearest):
    """The Sun sits beside one order's path only, just inside and then just outside the cone."""
    here, waypoint = (10.0, 0.0), (13.0, 40.0)
    beside = {"ra_first": (13.3, -2.0), "dec_first": (9.8, 45.0), "together": (11.5, 20.0)}[nearest]
    sky = _morning(monkeypatch)
    _fly_this_route(monkeypatch, sky, beside, [waypoint])
    orders = {
        "together": [waypoint],
        "ra_first": [(waypoint[0], here[1]), waypoint],
        "dec_first": [(here[0], waypoint[1]), waypoint],
    }
    seps = {
        k: Pointer(None, sky, 1.0, 5.0, in_sun=False).route_min_sep(here, w)
        for k, w in orders.items()
    }
    closest = seps.pop(nearest)
    assert closest + 1.0 < min(seps.values()), "only this order comes near"
    for cone, flies in ((closest + 0.1, False), (closest - 0.1, True)):
        ptr = Pointer(_Mount(here), sky, cone, 5.0, in_sun=False)
        ptr.MIN_ALT_DEG = -90.0
        with nullcontext() if flies else pytest.raises(SunGuard, match="stopped being safe"):
            ptr.point_to(waypoint[0] * 15.0, waypoint[1])
        assert bool(ptr.sc.gotos) is flies


def test_the_legs_still_to_come_are_checked_before_the_first_one(monkeypatch):
    """The Sun sits beside the second leg, so the mount must not even start."""
    sky = _morning(monkeypatch)
    _fly_this_route(monkeypatch, sky, (12.0, 45.0), [(10.0, 40.0), (13.0, 40.0)])
    ptr = Pointer(_Mount((10.0, 0.0)), sky, 10.0, 5.0, in_sun=False)
    ptr.MIN_ALT_DEG = -90.0
    with pytest.raises(SunGuard, match="stopped being safe"):
        ptr.point_to(13.0 * 15.0, 40.0)
    assert ptr.sc.gotos == []


def test_a_detour_that_only_just_clears_the_cone_is_refused(monkeypatch):
    """The best detour here passes 30.5 deg from the Sun, and landing 0.55 deg off its
    waypoints would take the tube to 29.75."""
    _morning(monkeypatch, "2026-08-05T23:30:00Z")
    sky = Sky(40.0, -105.0)
    ends = sky.altaz_to_radec(235, 20), sky.altaz_to_radec(290, 55)
    ptr = Pointer(_Mount(ends[0]), sky, 30.0, 5.0, in_sun=False)
    assert max(ptr.route_min_sep(ends[0], w) for _n, w in ptr.detours(*ends)) > 30.0
    with pytest.raises(SunGuard, match="no Sun-safe path"):
        ptr.point_to(290.0, 55.0)
    assert ptr.sc.gotos == []


def test_a_detour_near_the_pole_needs_the_margin_of_its_highest_declination(monkeypatch):
    """The start is at Dec 87. Planned with 0.6 deg to spare, this slew got a route that
    passes at 33 deg; with bad landings it flew at 26."""
    sky = _morning(monkeypatch, "2026-09-08T13:26:00Z")
    ptr = Pointer(_Mount(None), sky, 30.0, 5.0, in_sun=False)
    ptr.MIN_ALT_DEG = 0.0
    here, there = sky.altaz_to_radec(1.82, 37.10), sky.altaz_to_radec(123.65, 13.58)
    with monkeypatch.context() as m:
        m.setattr(Pointer, "landing_error", staticmethod(lambda _wps: 0.6))
        assert ptr._safe_routes(here, ptr.detours(here, there)) != []
    assert ptr.plan_route(here, there) is None


def test_no_landing_of_an_accepted_direct_slew_comes_inside_the_cone(monkeypatch):
    """Random slews, a third of them to beyond Dec 80, flown to every landing 0.6 deg off: in
    either axis order, in proportion, and at equal speeds with the shorter axis ending first.
    The margin grows along the way, so this is what shows it is enough."""
    sky = _morning(monkeypatch)
    rng = np.random.default_rng(48)
    t = np.linspace(0, 1, 201)
    late, early = np.maximum(0, 2 * t - 1), np.minimum(1, 2 * t)
    accepted, tightest = 0, 180.0
    for n in range(300):
        ra0, dec0, dra = rng.uniform(0, 24), rng.uniform(-60, 85), rng.uniform(-150, 150)
        dec1 = rng.uniform(80, 88.5) if n % 3 == 0 else rng.uniform(-60, 80)
        if n % 5 == 0:
            dra = 0.0  # one axis only: a landing off to the side is then the whole RA move
        sun = rng.uniform(0, 24), rng.uniform(-24, 24)
        _work_in_radec(monkeypatch, sky, (sun[0], max(sun[1], 0.0)))
        checked = Pointer(None, sky, 30.0, 5.0, in_sun=False).path_min_sep(
            (ra0, dec0), ((ra0 + dra / 15) % 24, dec1)
        )
        if checked < 30.0:
            continue
        accepted += 1
        to_sun = _unit(sun[0] * 15.0, max(sun[1], 0.0))
        for ra1, dec in _landings(dra, dec1):
            longest = max(abs(ra1), abs(dec - dec0))
            equal = [np.minimum(1, t * longest / abs(d)) for d in (ra1, dec - dec0)]
            for i, j in ((t, t), (early, late), (late, early), equal):
                flown = _unit(ra0 * 15.0 + ra1 * i, dec0 + (dec - dec0) * j)
                nearest = np.degrees(np.arccos((flown @ to_sun).max()))
                tightest = min(tightest, nearest - checked)
    assert accepted > 50
    assert -0.06 < tightest < 0.2  # 0.06: the check samples 41 points a leg


def _pointer_at(monkeypatch, sun, start, cone=30.0):
    sky = _morning(monkeypatch)
    _work_in_radec(monkeypatch, sky, sun)
    ptr = Pointer(_Mount(start), sky, cone, 5.0, in_sun=False)
    ptr.MIN_ALT_DEG = -90.0
    return ptr


@pytest.mark.parametrize("target_ra_deg, goes", [(130.7, False), (131.0, True)])
def test_a_target_must_clear_the_cone_by_the_landing_error(monkeypatch, target_ra_deg, goes):
    """The Sun is at RA 100 deg on the equator, where the landing error is 0.85 deg."""
    ptr = _pointer_at(monkeypatch, (100 / 15, 0.0), (180 / 15, 0.0))
    with nullcontext() if goes else pytest.raises(SunGuard, match="no Sun-safe path"):
        ptr.point_to(target_ra_deg, 0.0)
    assert bool(ptr.sc.gotos) is goes


@pytest.mark.parametrize("target_ra_deg, reachable", [(130.7, False), (131.0, True)])
def test_the_planner_allows_for_the_landing_error_too(monkeypatch, target_ra_deg, reachable):
    from terminus.sweep import reachable_now

    ptr = _pointer_at(monkeypatch, (100 / 15, 0.0), (180 / 15, 0.0))
    assert reachable_now(ptr, 0.0)(target_ra_deg) is reachable


def test_a_slew_with_the_sun_between_its_axes_is_not_sent_in_one_go(monkeypatch):
    """In proportion, or one axis first, this slew clears the Sun by 34 deg or more, but a mount
    that runs both axes at one speed would pass it at about 18."""
    here, there, sun = (100 / 15, -60.0), (270 / 15, 50.0), (150 / 15, 15.0)
    ptr = _pointer_at(monkeypatch, sun, here)
    for way in ([], [(there[0], here[1])], [(here[0], there[1])]):
        assert ptr.route_min_sep(here, [*way, there]) > 34.0
    assert ptr.path_min_sep(here, there) == 0.0
    ptr.point_to(270.0, 50.0)
    legs = [here, *ptr.sc.gotos]
    assert len(legs) > 2 and legs[-1] == pytest.approx(there, abs=1e-6)
    for start, end in zip(legs, legs[1:], strict=False):
        assert ptr.path_min_sep(start, end, margin=0.0) >= 30.0


@pytest.mark.parametrize("sun_alt, goes_direct", [(15.0, False), (-10.0, True)])
def test_a_slew_far_round_in_ra_is_driven_in_legs_the_short_way(monkeypatch, sun_alt, goes_direct):
    """11 h apart: near 12 h the mount may take the way that nobody checked. This Sun is well
    clear of the short way (RA 10 h to 21 h) and right on the long one."""
    here, there, sun = (10.0, 5.0), (21.0, 20.0), (3.5, sun_alt)
    ptr = _pointer_at(monkeypatch, sun, here)
    assert ptr.path_min_sep(here, there) > 60.0
    ptr.point_to(there[0] * 15.0, there[1])
    legs = [here, *ptr.sc.gotos]
    assert legs[-1] == pytest.approx(there, abs=1e-6)
    turns = [((b[0] - a[0] + 12) % 24) - 12 for a, b in zip(legs, legs[1:], strict=False)]
    if goes_direct:  # the Sun is down: either way round is harmless
        assert len(turns) == 1
    else:
        assert max(map(abs, turns)) <= 6.0 and sum(turns) == pytest.approx(11.0)


def test_neither_leg_over_the_top_goes_far_round_in_ra(monkeypatch):
    """170 deg apart: a waypoint halfway is 85 from both ends, one 30 deg aside is 115 from one."""
    ptr = _pointer_at(monkeypatch, (100 / 15, 0.0), (200 / 15, 0.0))
    monkeypatch.setattr(Pointer, "plan_route", lambda *a: None)
    halfway = 10.0

    def seps(self, rd0, rd1, margin=None):
        ends = {round(rd0[0] * 15.0), round(rd1[0] * 15.0)}
        # The direct way is clear of the cone, though not by a whole landing error.
        return halfway if 115 in ends else 30.1 if ends == {200, 30} else 90.0

    monkeypatch.setattr(Pointer, "path_min_sep", seps)
    with pytest.raises(SunGuard, match=r"would turn 11\.3 h in RA and might go the long way"):
        ptr.point_to(30.0, 0.0)
    assert ptr.sc.gotos == []
    halfway = 90.0
    ptr.point_to(30.0, 0.0)
    assert [round(ra * 15.0) for ra, _dec in ptr.sc.gotos] == [115, 30]


def _near_the_sun(monkeypatch, mount=None):
    """2026-09-10 21:20 UTC: 31.4 deg from the Sun, no route to the park position."""
    sky = _morning(monkeypatch, "2026-09-10T21:20:00Z")
    start = tuple(map(float, sky.altaz_to_radec(250.0, 15.0)))
    return Pointer((mount or _Mount)(start), sky, 30.0, 5.0, in_sun=False), start


def _sun_seps(ptr, points):
    return [ang_sep(*ptr.sky.radec_to_altaz(*rd), *ptr.sky.sun()) for rd in points]


@pytest.mark.parametrize("mount", [_Mount, _SloppyMount])
def test_a_blocked_slew_from_beside_the_cone_turns_away_first(monkeypatch, mount):
    ptr, start = _near_the_sun(monkeypatch, mount)
    assert not ptr._slew(start, 0.0, 25.0) and ptr.sc.gotos == []  # no way from here
    flown = _record_flight(monkeypatch, ptr)
    landed = ptr.point_to(0.0, 25.0)
    assert ang_sep(*landed, 0.0, 25.0) < 0.6
    assert _closest_to_sun(ptr.sky, flown) >= 30.0


def test_turning_away_goes_as_far_as_a_target_beside_the_pole_needs(monkeypatch):
    """At latitude 25 the park position is beside the pole: 12.4 deg of room, not 5."""
    _morning(monkeypatch, "2026-02-06T23:09:00Z")
    sky = Sky(25.0, -105.0)
    ptr = Pointer(
        _Mount(tuple(map(float, sky.altaz_to_radec(274.0, 7.0)))), sky, 30.0, 5.0, in_sun=False
    )
    assert 30.0 < ang_sep(274.0, 7.0, *sky.sun()) < 35.0
    ptr.point_to(0.0, 25.0)
    assert ang_sep(*sky.radec_to_altaz(*ptr.sc.rd), 0.0, 25.0) < 3.0  # avoid_pole's offset


def test_every_step_away_ends_further_from_the_sun_and_above_the_floor(monkeypatch):
    ptr, start = _near_the_sun(monkeypatch, _SloppyMount)
    ptr.MIN_ALT_DEG, ptr.ESCAPE_TURN_FLOOR_DEG = -5.0, 14.0
    flown = _record_flight(monkeypatch, ptr)
    assert ptr._turn_away(0.0, 25.0)
    seps = _sun_seps(ptr, flown)
    assert len(seps) > 2 and seps == sorted(seps) and seps[-2] < 35.0 <= seps[-1]
    assert min(ptr.sky.radec_to_altaz(*rd)[1] for rd in flown[1:]) > 14.0 - 0.6


@pytest.mark.parametrize("sun", [(138.0, 45.0), (100.0, 14.0), (92.0, 62.0), (126.0, 14.0)])
def test_a_step_away_is_judged_by_its_worst_landing(monkeypatch, sun):
    """Against landings and paths worked out apart from the planner, the Sun near each corner."""
    ptr = _pointer_at(monkeypatch, (sun[0] / 15, sun[1]), None)
    here, there = (105.0, 45.0), (112.0, 38.0)
    t, to_sun = np.linspace(0, 1, 101), _unit(*sun)
    late, early = np.maximum(0, 2 * t - 1), np.minimum(1, 2 * t)
    way = end = low = 180.0
    for ra, dec in _landings(*there):
        low = min(low, dec)  # alt/az is RA/Dec here
        end = min(end, np.degrees(np.arccos(_unit(ra, dec) @ to_sun)))
        for i, j in ((early, late), (late, early)):
            flown = _unit(here[0] + (ra - here[0]) * i, here[1] + (dec - here[1]) * j)
            way = min(way, np.degrees(np.arccos((flown @ to_sun).max())))
    got = ptr._worst_landing((here[0] / 15, here[1]), (there[0] / 15, there[1]))
    assert got == pytest.approx((way, end, low), abs=0.03)


def test_a_step_away_keeps_off_declinations_the_mount_cannot_reach(monkeypatch):
    """Straight up in Dec leads furthest from this Sun, but past MAX_VIA_DEC."""
    ptr = _pointer_at(monkeypatch, (100 / 15, 45.0), None)
    here = (100 / 15, 78.0)
    assert ptr._worst_landing(here, (100 / 15, 83.0))[1] > 33.0  # it would be a gain
    away = ptr._step_away(here, 31.5)
    assert away is not None and away[1] <= 80.0


def test_losing_the_pointing_while_turning_away_stops_the_mount(monkeypatch):
    ptr, _ = _near_the_sun(monkeypatch)
    monkeypatch.setattr(ptr, "_goto_wait", lambda *a: setattr(ptr.sc, "rd", None))
    with pytest.raises(PointingUnreadable, match="lost the pointing"):
        ptr._turn_away(0.0, 25.0)


def test_a_low_tube_below_the_sun_turns_away_under_the_escape_floor(monkeypatch):
    """Nothing above Alpaca's 5 deg escape floor leads away from here; its 0 deg floor holds."""
    ptr, _ = _near_the_sun(monkeypatch)
    ptr.MIN_ALT_DEG, ptr.ESCAPE_TURN_FLOOR_DEG = 0.0, 5.0
    monkeypatch.setattr(ptr.sky, "sun", lambda when=None: (99.0, 35.5))
    ptr.sc.rd = tuple(map(float, ptr.sky.altaz_to_radec(102.0, 4.0)))
    ptr.point_to(0.0, 25.0)
    assert ptr.sc.gotos and min(ptr.sky.radec_to_altaz(*g)[1] for g in ptr.sc.gotos) > -0.01


def test_turning_away_stops_when_no_step_helps_or_after_enough_of_them(monkeypatch):
    ptr, start = _near_the_sun(monkeypatch)
    with monkeypatch.context() as m:
        m.setattr(Pointer, "_worst_landing", lambda *a: (29.9, 60.0, 20.0))  # inside on the way
        with pytest.raises(SunGuard, match="no Sun-safe path"):
            ptr.point_to(0.0, 25.0)
        m.setattr(Pointer, "_worst_landing", lambda *a: (31.0, 31.0, 20.0))  # nearer at the end
        assert not ptr._turn_away(0.0, 25.0)
        low = ptr.MIN_ALT_DEG - 0.7  # under the floor on the way, by more than a landing
        m.setattr(Pointer, "_worst_landing", lambda *a: (31.0, 60.0, low))
        assert not ptr._turn_away(0.0, 25.0)
    assert ptr.sc.gotos == []
    steps = []
    monkeypatch.setattr(Pointer, "_goto_wait", lambda *a: steps.append(a))  # never gets away
    assert not ptr._turn_away(0.0, 25.0)
    assert len(steps) == ptr.TURN_AWAY_STEPS


def test_a_blocked_slew_does_not_turn_away_for_nothing(monkeypatch):
    ptr, start = _near_the_sun(monkeypatch)
    saz, salt = ptr.sky.sun()
    assert not ptr._turn_away(saz, salt - 30.5)  # the target is what is too near
    ptr.sc.rd = tuple(map(float, ptr.sky.altaz_to_radec(0.0, 40.0)))
    assert not ptr._turn_away(0.0, 25.0)  # the tube is nowhere near
    assert ptr.sc.gotos == []


def test_a_refusal_after_turning_away_says_where_the_tube_stopped(monkeypatch):
    ptr, _ = _near_the_sun(monkeypatch)
    monkeypatch.setattr(ptr, "_slew", lambda *a: False)
    with pytest.raises(SunGuard) as e:
        ptr.point_to(0.0, 25.0)
    az, alt = ptr.sky.radec_to_altaz(*ptr.sc.rd)
    sep = ang_sep(az, alt, *ptr.sky.sun())
    assert ptr.sc.gotos and f"stopped at ({az:.0f},{alt:.0f}), {sep:.1f} deg" in str(e.value)
    ptr.sc.gotos.clear()
    with pytest.raises(SunGuard) as e:  # far enough already: nothing moves now
        ptr.point_to(0.0, 25.0)
    assert ptr.sc.gotos == [] and "stopped at" not in str(e.value)


def test_a_park_that_cannot_read_the_mount_says_what_to_do_once(monkeypatch):
    ptr = _Ptr(FakeMount())
    monkeypatch.setattr(ptr.sky, "sun", lambda when=None: (180.0, 20.0))

    def dead():
        raise ConnectionResetError("gone")

    monkeypatch.setattr(ptr.sc, "equ_coord", dead)
    with pytest.raises(ConnectionResetError, match=r"^gone\. The telescope may still be open"):
        ptr.park()
    stuck = SunGuard("stuck. Cover the aperture and move it by hand.")
    monkeypatch.setattr(ptr.sc, "equ_coord", lambda: (_ for _ in ()).throw(stuck))
    with pytest.raises(SunGuard, match=r"^stuck\. The telescope may still be open"):
        ptr.park()


@pytest.mark.parametrize("sun_alt, told", [(20.0, True), (-2.0, True), (-10.0, False)])
@pytest.mark.parametrize("fail", [SunGuard("no way"), PointingError("y"), SeestarError("z")])
def test_a_park_that_fails_in_daylight_says_what_to_do(monkeypatch, fail, sun_alt, told):
    ptr = _Ptr(FakeMount())
    monkeypatch.setattr(ptr.sky, "sun", lambda when=None: (180.0, sun_alt))

    def refuse(az, alt):
        raise fail

    ptr.point_to = refuse
    with pytest.raises(type(fail), match=str(fail)) as e:
        ptr.park()
    assert ("cover it" in str(e.value)) is told and ptr.sc.parks == 0


def test_a_tube_just_outside_the_cone_can_still_be_sent_away(monkeypatch):
    """At 30.2 deg from the Sun the start has less room than the landing error."""
    ptr = _pointer_at(monkeypatch, (100 / 15, 0.0), (130.2 / 15, 0.0))
    ptr.point_to(200.0, 20.0)
    assert len(ptr.sc.gotos) == 1


def test_an_ordinary_route_must_clear_the_cone_by_the_landing_error(monkeypatch):
    """One Dec leg at 50 deg of RA from the Sun, up to Dec 80, where the margin is 3.5 deg."""
    ptr = _pointer_at(monkeypatch, (100 / 15, 0.0), None)
    here, route = (150 / 15, -10.0), [(150 / 15, 80.0)]
    passes = ptr.route_min_sep(here, route)
    for cone, clear in ((passes - 3.4, False), (passes - 3.6, True)):
        ptr.cone = cone
        assert bool(ptr._safe_routes(here, [("ra_first", route)])) is clear


def test_the_margin_is_only_for_when_the_sun_is_up(monkeypatch):
    """Beside a pole the landing error is 180 deg, which nothing can clear."""
    here, pole = (3.0, 10.0), (9.0, 89.9)
    ptr = _pointer_at(monkeypatch, (12.0, -10.0), None)
    assert ptr.path_min_sep(here, pole) == 180.0
    assert ptr._safe_routes(here, [("ra_first", [pole])]) != []
    for sun_alt in (10.0, -2.0):  # -2: the Sun counts as up until SUN_SAFE_ALT
        ptr = _pointer_at(monkeypatch, (12.0, sun_alt), None)
        assert ptr.path_min_sep(here, pole) < 30.0
        assert ptr._safe_routes(here, [("ra_first", [pole])]) == []


def test_the_way_on_from_a_high_waypoint_allows_for_landing_off_it(monkeypatch):
    """The second leg over the top starts from a landing, so it needs that margin as well."""
    ptr = _pointer_at(monkeypatch, (100 / 15, 0.0), (200 / 15, 0.0))
    monkeypatch.setattr(Pointer, "plan_route", lambda *a: None)
    # 31.1 is outside the cone by the error of landing at the target, not at the waypoint.
    # The refusal quotes the plain distance, so it may ask for no margin.
    onward = {"sep": 31.1, "planning": False}

    def seps(self, rd0, rd1, margin=None):
        assert margin is None or not onward["planning"], "the default is the landing error"
        if rd0 == (200 / 15, 0.0):  # from the start: not straight there, but up is fine
            return 90.0 if rd1[1] >= 55.0 else 10.0
        return onward["sep"]

    monkeypatch.setattr(Pointer, "path_min_sep", seps)
    with pytest.raises(SunGuard, match="no Sun-safe path"):
        ptr.point_to(20.0, 0.0)
    assert ptr.sc.gotos == []
    onward.update(sep=40.0, planning=True)
    ptr.point_to(20.0, 0.0)
    assert len(ptr.sc.gotos) == 2


def test_a_second_leg_that_became_unsafe_gives_both_distances(monkeypatch):
    ptr = _pointer_at(monkeypatch, (100 / 15, 0.0), (200 / 15, 0.0))
    monkeypatch.setattr(Pointer, "plan_route", lambda *a: None)

    def seps(self, rd0, rd1, margin=None):
        if not self.sc.gotos:
            return 90.0 if rd1[1] >= 55.0 or rd0[1] >= 55.0 else 10.0
        return 29.25 if margin is None else 30.1

    monkeypatch.setattr(Pointer, "path_min_sep", seps)
    with pytest.raises(SunGuard, match=r"could now pass 30\.1 deg from it and needs 30\.8"):
        ptr.point_to(20.0, 0.0)
    assert len(ptr.sc.gotos) == 1


def test_a_detour_is_a_last_resort_and_keeps_well_away_from_the_sun(monkeypatch):
    sky = _morning(monkeypatch, "2026-12-21T19:44:00Z")
    ptr = Pointer(_Mount(None), sky, 30.0, 5.0, in_sun=False)
    here, there = sky.altaz_to_radec(255, 25), sky.altaz_to_radec(105, 20)
    name, route, _cost = ptr.plan_route(here, there)
    assert name.startswith("via_")
    assert ptr.route_min_sep(here, route) > 50.0  # the shortest clear one passes at 33
    ptr.cone = 5.0
    assert not ptr.plan_route(here, there)[0].startswith("via_")


@pytest.mark.parametrize(
    "floor, under",
    [(0.0, r"needs altitude -20\.\d, below.*floor of 0\.0"), (-30.0, "so was going")],
)
def test_a_refusal_says_where_the_sun_is_and_what_was_tried(monkeypatch, floor, under):
    sky = _morning(monkeypatch)
    ptr = Pointer(_Mount(sky.altaz_to_radec(75.8, 1.2)), sky, 30.0, 5.0, in_sun=False)
    ptr.MIN_ALT_DEG = floor
    monkeypatch.setattr(Pointer, "_safe_routes", lambda *a: [])
    monkeypatch.setattr(Pointer, "path_min_sep", lambda *a, margin=None: 12.7)
    with pytest.raises(
        SunGuard, match=r"could pass 12\.7 deg.*needs 30\.\d\).*Sun is at \(111,15\).*" + under
    ):
        ptr.point_to(260.0, 30.0)
    assert ptr.sc.gotos == []
