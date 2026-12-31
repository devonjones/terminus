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
import json
import signal
import sys
import time
from pathlib import Path

from terminus.alpaca import Alpaca
from terminus.client import SeestarError
from terminus.sweep import Pointer, PointingError, Sky, SunGuard, ang_sep, is_stowed, wrap_ra

SUN_DOWN = -10.0
LOWEST = 19.0  # deg: no target nearer the ground, whatever stands around the scope
CONE, STEP = 30.0, 5.0
STOP_AFTER_S = 3.0
STILL_S = 2.5  # this long without motion ends a slew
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


class Recorder:
    """The link `Pointer` drives. Every motion passes `allow` first and is logged."""

    def __init__(self, sc, sky, log, ask):
        self.sc, self.sky, self.log_file, self.ask = sc, sky, log, ask
        self.stop_after, self.n, self.parking = None, 0, False
        self.min_alt_deg = getattr(sc, "min_alt_deg", 0.0)
        self.escape_floor_deg = getattr(sc, "escape_floor_deg", 5.0)
        self.equ_coord, self.moving, self.abort = sc.equ_coord, sc.moving, sc.abort

    def log(self, **entry):
        if self.log_file:
            self.log_file.write(json.dumps({"t": round(time.time(), 3), **entry}) + "\n")
            self.log_file.flush()

    def allow(self, what):
        if self.ask:
            input(f"    Enter = {what}, Ctrl-C = stop: ")
            sun = self.sky.sun()[1]  # after the wait: nobody knows how long that was
            if sun > SUN_DOWN and not self.parking:  # closing late is better than not closing
                raise SunGuard(f"the Sun is at altitude {sun:.1f}; it must be under {SUN_DOWN:g}")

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
        if alt < LOWEST:
            raise SunGuard(f"altitude {alt:.0f} is too low for this script")
        self.allow("move")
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
        """Send the goto and log the mount until it stands still."""
        path, began, still, stop_sent = [], time.time(), time.time(), False
        self.sc.goto(ra, dec)
        while True:
            now = time.time()
            rd, moving = self.sc.equ_coord(), self.sc.moving()
            self.log(event="at", n=self.n, rd=rd, moving=moving, took=round(time.time() - now, 3))
            if rd:
                path.append((now - began, *rd))
            last = path[-2:]
            if moving or (len(last) == 2 and ang_sep(*_deg(last[0]), *_deg(last[1])) > 0.05):
                still = now
            if self.stop_after and not stop_sent and now - began >= self.stop_after:
                self.sc.abort()
                self.log(event="abort", n=self.n)
                stop_sent = True
            if now - still > STILL_S:
                break
            if now - began > SLEW_LIMIT_S:
                raise SeestarError(f"still moving after {SLEW_LIMIT_S:.0f} s")
            time.sleep(0.2)
        if len(path) < 2:
            raise SeestarError("the mount does not say where it is")
        off = ang_sep(*_deg(path[-1]), ra * 15.0, dec)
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
    ptr = (Pointer if real else Planner)(link, sky, CONE, STEP)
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
    try:
        link.abort()
        link.log(event="abort")
        print("\nStop sent. Look at the scope: if it still moves, switch it off.")
    except (SeestarError, OSError) as e:
        print(f"\nCOULD NOT STOP IT ({e}): SWITCH THE SCOPE OFF.")


def finish(link, sky):
    """Park, and say whether the arm closed. True if it did."""
    print("Parking")
    link.parking, link.stop_after = True, None
    try:
        (Pointer if link.ask else Planner)(link, sky, CONE, STEP).park()
        for _ in range(5):  # a park can be reported and not happen: look for a while
            time.sleep(1.0 if link.ask else 0.0)
            if not is_stowed(link.equ_coord()):
                raise PointingError("the mount no longer reads as closed")
    except (KeyboardInterrupt, EOFError):
        stop(link)
    except (SunGuard, PointingError, SeestarError, OSError) as e:
        print(f"      {e}")
        link.log(event="park failed", text=str(e))
    else:
        link.log(event="parked")
        if link.ask:
            print("THE ARM IS CLOSED, the mount says (Dec -90). Look at it to be sure.")
        return True
    print("THE ARM IS NOT CLOSED. Close it in the Seestar app before the Sun comes up.")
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
        if not 30.0 <= lat <= 55.0:
            sys.exit("the moves are chosen for latitudes 30 to 55 north")
        sky = Sky(lat, lon)
        sun, here = sky.sun()[1], sc.equ_coord()
        print("THE PLAN")
        night = PretendSun(sky, (0.0, -30.0))
        plan = Recorder(NoMount(here or (0.0, 30.0)), night, None, ask=False)
        pretend = run(plan, night)
        finish(plan, night)
        print("END OF THE PLAN. Nothing has moved.")
        print(f"\nThe Sun is at altitude {sun:.1f}. It must be under {SUN_DOWN:g}.")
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
            except (SunGuard, PointingError, SeestarError, OSError) as e:
                link.log(event="failed", text=str(e))
                print(f"      {e}")
                stop(link)
            closed = finish(link, sky)
        print(f"Log: {path}")
        return 0 if closed else 1
    finally:
        sc.close()


if __name__ == "__main__":
    sys.exit(main())
