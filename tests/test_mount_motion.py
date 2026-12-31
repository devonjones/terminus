"""tools/mount_motion.py on a mount that takes its time, with a clock that does not."""

import importlib.util
import json
import types
from pathlib import Path

import pytest

import terminus.sweep
from terminus.sweep import Sky, wrap_ra

spec = importlib.util.spec_from_file_location(
    "mount_motion", Path(__file__).parents[1] / "tools" / "mount_motion.py"
)
mm = importlib.util.module_from_spec(spec)
spec.loader.exec_module(mm)


class Mount:
    """Both axes at 4 deg/s, RA the long way round when asked. Alpaca's methods."""

    min_alt_deg, escape_floor_deg = 0.0, 5.0

    def __init__(self, clock, long_way=False, stops=True):
        self.clock, self.long_way, self.stops = clock, long_way, stops
        self.rd, self.start, self.turn, self.t0 = (3.0, 20.0), (3.0, 20.0), (0.0, 0.0), 0.0
        self.gotos, self.aborts, self.parks = [], 0, 0

    def location(self):
        return -105.0, 40.0

    def is_eq_mode(self):
        return True

    def _left(self):
        ran = (self.clock.now - self.t0) * 4.0
        return [max(0.0, abs(d) - ran) * (1 if d > 0 else -1) for d in self.turn]

    def equ_coord(self):
        a, d = (whole - left for whole, left in zip(self.turn, self._left(), strict=True))
        return (self.start[0] + a / 15.0) % 24.0, self.start[1] + d

    def moving(self):
        return any(self._left())

    def goto(self, ra, dec):
        here = self.equ_coord()
        dra = wrap_ra(ra - here[0]) * 15.0
        if self.long_way and abs(dra) > 150.0:
            dra -= 360.0 if dra > 0 else -360.0
        self.start, self.turn, self.t0 = here, (dra, dec - here[1]), self.clock.now
        self.gotos.append((ra, dec))

    def abort(self):
        self.aborts += 1
        if self.stops:
            self.start, self.turn = self.equ_coord(), (0.0, 0.0)

    def park(self):
        self.parks += 1
        self.goto(self.equ_coord()[0], -90.0)
        self.gotos.pop()

    def close(self):
        pass


@pytest.fixture
def night(monkeypatch, tmp_path):
    """(run the script, its log, the answers to give, the Sun's altitude)."""
    clock = types.SimpleNamespace(now=1.7e9)
    fake = types.SimpleNamespace(
        time=lambda: clock.now,
        sleep=lambda s: setattr(clock, "now", clock.now + s),
        strftime=lambda f: "now",
    )
    monkeypatch.setattr(mm, "time", fake)
    monkeypatch.setattr(terminus.sweep, "time", fake)
    monkeypatch.setattr(mm.signal, "signal", lambda *a: None)
    monkeypatch.setattr(mm.sys, "stdin", types.SimpleNamespace(isatty=lambda: True))
    s = types.SimpleNamespace(clock=clock, sun=-40.0, asked=[], answer=lambda n: "")
    monkeypatch.setattr(Sky, "sun", lambda self, when=None: (0.0, s.sun))
    monkeypatch.setattr(mm, "pretend_sun", lambda *a: (75.0, 25.0))  # what it finds at 40 N

    def ask(text):
        s.asked.append(text)
        return s.answer(len(s.asked))

    monkeypatch.setattr("builtins.input", ask)

    def go(mount, *args):
        s.code = mm.main(["h", "--logs", str(tmp_path), *args], connect=lambda host: mount)
        return s.code

    s.go = go
    s.log = lambda: [json.loads(x) for x in (tmp_path / "now").read_text().splitlines()]
    monkeypatch.setattr(fake, "strftime", lambda f: "now")
    return s


def test_a_dry_run_prints_the_plan_and_moves_nothing(night, capsys, tmp_path):
    night.sun = 50.0  # by day too
    mount = Mount(night.clock)
    assert night.go(mount, "--dry-run") == 0
    out = capsys.readouterr().out
    assert "11 h of RA" in out and "Nothing has moved" in out
    assert "THE ARM IS" not in out and "NOW FOR REAL" not in out
    assert not mount.gotos and not mount.parks and not night.asked and not list(tmp_path.iterdir())


@pytest.mark.parametrize("sun", [-9.9, 20.0])
def test_nothing_moves_unless_the_sun_is_ten_degrees_down(night, sun):
    night.sun = sun
    mount = Mount(night.clock)
    with pytest.raises(SystemExit, match="Too early or too late"):
        night.go(mount)
    assert not mount.gotos and not mount.parks


@pytest.mark.parametrize("long_way", [False, True])
def test_a_whole_run_asks_before_each_move_tells_which_way_ra_went_and_parks(
    night, capsys, long_way
):
    mount = Mount(night.clock, long_way)
    assert night.go(mount) == 0
    assert len(night.asked) == len(mount.gotos) + mount.parks and mount.parks == 1
    out = capsys.readouterr().out.split("NOW FOR REAL")[1]
    eleven = out.split("11 h of RA: which way")[1].split("Set up")[0]
    assert ("RA +195.0 deg" if long_way else "RA -165.0 deg") in eleven
    assert "refused: " in out and "Turn away from a pretend Sun" in out
    assert out.rstrip().splitlines()[-2].startswith("THE ARM IS CLOSED")
    log = night.log()
    assert {"goto", "at", "abort", "refused", "pretend_sun", "park", "parked"} <= {
        e["event"] for e in log
    }
    sky = Sky(40.0, -105.0)
    assert min(sky.radec_to_altaz(*g)[1] for g in mount.gotos) > 15.0


def test_ctrl_c_in_a_slew_stops_the_mount_then_offers_the_park(night, capsys):
    mount = Mount(night.clock)
    moving = mount.moving

    def interrupted():
        if len(mount.gotos) == 5 and not mount.aborts > 1:
            raise KeyboardInterrupt
        return moving()

    mount.moving = interrupted
    assert night.go(mount) == 0
    assert mount.aborts == 2 and mount.parks == 1  # the stop test's own, and this one
    assert "Stop sent" in capsys.readouterr().out


def test_a_mount_that_ignores_the_stop_ends_the_run(night, capsys):
    mount = Mount(night.clock, stops=False)
    night.go(mount)
    assert "did not stop the mount" in capsys.readouterr().out
    assert mount.parks == 1 and len(night.asked) <= 4


def test_the_sun_coming_up_ends_the_moves_but_not_the_park(night, capsys):
    def answer(n):
        night.sun = -9.0 if n >= 6 else -40.0
        return ""

    night.answer = answer
    mount = Mount(night.clock)
    assert night.go(mount) == 0
    assert "the Sun is at altitude -9.0" in capsys.readouterr().out and mount.parks == 1


def test_a_park_that_does_not_happen_is_told(night, capsys, monkeypatch):
    mount = Mount(night.clock)
    monkeypatch.setattr(mount, "park", lambda: None)
    assert night.go(mount) == 1
    assert "THE ARM IS NOT CLOSED" in capsys.readouterr().out
