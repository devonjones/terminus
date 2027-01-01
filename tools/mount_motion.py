"""How does the mount really move during a slew? Asks a real Seestar, at night only.

    uv run python tools/mount_motion.py HOST --dry-run     print every move, move nothing
    uv run python tools/mount_motion.py HOST               do it, one keypress a move

The Sun check has to assume how the two axes run (`Pointer.path_min_sep`) and which way
round RA goes. This measures both, how far off a slew lands, and flies the turn away from
a PRETEND Sun. All of it is about the mount's own axes: its RA/Dec come from its encoders,
so rough levelling and pointing north is enough and clouds do not matter.

Someone must stand beside the scope. Every move waits for Enter and is refused unless the
real Sun is 10 deg down. Ctrl-C stops the mount. It ends by parking. The log holds times
and pointings, which give the site away: keep it out of the repository.
"""

import argparse
import contextlib
import json
import signal
import sys
import termios
import time
from pathlib import Path

from terminus.alpaca import Alpaca, icrs_to_jnow
from terminus.client import SeestarError
from terminus.sweep import (
    SUN_SAFE_ALT,
    Pointer,
    PointingError,
    Sky,
    SunGuard,
    ang_sep,
    is_stowed,
    wrap_ra,
)

SUN_DOWN = -10.0
LOWEST = 19.0  # deg: no target nearer the ground, whatever stands around the scope
CONE, STEP = 30.0, 5.0
STOP_AFTER_S = 3.0
STILL_S = 2.5  # this long without motion ends a slew
ANSWER_S = 30.0  # with the Sun up, a park is planned again after a longer wait than this
START_S = 8.0  # but a mount gets this long to begin
SLEW_LIMIT_S = 180.0

# (what it shows, hour angle in h, Dec in deg). Hour angle 0 is due south, minus is east.
START = (-3.0, 20.0)
STOP_TEST = (3.0, 40.0)
MOVES = [
    ("set up", -3.0, 10.0),
    ("both axes 45 deg: together, or one first?", 0.0, 55.0),
    ("RA 75 deg, Dec 10: does the short axis end first?", 5.0, 45.0),
    ("Dec 35 deg, RA 15: the same the other way", 4.0, 10.0),
    ("set up", 0.0, 70.0),
    ("set up", -5.5, 70.0),
    ("11 h of RA: which way round?", 5.5, 70.0),
    ("set up", 6.5, 70.0),
    ("13 h of RA, so 11 h the other way: which way round?", -6.5, 70.0),
    ("5 deg from the pole: how far off does it land?", -1.0, 85.0),
    ("set up for the pretend Sun", *START),
]


def say(text):
    """Print, unless the terminal is gone: that must not get in the way of a stop."""
    with contextlib.suppress(OSError):
        print(text, flush=True)


class PretendSun(Sky):
    """The same sky with the Sun where we say. Only for deciding where to go: whether a
    move is allowed at all is asked of the real sky, in `Recorder.allow`."""

    def __init__(self, sky, sun):
        self.loc, self._sun = sky.loc, sun

    def sun(self, when=None):
        return self._sun


class NoMount:
    """Lands exactly, at once. The dry run flies this one."""

    min_alt_deg, escape_floor_deg = 0.0, 5.0

    def __init__(self, rd):
        self.rd, self.gotos = rd, 0

    def equ_coord(self):
        return self.rd

    def moving(self):
        return False

    def goto(self, ra, dec):
        self.rd, self.gotos = (ra, dec), self.gotos + 1

    def park(self):
        self.rd = (self.rd[0], -90.0)

    def abort(self):
        pass


class Planner(Pointer):
    """Decides like `Pointer`, but waits for nothing: only for `NoMount`."""

    def _goto_wait(self, ra, dec, settle):
        self.sc.goto(ra, dec)


class Stopped(Exception):
    """The stop test did what it should."""


class WaitedTooLong(Exception):
    """The Sun is up and has moved on since this step of the park was checked."""


class Recorder:
    """The link `Pointer` drives. Every motion passes `allow` first and is logged."""

    def __init__(self, sc, sky, log, ask):
        self.sc, self.sky, self.log_file, self.ask = sc, sky, log, ask
        self.stop_after, self.n, self.parking = None, 0, False
        self.log_lost = False
        self.min_alt_deg = getattr(sc, "min_alt_deg", 0.0)
        self.escape_floor_deg = getattr(sc, "escape_floor_deg", 5.0)
        self.equ_coord, self.moving, self.abort = sc.equ_coord, sc.moving, sc.abort

    def log(self, **entry):
        """Never raises, because a stop may follow. `goto` refuses once the log is lost."""
        if self.log_file:
            try:
                self.log_file.write(json.dumps({"t": round(time.time(), 3), **entry}) + "\n")
                self.log_file.flush()
            except OSError as e:
                with contextlib.suppress(OSError):
                    self.log_file.close()  # or the end of the run trips over what is unwritten
                self.log_file, self.log_lost = None, True
                say(f"      THE LOG CANNOT BE WRITTEN: {e}")

    def allow(self, what):
        if self.ask:
            asked = time.time()
            termios.tcflush(sys.stdin, termios.TCIFLUSH)  # an earlier Enter is not a yes to this
            input(f"    Enter = {what}, Ctrl-C = stop: ")
            sun = self.sky.sun()[1]  # after the wait: nobody knows how long that was
            if sun > SUN_DOWN and not self.parking:  # closing late is better than not closing
                raise SunGuard(f"the Sun is at altitude {sun:.1f}; it must be under {SUN_DOWN:g}")
            if sun >= SUN_SAFE_ALT and time.time() - asked > ANSWER_S:
                raise WaitedTooLong

    def goto(self, ra, dec):
        self.n += 1
        az, alt = self.sky.radec_to_altaz(ra, dec)
        here = self.sc.equ_coord()
        if here is None:
            raise SeestarError("the mount does not say where it is")
        dra = wrap_ra(ra - here[0]) * 15.0
        print(
            f"  {self.n:2}. to azimuth {az:.0f}, altitude {alt:.0f}"
            f"   (RA {dra:+.0f} deg, Dec {dec - here[1]:+.0f} deg)"
        )
        self.allow("move")
        alt = self.sky.radec_to_altaz(ra, dec)[1]  # again: it sinks while we wait
        if alt < LOWEST and not self.parking:
            raise SunGuard(f"altitude {alt:.0f} is too low for this script")
        if self.log_lost and not self.parking:
            raise SeestarError("no move without a log")
        self.log(event="goto", n=self.n, ra=ra, dec=dec, start=here)
        if not self.ask:
            self.sc.goto(ra, dec)
            return
        self.watch(ra, dec)

    def park(self):
        print("   to the closed position")
        self.allow("close the arm")
        self.log(event="park")
        self.sc.park()

    def watch(self, ra, dec):
        """Send the goto and log the mount until it stands still.

        `axes` is the pointing as the mount gave it, of date. The link turns that into
        J2000, where a move of Dec alone looks as if RA ran too."""
        path, began, still, stop_sent, ran = [], time.time(), time.time(), False, None
        self.sc.goto(ra, dec)
        while True:
            now = time.time()
            rd, moving = self.sc.equ_coord(), self.sc.moving()
            took, axes = round(time.time() - now, 3), icrs_to_jnow(*rd) if rd else None
            self.log(event="at", n=self.n, axes=axes, rd=rd, moving=moving, took=took)
            if rd:
                path.append((now - began, *axes))
                here = rd
            last = path[-2:]
            turned = len(last) == 2 and ang_sep(*_deg(last[0]), *_deg(last[1])) > 0.05
            if turned or moving:
                still = now
            if turned:  # its word alone is no proof that it moves
                ran = ran or now
            if self.stop_after and ran and not stop_sent and now - ran >= self.stop_after:
                self.sc.abort()
                self.log(event="abort", n=self.n)
                stop_sent = True
            if now - still > (STILL_S if ran else START_S):
                break
            if now - began > SLEW_LIMIT_S:
                raise SeestarError(f"still moving after {SLEW_LIMIT_S:.0f} s")
            time.sleep(0.2)
        if len(path) < 2:
            raise SeestarError("the mount does not say where it is")
        off = ang_sep(here[0] * 15.0, here[1], ra * 15.0, dec)
        text = summary(path)
        print(f"      {text}; it says it is {off:.2f} deg from the target")
        self.log(event="done", n=self.n, off=off, text=text)
        if stop_sent:
            if off < 5.0:
                raise SeestarError("the stop did not stop the mount short of its target")
            raise Stopped


def _deg(sample):
    return sample[1] * 15.0, sample[2]


def summary(path):
    """How far each axis turned, the way it really went round, and when it ran."""
    out = []
    for name, i, turn in (("RA", 1, lambda d: wrap_ra(d) * 15.0), ("Dec", 2, lambda d: d)):
        steps = [(b[0], turn(b[i] - a[i])) for a, b in zip(path, path[1:], strict=False)]
        ran = [t for t, d in steps if abs(d) > 0.05]
        when = f"from {ran[0]:.1f} to {ran[-1]:.1f} s" if ran else "did not run"
        out.append(f"{name} {sum(d for _t, d in steps):+.1f} deg {when}")
    return ", ".join(out)


def at_hour_angle(sky, ha, dec):
    """(az, alt) now of an hour angle and a declination."""
    on_meridian, _ = sky.altaz_to_radec(180.0, 45.0)
    az, alt = sky.radec_to_altaz((on_meridian - ha) % 24.0, dec)
    return float(az), float(alt)


def pretend_sun(sky, rd, target):
    """A Sun just outside the cone that blocks the way to `target` until the tube has
    turned away: found by flying `NoMount`. None if there is none tonight."""
    here = sky.radec_to_altaz(*rd)
    for alt in range(10, 80, 5):
        for az in range(0, 360, 5):
            if not CONE + 0.8 < ang_sep(az, alt, *here) < CONE + 2.5:
                continue
            mount = NoMount(rd)
            ptr = pointer(mount, PretendSun(sky, (float(az), float(alt))))
            if ptr.path_min_sep(rd, sky.altaz_to_radec(*target)) >= CONE:
                continue  # nothing in the way: cheap to see, and most of them
            try:
                if ptr._slew(rd, *target):
                    continue
                ptr.point_to(*target)
            except (SunGuard, PointingError):
                continue
            if mount.gotos <= 6:
                return float(az), float(alt)
    return None


def pointer(link, sky):
    real = isinstance(link, Recorder) and link.ask
    ptr = (Pointer if real else Planner)(link, sky, CONE, STEP, in_sun=False)
    ptr.MIN_ALT_DEG = LOWEST + 1.0
    return ptr


def run(link, sky, sun=None):
    """All the moves. `link` is a Recorder, on the real mount or on NoMount. Returns the
    pretend Sun it used: the start and target stay put in the sky, so the plan's will do."""
    ptr = pointer(link, sky)
    print("Start position")
    ptr.point_to(*at_hour_angle(sky, *START))
    print(f"Stop test: a long slew, stopped by this script after {STOP_AFTER_S:.0f} s")
    link.stop_after = STOP_AFTER_S if link.ask else None
    try:
        ptr.point_to(*at_hour_angle(sky, *STOP_TEST))
        if link.ask:
            raise SeestarError("the stop test ended without a stop")
    except Stopped:
        print("      stopping works")
    link.stop_after = None
    for what, ha, dec in MOVES:
        print(what[0].upper() + what[1:])
        ptr.point_to(*at_hour_angle(sky, ha, dec))

    target = at_hour_angle(sky, 3.0, 30.0)
    print("A slew to a pretend Sun: terminus must refuse it, and nothing may move")
    before = link.n
    try:
        pointer(link, PretendSun(sky, (target[0], target[1] - 5.0))).point_to(*target)
    except SunGuard as e:
        print(f"      refused: {e}")
        link.log(event="refused", text=str(e))
    if link.n != before:
        raise SeestarError("terminus moved towards the pretend Sun")
    rd = link.equ_coord()
    target = (0.0, 25.0)
    sun = sun or (pretend_sun(sky, rd, target) if rd else None)
    if sun is None:
        print("No pretend Sun blocks the way tonight: the turn away is skipped")
        return None
    print(
        f"Turn away from a pretend Sun at azimuth {sun[0]:.0f}, altitude {sun[1]:.0f}, then go on"
    )
    link.log(event="pretend_sun", sun=sun)
    pointer(link, PretendSun(sky, sun)).point_to(*target)
    return sun


def stop(link):
    """Nothing may interrupt this: a second Ctrl-C would leave the mount running."""
    signals = (signal.SIGINT, signal.SIGTERM, signal.SIGHUP)
    before = [signal.signal(s, signal.SIG_IGN) for s in signals]
    try:
        say("\nStopping. If it still moves in 5 seconds, SWITCH THE SCOPE OFF.")
        link.abort()
        link.log(event="abort")
        say("Stop sent. Look at the scope: if it still moves, switch it off.")
    except Exception as e:  # whatever it was, the person must hear that it may still move
        say(f"COULD NOT STOP IT ({e}): SWITCH THE SCOPE OFF.")
    finally:
        for s, handler in zip(signals, before, strict=True):
            signal.signal(s, handler)


def finish(link, sky):
    """Park, and say whether the arm closed. True if it did. Ctrl-C stops the mount and
    offers the park once more: people press it twice."""
    for again in (True, False):
        try:
            return _park(link, sky)
        except KeyboardInterrupt:
            stop(link)
            if again:
                say("The arm may still be open. Ctrl-C again leaves it so.")
    return _still_open(link)


def _park(link, sky):
    say("Parking")
    link.parking, link.stop_after = True, None
    try:
        in_sun = True  # by day, until the person beside it says otherwise (LESSONS D-19)
        if link.ask and sky.sun()[1] >= SUN_SAFE_ALT:
            termios.tcflush(sys.stdin, termios.TCIFLUSH)
            said = input("    The Sun is up. Type shade if the scope stands in shade, else Enter: ")
            in_sun = said.strip().lower() != "shade"
        (Pointer if link.ask else Planner)(link, sky, CONE, STEP, in_sun=in_sun).park()
        for _ in range(5):  # a park can be reported and not happen: look for a while
            time.sleep(1.0 if link.ask else 0.0)
            if not is_stowed(link.equ_coord()):
                raise PointingError("the mount no longer reads as closed")
    except WaitedTooLong:
        say("      The Sun has moved on while this waited. Planning the park again.")
        return _park(link, sky)
    except EOFError:  # the terminal is gone: nobody can answer
        stop(link)
    except Exception as e:  # any failure must end in the line about the arm
        say(f"      {e}")
        link.log(event="park failed", text=str(e))
    else:
        link.log(event="parked")
        if link.ask:
            say("THE ARM IS CLOSED, the mount says (Dec -90). Look at it to be sure.")
        return True
    return _still_open(link)


def _still_open(link):
    say("THE ARM IS NOT CLOSED, as far as this script knows. Look at it. If it is open:")
    if link.sky.sun()[1] < SUN_SAFE_ALT:
        say("close it in the Seestar app before the Sun comes up.")
    else:
        say("the Sun is up, so cover the lens first, then close it in the Seestar app.")
    return False


def main(argv=None, connect=Alpaca):
    p = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    p.add_argument("host", help="the scope's IP address")
    p.add_argument("--dry-run", action="store_true", help="print every move, move nothing")
    p.add_argument("--logs", default="~/terminus-motion", help="folder for the logs")
    args = p.parse_args(argv)
    sc = connect(args.host)
    try:
        lon, lat = sc.location()
        if not 38.0 <= lat <= 55.0:
            sys.exit("the moves are chosen for latitudes 38 to 55 north")
        sky = Sky(lat, lon)
        sun, here = sky.sun()[1], sc.equ_coord()
        print("THE PLAN")
        night = PretendSun(sky, (0.0, -30.0))
        plan = Recorder(NoMount(here or (0.0, 30.0)), night, None, ask=False)
        pretend = run(plan, night)
        finish(plan, night)
        print("END OF THE PLAN. Nothing has moved.")
        clock = time.strftime("%H:%M %Z")
        print(f"\nThis computer says it is {clock}, and the scope says where it stands. By those,")
        print(f"the Sun is at altitude {sun:.1f}. It must be under {SUN_DOWN:g}.")
        if args.dry_run:
            return 0
        if sun > SUN_DOWN:
            sys.exit("Too early or too late: nothing was moved.")
        if not sc.is_eq_mode():
            sys.exit("The scope is not in EQ mode: nothing was moved.")
        if here is None or is_stowed(here):
            sys.exit("The arm is closed: open it in the Seestar app first. Nothing was moved.")
        if not sys.stdin.isatty():
            sys.exit("Run this in a terminal: it waits for a key before each move.")
        folder = Path(args.logs).expanduser()
        folder.mkdir(parents=True, exist_ok=True)
        path = folder / time.strftime("motion-%Y%m%d-%H%M%S.jsonl")
        for sig in (signal.SIGTERM, signal.SIGHUP):  # a dropped connection stops the mount too
            signal.signal(sig, signal.default_int_handler)
        with path.open("w") as log:
            link = Recorder(sc, sky, log, ask=True)
            print("\nNOW FOR REAL")
            try:
                run(link, sky, pretend)
            except (KeyboardInterrupt, EOFError):
                stop(link)
            except Exception as e:  # any failure: stop first, then talk about it
                stop(link)
                say(f"      {e}")
                link.log(event="failed", text=str(e))
            closed = finish(link, sky)
        print(f"Log: {path}")
        return 0 if closed else 1
    finally:
        sc.close()


if __name__ == "__main__":
    sys.exit(main())
