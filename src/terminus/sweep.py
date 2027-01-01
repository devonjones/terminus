"""Horizon sweep: point the Seestar around the sky and, at each azimuth, find
the altitude where clear sky meets an obstruction.

Coordinates: pointing is by RA/Dec goto (reliable in EQ mode) with az/alt
converted through astropy for the moment of pointing, so the mask is in TRUE
az/alt to the accuracy of the polar alignment.

Safety: the mount slews along its RA and Dec axes, so a goto traces a path
through RA/Dec space rather than through az/alt. The axes may drive together or
in sequence, so a goto is checked for all of the RA/Dec rectangle between its ends
(`path_min_sep`) against the Sun's live position before any motion. A path inside
`sun_cone_deg` is refused, after routes round, under and over the Sun are tried. Endpoint-only checks are not sufficient — they let the tube swing
across the Sun between two safe positions.
"""

import datetime
import itertools
import json
import logging
import math
import os
import sys
import time
import warnings

import numpy as np

from .client import SeestarError

warnings.filterwarnings("ignore")
import astropy.units as u  # noqa: E402
from astropy.coordinates import AltAz, EarthLocation, SkyCoord, get_sun  # noqa: E402
from astropy.time import Time  # noqa: E402

SETTLE = 1.5
log = logging.getLogger(__name__)
GOTO_TIMEOUT = 90
# Routes are sampled between waypoints; a sample may land a little under the
# floor on a leg whose ends are on it, so the route check allows this much.
ROUTE_FLOOR_SLACK_DEG = 0.5
SKY_REF_MAX_AGE = 420  # re-measure open-sky brightness at least this often (s)
ARRIVE_DEG = 0.6  # goto counts as arrived within this true angular distance
PROGRESS_DEG = 0.5  # a closing of at least this much counts as progress
NO_PROGRESS_S = 25.0  # ...and this long without any ends the attempt
# A never-moved goto whose target sits within cone + this of the Sun reads as
# the mount's OWN solar protection refusing (observed 2026-08-07 at ~35 deg
# with a 30 deg cone), and is treated as Sun-blocked rather than a mount fault.
FIRMWARE_SUN_MARGIN = 10.0
MAX_TARGET_DEC = 88.5  # never command a goto nearer a pole than this
MAX_VIA_DEC = 80.0  # a waypoint nearer a pole than this is unreachable: RA is
#                     singular there and the mount cannot converge
DETOUR_STEP_DEG = 10.0  # spacing of the places a detour may step aside to


class SunGuard(Exception):
    pass


class PointingUnreadable(SunGuard):
    """The mount's position cannot be read, so no slew can be Sun-checked.

    A SunGuard subclass because the refusal is the same safe behaviour — do not
    move blind — but the CAUSE is a dead control channel, not Sun geometry.
    Thursday's live run burned candidate after candidate on this at seconds
    each: every loop treats SunGuard as an ordinary feasibility skip, which is
    right for the Sun and wrong for a scope that has stopped answering. Being
    a subclass keeps every existing handler safe while letting the orient loop
    count these separately and back off (reconnect, wait, or stop cleanly).
    """

    pass


class PointingError(Exception):
    """A slew did not arrive where it was told to go.

    `partial` carries whatever a sweep had measured before it gave up, so an
    abort late in a multi-hour run does not throw the night away. It defaults to
    None at CLASS level deliberately: `_goto_wait` raises this from deep inside a
    slew where no sweep state exists, and a caller reading `.partial` on one of
    those must get None rather than AttributeError.
    """

    partial = None


def _now():
    return Time(datetime.datetime.now(datetime.UTC))


def wrap180(d):
    return (d + 180.0) % 360.0 - 180.0


def ang_sep(az1, alt1, az2, alt2):
    a1, d1, a2, d2 = map(math.radians, (az1, alt1, az2, alt2))
    c = math.sin(d1) * math.sin(d2) + math.cos(d1) * math.cos(d2) * math.cos(a1 - a2)
    return math.degrees(math.acos(max(-1.0, min(1.0, c))))


IN_SUN_RULE = "the telescope is in direct sun: nothing within 90 deg of the Sun's azimuth"


def sun_clearance(az, alt, saz, salt, cone, in_sun):
    """Degrees from the Sun, to compare with `cone`.

    In direct sun Devon's rule (2026-10-05) bans the half of the sky within 90 deg of
    the Sun's azimuth, at any altitude. That half ends at an upright plane, so what
    counts is the angle to the plane, negative inside, with `cone` added: every
    "clearance >= cone" then means outside the ban. It is a true angle on the sky, so
    the room a slew leaves for its landing error holds at this edge too.
    """
    sep = ang_sep(az, alt, saz, salt)
    if not in_sun:
        return sep
    behind = -math.cos(math.radians(alt)) * math.cos(math.radians(az - saz))
    return min(sep, cone + math.degrees(math.asin(max(-1.0, min(1.0, behind)))))


class Sky:
    """Coordinate transforms and Sun position for one observing site."""

    def __init__(self, lat, lon, elev_m=0.0):
        self.loc = EarthLocation(lat=lat * u.deg, lon=lon * u.deg, height=elev_m * u.m)

    def altaz_to_radec(self, az, alt, when=None):
        c = SkyCoord(
            AltAz(az=az * u.deg, alt=alt * u.deg, obstime=when or _now(), location=self.loc)
        ).icrs
        return c.ra.hourangle, c.dec.deg

    def radec_to_altaz(self, ra_h, dec_d, when=None):
        dec_d = np.clip(dec_d, -90.0, 90.0)  # a path interpolated to a pole can overshoot by 1e-14
        aa = SkyCoord(ra=ra_h * u.hourangle, dec=dec_d * u.deg).transform_to(
            AltAz(obstime=when or _now(), location=self.loc)
        )
        return aa.az.deg, aa.alt.deg

    def sun(self, when=None):
        now = when or _now()
        s = get_sun(now).transform_to(AltAz(obstime=now, location=self.loc))
        return float(s.az.deg), float(s.alt.deg)


# ---- classifier -----------------------------------------------------------
# Sky is the light source; everything terrestrial is lit BY it and silhouettes
# darker. Luminance is therefore the robust discriminator, and it holds whether
# the sky is blue, overcast, or twilight-lit. Colour alone does not work: a dark
# branch silhouetted against bright sky still reads blue (scattered skylight plus
# optical blur), so a blue-dominance test scores obstructions as sky.
#
# Clouds are bright, so they classify as sky — which is what a HORIZON mask wants:
# it records permanent terrain, not weather.
SKY_LUM_FRACTION = 0.55  # a pixel below this fraction of the sky reference is obstruction


def sky_reference(rgb):
    """Brightness level representing open sky in this frame (95th percentile)."""
    return float(np.percentile(rgb.sum(2) / 3.0, 95))


def classify(rgb, sky_ref=None):
    """Return (sky, veg, structure, median_lum) area fractions.

    sky_ref: the luminance of open sky, from a known-clear frame in the same
    column (see `sky_reference`). Passing it makes the split absolute, so a frame
    filled entirely with obstruction is still recognised as dark. Without it the
    frame's own 95th percentile is used, which only works when the frame contains
    some sky.

    Vegetation vs structure is a best-effort tag on the obstruction pixels and is
    only meaningful in daylight; near sunset everything silhouettes to neutral
    black and obstructions come back as 'structure'.
    """
    r, g, b = rgb[..., 0], rgb[..., 1], rgb[..., 2]
    lum = (r + g + b) / 3.0
    ref = sky_ref if sky_ref else sky_reference(rgb)
    sky = lum >= SKY_LUM_FRACTION * ref
    obstr = ~sky
    veg = obstr & (g > b) & (r > b) & ((g - b) > 0.10 * (g + 1.0))
    structure = obstr & ~veg
    return float(sky.mean()), float(veg.mean()), float(structure.mean()), float(np.median(lum))


# Below this Sun altitude the scope's colour tagging is not evidence about the
# obstruction, only about the light. `classify` calls a pixel vegetation when it
# is green-dominant; a silhouette is neutral, fails that test, and falls into
# `structure = obstr & ~veg` by default. So after sunset EVERY column comes back
# "structure", stated with exactly the confidence of a real daylight reading.
#
# Zero is the honest boundary rather than a tuned one: it is where direct
# illumination stops. It is not the whole problem — for some minutes either side
# of it the light is strongly reddened, which pushes r and g above b across the
# whole frame and biases the test the other way. Nobody has measured how wide
# that window is, so this does not pretend to correct for it.
DAYLIGHT_TYPE_MIN_ALT = 0.0


def obstruction_type(veg_frac, struct_frac, sun_alt=None):
    """Vegetation or structure, from colour — a DAYLIGHT-ONLY hint.

    Returns "" when the Sun is down, meaning "this instrument cannot tell". That
    is a different claim from "structure" and must not be written as one: the
    mask is consumed by other software, so a type in it has to have been
    measured. Which instrument did the measuring is recorded alongside it; see
    `type_source` in `export.write_mask`.

    `sun_alt` of None means the caller did not say, and keeps the old behaviour
    so a hand-run daylight probe still works.
    """
    if veg_frac + struct_frac < 0.15:
        return "open"
    if sun_alt is not None and sun_alt < DAYLIGHT_TYPE_MIN_ALT:
        return ""
    return "tree" if veg_frac >= struct_frac else "structure"


# ---- path-safe pointing ---------------------------------------------------
SUN_SAFE_ALT = -3.0  # below this the Sun is occulted by the Earth and harmless
#                      (refraction lifts it about 0.6 deg, so this keeps margin)
PATH_SAMPLES = 40  # points sampled along a candidate slew path when Sun-checking


def wrap_ra(d_hours):
    """Shortest signed RA difference, in hours."""
    return (d_hours + 12.0) % 24.0 - 12.0


def is_stowed(rd):
    """Is the mount parked with its arm closed? The stow is Dec -90, so this
    reads from the pointing alone. Only -90: the north pole is a real pointing.

    Worth checking because a stowed mount answers every query and never moves,
    so each goto times out as "did not arrive", which looks like a pointing bug.
    """
    return rd is not None and float(rd[1]) < -89.5


class Pointer:
    """Points the scope by RA/Dec goto, refusing any slew whose PATH approaches
    the Sun.

    The mount moves along its RA and Dec axes, so a slew traces a path through
    RA/Dec space — not through az/alt. Checking only the endpoints (or stepping
    in az/alt) can therefore miss a tube that swings across the Sun in between.
    Because the mount may drive the two axes together or one-then-the-other, a
    direct slew must keep the whole RA/Dec rectangle between its ends clear of the
    Sun. If it does not, a route driven one axis at a time and one "over the top"
    (via high altitude) are tried, and then the same again after `_turn_away`.

    `in_sun`: the telescope stands in direct sun, so `sun_clearance`'s ban holds. Only
    the human's word changes it, and it may change between two legs of a slew. It is the
    default, so that code which forgets to ask errs on the safe side.
    """

    def __init__(self, sc, sky, cone, slew_step, dry=False, in_sun=True):
        self.in_sun = in_sun
        self._swing = (None, None)  # _sun_swing's last answer
        self.notice = None  # what the last point_to did beyond what was asked, for the user
        self.sc, self.sky, self.cone, self.slew_step, self.dry = sc, sky, cone, slew_step, dry
        # A link that knows its mount's limits declares them (alpaca.Alpaca).
        for attr, key in (
            ("MIN_ALT_DEG", "min_alt_deg"),
            ("ESCAPE_TURN_FLOOR_DEG", "escape_floor_deg"),
        ):
            v = getattr(sc, key, None)
            if isinstance(v, (int, float)) and not isinstance(v, bool):
                setattr(self, attr, float(v))
        # Consecutive never-moved gotos reclassified as the mount's own solar
        # protection. Reset by any observed motion; capped, because the same
        # motionless signature belongs to a stowed or jammed arm, and near
        # local noon the reclass band covers most of the sky (round 1's P2).
        self._sun_refusals = 0

    def current_azalt(self):
        rd = self.sc.equ_coord()
        if rd is None:
            raise PointingUnreadable("cannot read the current pointing")
        return self.sky.radec_to_altaz(*rd)

    SUN_ROOM_MIN = 5.0  # how long a goto may take, for what the ban's edge moves meanwhile

    def _clearance(self, az, alt, saz, salt, room=1.0):
        """`sun_clearance`, in direct sun the least of now and the next SUN_ROOM_MIN (or the
        part `room` of it): under a high Sun its azimuth, and the ban with it, turns by
        degrees during one slew."""
        if not self.in_sun:
            return sun_clearance(az, alt, saz, salt, self.cone, False)
        least, most = self._sun_swing(saz, salt)
        k = math.ceil(room * (len(least) - 1))
        # The worst of a whole swing is where the Sun comes nearest the azimuth asked about.
        mid = (least[k] + most[k]) / 2.0
        turn = min(max(mid + wrap180(az - saz - mid), least[k]), most[k])
        return sun_clearance(az, alt, saz + turn, salt, self.cone, True)

    def _sun_swing(self, saz, salt):
        """How far the Sun's azimuth turns to either side by each of the next half minutes:
        (least, most), in degrees. By hour angle, because near the zenith it swings round
        in moments, which no rate at the start foretells."""
        if self._swing[0] != (saz, salt):
            lat, a, h = np.radians([self.sky.loc.lat.deg, saz, salt])
            sin, cos = np.sin(lat), np.cos(lat)
            east, north, up = np.cos(h) * np.sin(a), np.cos(h) * np.cos(a), np.sin(h)
            along, out = north * cos + up * sin, up * cos - north * sin  # the sky's axis
            minutes = np.linspace(0.0, self.SUN_ROOM_MIN, 11)
            ha = np.arctan2(-east, out) + np.radians(minutes / 4.0)
            r = np.hypot(east, out)
            az = np.degrees(np.arctan2(-r * np.sin(ha), along * cos - r * np.cos(ha) * sin))
            turned = np.concatenate([[0.0], np.cumsum(wrap180(np.diff(az)))])
            swing = np.minimum.accumulate(turned), np.maximum.accumulate(turned)
            self._swing = (saz, salt), tuple(side.tolist() for side in swing)
        return self._swing[1]

    BY_HAND = (
        "The arm is still open. Cover the telescope, or turn it away from the Sun by hand. "
        "terminus moves it again once the Sun has set, or once a person at the telescope "
        "says it is in shade (the app's switch, or --in-shade)."
    )

    def _sun_check(self, az, alt):
        saz, salt = self.sky.sun()
        if salt < SUN_SAFE_ALT:
            return  # the Earth is between the optics and the Sun
        sep = sun_clearance(az, alt, saz, salt, self.cone, self.in_sun)
        if self.in_sun and sep < self.cone:
            raise SunGuard(f"({az:.0f},{alt:.0f}) is refused; {IN_SUN_RULE} ({saz:.0f})")
        if sep < self.cone:
            raise SunGuard(f"({az:.0f},{alt:.0f}) is {sep:.1f} deg from Sun (< {self.cone})")

    def _inside_ban(self, soon=False):
        """Where the tube is, (ra, dec), if it is inside the direct-sun ban, or with `soon`
        will be within SUN_ROOM_MIN; else None."""
        saz, salt = self.sky.sun()
        if not self.in_sun or salt < SUN_SAFE_ALT:
            return None
        rd = self._read_pointing()
        if is_stowed(rd):
            raise PointingError("the arm is closed: open it in the Seestar app first")
        at = self.sky.radec_to_altaz(*rd)
        if soon:
            clear = self._clearance(*at, saz, salt)
        else:
            clear = sun_clearance(*at, saz, salt, self.cone, True)
        return rd if clear < self.cone else None

    def _leave_ban(self):
        """Turn a tube that is inside the direct-sun ban out of it: Devon's one exception
        to it (2027-01-01, LESSONS D-19). Small steps, and none at all unless the whole way
        out, worked out again before each, ends every step further from the Sun."""
        at = self._inside_ban(soon=True)
        if at is None:
            return
        try:
            self._turn_out(at)
        except (SunGuard, PointingError, SeestarError, OSError) as e:
            why = str(e).rstrip(". ")
            if not why.startswith("not moving"):
                why = f"stopped turning away from the Sun: {why}"
            raise type(e)(f"{why}. {self.BY_HAND}") from e

    def _turn_out(self, at):
        az, alt = self.sky.radec_to_altaz(*at)
        there = (
            f"{IN_SUN_RULE} may move, and the tube is there or soon will be: ({az:.0f},{alt:.0f})"
        )
        for taken in range(self.MAX_LEAVING_STEPS):
            cur = self._read_pointing()
            if ang_sep(cur[0] * 15.0, cur[1], at[0] * 15.0, at[1]) > 2 * ARRIVE_DEG:
                raise SunGuard("the mount is not where it was sent")
            plan = self._plan_leaving(cur)
            if plan is None and self._inside_ban() is None:
                plan = []  # the ban only comes near: an ordinary slew may still get away from it
            if plan is None:
                begun = "" if taken else f"not moving: {there}. "
                raise SunGuard(f"{begun}No way out surely leads away from the Sun")
            if not plan:
                if taken:
                    self.notice = (
                        f"The tube was on the Sun's side, or about to be, at ({az:.0f},{alt:.0f}), and was turned "
                        "away from the Sun."
                    )
                return
            if not taken:
                log.warning("%s; turning it away in %d small steps", there, len(plan))
            self._goto_wait(*plan[0], 0.3, True)
            at = plan[0]
        raise SunGuard("too many steps")

    MAX_LEAVING_STEPS = 40

    def _plan_leaving(self, cur):
        """The steps out of the ban from `cur`, or None if they cannot all be promised."""
        plan, sun = [], self.sky.sun()
        while len(plan) < self.MAX_LEAVING_STEPS:
            here = self._clearance(*self.sky.radec_to_altaz(*cur), *sun)
            if here >= self.cone + self.ESCAPE_MARGIN_DEG:
                return plan
            cur = self._step_away(cur, 0.0, leaving=True)
            if cur is None:
                return None
            plan.append(cur)
        return None

    def _gain_from(self, rd):
        """How much further from the Sun than `rd` a place is, in true degrees: for the Sun
        now or 10 min on, whichever gives less."""
        here = self.sky.radec_to_altaz(*rd)
        suns = [self.sky.sun(), self.sky.sun(_now() + datetime.timedelta(minutes=10))]
        was = [ang_sep(*here, *sun) for sun in suns]
        return lambda az, alt, room=1.0: min(
            ang_sep(az, alt, *sun) - w for sun, w in zip(suns, was, strict=True)
        )

    # A leg longer than this in RA is split, so a goto cannot quietly take the
    # short way round when the route deliberately goes the long way.
    MAX_RA_LEG_H = 6.0

    ESCAPE_MARGIN_DEG = 5.0  # clear the cone by this much, not merely reach its edge

    def safe_depth(self):
        """How far below the horizon every azimuth is clear of the Sun.

        Devon's observation, and it is a better rule than anything angular. For a
        tube at altitude -h and the Sun at +s, the smallest separation over ALL
        azimuths is s + h, reached only when they share one. So below the horizon
        there is always a depth at which the whole circle is safe, and it is
        arithmetic rather than a search:

            h = (cone + margin) - s,  never less than zero

        The deepest it ever demands is the cone plus the margin, and only when
        the Sun is already on the horizon — which is when it matters least. With
        the Sun high, in the middle of the day when the danger is greatest, the
        horizon itself is already clear and h is zero.

        This is why descending beats climbing as an escape. Climbing away can be
        blocked, because a summer Sun near the meridian is most of the way up the
        sky. The ground is never in the way of pointing at the ground.
        """
        _saz, salt = self.sky.sun()
        if salt < SUN_SAFE_ALT:
            return 0.0
        return max(0.0, (self.cone + self.ESCAPE_MARGIN_DEG) - salt)

    def escape_turn(self, az, alt):
        """Which way to turn in azimuth to get away from the Sun: +1 or -1.

        Devon's rule, and it is provable rather than heuristic: from ANY trapped
        pointing at least one azimuth direction increases separation. Checked
        exhaustively over 1071 trapped pointings at four Sun altitudes and there
        is no case where neither helps. The only pointings where turning changes
        nothing are near the zenith, and those are already 65 degrees clear.

        Better than descending, which was the previous escape, because it asks
        the mount for nothing it has not already been seen to do — how far below
        the horizon it can point is still unknown. The corridor still descends,
        because travelling BELOW the horizon is clear at every azimuth at once;
        but getting OUT needs only a turn.
        """
        saz, salt = self.sky.sun()
        step = max(1.0, float(self.slew_step))
        cw = ang_sep((az + step) % 360.0, alt, saz, salt)
        ccw = ang_sep((az - step) % 360.0, alt, saz, salt)
        if abs(cw - ccw) > 1e-9:
            return 1.0 if cw > ccw else -1.0
        # A TIE means the tube shares the Sun's azimuth and differs only in
        # altitude, so neither turn is momentarily better. Devon's tiebreak, and
        # it is the one with physics behind it: turn AGAINST the Sun's own drift.
        # Turning the way it is already going lets it follow, eroding what the
        # turn just bought; turning the other way opens the gap from both ends.
        return -1.0 if self.sun_drift() > 0 else 1.0

    def sun_drift(self, minutes=10.0):
        """Sign of the Sun's azimuth motion: positive when it is increasing.

        Measured rather than assumed from the hemisphere, because the assumption
        has exceptions — inside the tropics the Sun can pass north and the
        azimuth motion is not monotonic through the day.
        """
        saz, _ = self.sky.sun()
        try:
            later, _ = self.sky.sun(_now() + datetime.timedelta(minutes=minutes))
        except TypeError:
            # A test double with no clock. Fall back to the hemisphere, which is
            # right everywhere the exception above does not apply.
            return 1.0 if self.sky.loc.lat.deg >= 0 else -1.0
        return wrap180(later - saz)

    def escape_target(self, az, alt):
        """A safe pointing reached by TURNING at the current altitude."""
        saz, salt = self.sky.sun()
        want = self.cone + self.ESCAPE_MARGIN_DEG
        if salt < SUN_SAFE_ALT or ang_sep(az, alt, saz, salt) >= want:
            return az, alt
        turn = self.escape_turn(az, alt)
        step = max(1.0, float(self.slew_step))
        here = az
        for _ in range(int(360.0 / step) + 1):
            here = (here + turn * step) % 360.0
            if ang_sep(here, alt, saz, salt) >= want:
                return here, alt
        # Turning alone never cleared it. That needs the tube near the zenith AND
        # the Sun near it too, which a mid-latitude site cannot produce — so this
        # is a guard against a sky we do not have, not a case we expect.
        return az, -self.safe_depth()

    def _escape_turn_alt(self, az, alt, here_sep):
        """The altitude to turn at: the tube's own, or the floor above it. The turn
        is safe because every step at one altitude gains separation; the climb to
        the floor has no such promise, so it is taken only if no point on it is
        nearer the Sun than the tube already is."""
        floor = self.ESCAPE_TURN_FLOOR_DEG
        if floor is None or alt >= floor:
            return alt
        saz, salt = self.sky.sun()
        climb = np.linspace(alt, floor, 11)
        if min(ang_sep(az, a, saz, salt) for a in climb) < here_sep:
            raise SunGuard(
                f"cannot get clear: this mount will not turn below {floor:g} deg, and "
                f"climbing there from {alt:.1f} brings the tube nearer the Sun. "
                "Cover the aperture and move it by hand."
            )
        return floor

    def escape(self):
        """Get the tube out of the cone. Returns the pointing it reached.

        THE GUARD USED TO REFUSE EVERY SLEW WHEN THE TUBE WAS ALREADY INSIDE THE
        CONE, INCLUDING A SLEW STRAIGHT AWAY FROM THE SUN. That is not caution,
        it is a trap: the software welds the instrument in the one place it must
        not stay. And it is not exotic — the Sun moves 15 degrees an hour, so a
        tube parked outside the cone and left alone is overtaken by it.

        Turning in short steps at the current altitude, because each step is a
        small goto the mount has no room to reinterpret, and each one increases
        separation. That is what makes the JOURNEY safe rather than only its
        destination.
        """
        az, alt = self.current_azalt()
        saz, salt = self.sky.sun()
        if salt < SUN_SAFE_ALT or ang_sep(az, alt, saz, salt) >= self.cone:
            return az, alt
        here_sep = ang_sep(az, alt, saz, salt)
        target_az, target_alt = self.escape_target(az, alt)
        step = max(1.0, float(self.slew_step))
        cleared = False
        if abs(target_alt - alt) < 1e-9:
            turn_alt = self._escape_turn_alt(az, alt, here_sep)
            turn = self.escape_turn(az, turn_alt)
            if turn_alt != alt:  # the climb as checked: straight up this azimuth, in steps
                for a in [*np.arange(alt + step, turn_alt, step), turn_alt]:
                    self._goto_wait(*self.sky.altaz_to_radec(az, float(a)), 0.3)
            here, turned = az, 0.0
            cleared = True
            while ang_sep(here, turn_alt, *self.sky.sun()) < self.cone + self.ESCAPE_MARGIN_DEG:
                here = (here + turn * step) % 360.0
                turned += step
                # THE TURN OBEYS THE POLE LIMIT LIKE EVERY OTHER MOTION. Every
                # slew elsewhere routes through `avoid_pole`, and the route-over-
                # the-top fallback refuses any waypoint past MAX_VIA_DEC, because
                # RA is singular there and a live sweep has already stalled at
                # Dec 89.8. This loop stepped raw. Turning north at a mid-latitude
                # site walks straight up in declination: from az 25 alt 38 at
                # 39.8N, five 5-degree steps reach Dec 85.6 — and the step that
                # finally clears the cone is the one that crosses the limit.
                # Stalling there strands the tube mid-escape, in the one manoeuvre
                # whose whole job is guaranteeing an exit, so the turn gives up
                # and the descent takes over.
                _, dec = self.sky.altaz_to_radec(here, turn_alt)
                if abs(dec) > MAX_VIA_DEC or turned > 360.0:
                    cleared = False
                    break
                self._goto_wait(*self.sky.altaz_to_radec(here, turn_alt), 0.3)
        if not cleared:
            # Descending is the escape that asks the mount for nothing exotic:
            # the ground is never in the way of pointing at the ground. But the
            # floor is real, so this refuses rather than commanding a slew the
            # mount cannot make — the same guard `corridor_alt` already applies.
            want = target_alt if abs(target_alt - alt) >= 1e-9 else -self.safe_depth()
            if want < self.MIN_ALT_DEG:
                raise SunGuard(
                    f"cannot get clear: turning is blocked and clearing the cone needs "
                    f"altitude {want:.1f}, below this mount's floor of {self.MIN_ALT_DEG:.1f}. "
                    "Cover the aperture and move it by hand."
                )
            alt_now = alt
            while alt_now > want + 1e-9:
                alt_now = max(want, alt_now - step)
                self._goto_wait(*self.sky.altaz_to_radec(az, alt_now), 0.3)
        out = self.current_azalt()
        if ang_sep(*out, *self.sky.sun()) < self.cone:
            raise SunGuard(
                f"tried to get clear and reached {out[0]:.0f},{out[1]:.0f}, still "
                f"{ang_sep(*out, *self.sky.sun()):.1f} deg from the Sun (was {here_sep:.1f}). "
                "Cover the aperture and move it by hand."
            )
        return out

    # HOW FAR BELOW THE HORIZON THE NATIVE LINK CAN POINT IS NOT KNOWN (a link
    # that knows its floor declares it: alpaca.Alpaca.min_alt_deg). It was
    # observed at -1.1 degrees on 2026-08-05, which proves only that below the
    # horizon is reachable at all. The corridor below needs more than that when
    # the Sun is low, so this is a configurable floor rather than an assumption,
    # and the code says plainly when the corridor is unavailable instead of
    # commanding a slew the mount may refuse. See terminus-64: measuring it is a
    # five-minute job with the scope in hand and it turns this constant into a
    # fact.
    MIN_ALT_DEG = -5.0
    # The lowest altitude an escape may turn at, or None. The Alpaca driver refuses
    # targets a few degrees up as "below horizon" when its own model is unsolved
    # (2026-10-07: alt 2.7 refused), so its link sets 5; the native link turns
    # wherever the tube is.
    ESCAPE_TURN_FLOOR_DEG = None

    def corridor_alt(self):
        """Depth for a transit that is safe at EVERY azimuth, or None.

        Devon's route: get below the horizon and the whole circle opens up, in
        either direction. `safe_depth` gives how far down that is; this checks
        the mount can actually reach it.
        """
        want = -self.safe_depth()
        if want < self.MIN_ALT_DEG:
            return None  # the mount cannot get deep enough for the Sun's height
        return min(want, 0.0)

    def corridor_route(self, az0, alt0, az1, alt1, clockwise, step=None):
        """Descend, travel in azimuth, come back up. Waypoints in RA/Dec.

        Three legs, and each is safe for its own reason. Descending at a fixed
        azimuth moves monotonically away from a Sun that is above. Travelling
        below the horizon is safe at every azimuth by construction — that is what
        `safe_depth` computes. Ascending at the destination is the descent in
        reverse, at an azimuth already chosen to be clear.

        Both directions are offered because both exist, and one may be much
        shorter. The azimuth leg is stepped rather than commanded as one goto:
        each step is short enough that the mount has no room to route creatively,
        and the whole leg stays at one altitude, which is what makes the
        guarantee hold along the way and not merely at its ends.
        """
        depth = self.corridor_alt()
        if depth is None:
            return None
        step = max(1.0, float(step or self.slew_step))
        legs = []
        alt = alt0
        while alt > depth + 1e-9:
            alt = max(depth, alt - step)
            legs.append((az0, alt))
        sweep_deg = (az1 - az0) % 360.0 if clockwise else -((az0 - az1) % 360.0)
        n = max(1, int(math.ceil(abs(sweep_deg) / step)))
        for i in range(1, n + 1):
            legs.append(((az0 + sweep_deg * i / n) % 360.0, depth))
        alt = depth
        while alt < alt1 - 1e-9:
            alt = min(alt1, alt + step)
            legs.append((az1, alt))
        return [self.sky.altaz_to_radec(a, e) for a, e in legs]

    def routes(self, rd0, rd1):
        """Every explicit route from rd0 to rd1, as (name, waypoints).

        The old design handed the mount ONE goto and had no say in the route it
        took, so it had to assume the worst of three shapes and refuse if any of
        them grazed the Sun. That is why a tube parked in the west could not be
        moved anywhere: hauling declination up at its own RA passed 18.7 degrees
        from the Sun, and that hypothetical leg vetoed every target regardless of
        where the target was.

        Driving the route ourselves dissolves the problem. A leg that changes
        ONLY declination, or ONLY right ascension, is unambiguous — there is no
        other way for the mount to perform it — so a route built from such legs
        is the route that actually happens.

        Both directions round the RA circle are offered, because there are always
        two and only one may be clear. The long way is split into legs under
        MAX_RA_LEG_H so that no single goto can shortcut it back the short way.
        """
        ra0, dec0 = rd0
        ra1, dec1 = rd1
        out = []
        for label, ra_steps in self._ra_ways(ra0, ra1):
            out.append((f"dec_first/{label}", [(ra0 % 24.0, dec1)] + [(r, dec1) for r in ra_steps]))
            out.append(
                (f"ra_first/{label}", [(r, dec0) for r in ra_steps] + [(ra_steps[-1], dec1)])
            )
        return out

    def _ra_ways(self, ra0, ra1):
        """The RA stops from ra0 to ra1, as ("short", stops) and ("long", stops)."""
        short = wrap_ra(ra1 - ra0)
        long_way = short - 24.0 if short > 0 else short + 24.0
        ways = []
        for label, dra in (("short", short), ("long", long_way)):
            n = max(1, int(math.ceil(abs(dra) / self.MAX_RA_LEG_H)))
            # Wrapped, because these are COMMANDED to the mount. RA -3.795 is not
            # a coordinate: the mount reports never arriving, the miss counter
            # reads that as a broken mount, and the run is abandoned three
            # columns later. Safe to wrap only because the legs are split — a
            # step under MAX_RA_LEG_H has an unambiguous shortest direction, so
            # wrapping cannot turn a deliberate long way back into the short one.
            ways.append((label, [(ra0 + dra * (i + 1) / n) % 24.0 for i in range(n)]))
        return ways

    def detours(self, rd0, rd1):
        """Routes that first step ASIDE on one axis, for when every route in
        `routes` is blocked: through a declination, or a right ascension, that is
        neither the start's nor the target's. Single-axis legs, as in `routes`."""
        ra0, dec0 = rd0
        ra1, dec1 = rd1
        out = []
        for dec in np.arange(-MAX_VIA_DEC, MAX_VIA_DEC + 1.0, DETOUR_STEP_DEG).tolist():
            for label, ras in self._ra_ways(ra0, ra1):
                wps = [(ra0 % 24.0, dec), *((r, dec) for r in ras), (ras[-1], dec1)]
                out.append((f"via_dec{dec:+.0f}/{label}", wps))
        for ra in np.arange(0.0, 24.0, DETOUR_STEP_DEG / 15.0).tolist():
            for label0, there in self._ra_ways(ra0, ra):
                for label1, onward in self._ra_ways(ra, ra1):
                    wps = [*((r, dec0) for r in there), (ra, dec1), *((r, dec1) for r in onward)]
                    out.append((f"via_ra{ra:.1f}h/{label0}/{label1}", wps))
        return out

    def _route_altaz(self, rd0, waypoints, samples):
        """(az, alt) along a route, converted in one call: astropy costs about the
        same for one point as for hundreds, and a plan checks many routes."""
        ras, decs, a = [], [], rd0
        t = np.arange(samples + 1) / samples
        for b in waypoints:
            ras.append(a[0] + wrap_ra(b[0] - a[0]) * t)
            decs.append(a[1] + (b[1] - a[1]) * t)
            a = b
        az, alt = self.sky.radec_to_altaz(np.concatenate(ras) % 24.0, np.concatenate(decs))
        return zip(az.tolist(), alt.tolist(), strict=True)

    @staticmethod
    def _sun_room(gone):
        """The part of SUN_ROOM_MIN that may have passed once the axes have turned `gone`
        degrees. It grows from nothing, so that a tube the ban is catching up with can still
        get away, and is whole after 30: a mount far slower than any, at 6 deg a minute."""
        return np.minimum(1.0, np.asarray(gone) / 30.0).tolist()

    def _route_room(self, rd0, waypoints, samples):
        """`_sun_room` at each point of `_route_altaz`, and whole at the last: the tube stays
        there, and must not have to be turned away again at once."""
        gone, out, t = 0.0, [], np.arange(samples + 1) / samples
        for a, b in itertools.pairwise([rd0, *waypoints]):
            leg = self.route_cost(a, [b])
            out.append(gone + leg * t)
            gone += leg
        return [*self._sun_room(np.concatenate(out))[:-1], 1.0]

    def route_min_sep(self, rd0, waypoints, samples=PATH_SAMPLES):
        """Smallest Sun separation along an explicit route. Sun read at call time.

        RA IS INTERPOLATED THE SHORT WAY ROUND, via `wrap_ra`, exactly as
        `path_min_sep` below already did. Without it a leg crossing 0h/24h — say
        23.64h to 0.10h, a real 0.46h step — was walked as a 23.5h journey
        BACKWARDS through the whole opposite sky, and every sample in between was
        a pointing the mount never visits.

        Both directions of that are wrong, and the dangerous one is not the
        obvious one. It invents close approaches, which merely refuses a safe
        route; but it equally samples the long way round past a leg whose REAL
        path grazes the Sun, and clears it. SAFE-01 failing on a technicality —
        it did check a path, just not the one the mount flies.
        """
        saz, salt = self.sky.sun()
        if salt < SUN_SAFE_ALT:
            return 180.0
        return min(
            self._clearance(*p, saz, salt, room)
            for p, room in zip(
                self._route_altaz(rd0, waypoints, samples),
                self._route_room(rd0, waypoints, samples),
                strict=True,
            )
        )

    def route_min_alt(self, rd0, waypoints, samples=PATH_SAMPLES):
        """Lowest altitude along a route, sampled as `route_min_sep` samples it.
        A route under the mount's floor is one the mount refuses (Alpaca:
        "below horizon"), so it is no route at all."""
        return min(alt for _az, alt in self._route_altaz(rd0, waypoints, samples))

    @staticmethod
    def route_cost(rd0, waypoints):
        """Total axis travel in degrees.

        Sum of both axes rather than the max: the legs are deliberately
        single-axis, so the mount really does drive them one after another and
        the time is the sum, not the larger.
        """
        cost = 0.0
        a = rd0
        for b in waypoints:
            cost += abs(wrap_ra(b[0] - a[0])) * 15.0 + abs(b[1] - a[1])
            a = b
        return cost

    def plan_route(self, rd0, rd1):
        """A route that never approaches the Sun. None if there is none.

        Plan every shape, discard the ones that come too near the Sun or dip
        under the mount's floor (route_min_alt), take the
        shortest of what is left — rather than requiring that ALL shapes be safe,
        which is a test no route has to pass once we are the one driving.

        If none is left, try the detours. The widest berth wins and cost only breaks
        ties: the mount has refused gotos that were outside our cone (FIRMWARE_SUN_MARGIN).
        """
        candidates = list(self.routes(rd0, rd1))
        # The below-horizon corridor, in both directions. It is usually the
        # longest route and it is the one that always exists, so it belongs in
        # the pool rather than as a fallback — if something shorter is clear,
        # the cost comparison picks that instead.
        az0, alt0 = self.sky.radec_to_altaz(*rd0)
        az1, alt1 = self.sky.radec_to_altaz(*rd1)
        for clockwise in (True, False):
            wps = self.corridor_route(az0, alt0, az1, alt1, clockwise)
            if wps:
                candidates.append((f"corridor/{'cw' if clockwise else 'ccw'}", wps))
        if safe := self._safe_routes(rd0, candidates):
            _sep, cost, name, wps = min(safe, key=lambda t: t[1])
        elif safe := self._safe_routes(rd0, self.detours(rd0, rd1)):
            _sep, cost, name, wps = min(safe, key=lambda t: (-round(t[0]), t[1]))
        else:
            return None
        return name, wps, cost

    @staticmethod
    def landing_error(waypoints):
        """How far off its plan a route of single-axis legs can be flown, in degrees.

        A goto lands anywhere within ARRIVE_DEG. At Dec D that is up to
        asin(sin(ARRIVE_DEG) / cos(D)) of RA, which the mount may carry down to
        the equator by moving Dec first, or pick up there by moving RA first; the
        Dec error adds to it. So a waypoint at Dec 80 needs 3.5 deg, and one at
        Dec 87, 11.6. With the pole itself in reach any RA is possible: 180.
        """
        highest = max(abs(dec) for _ra, dec in waypoints)
        off_ra = math.sin(math.radians(ARRIVE_DEG)) / math.cos(math.radians(highest))
        if off_ra >= 1.0:
            return 180.0
        return math.hypot(ARRIVE_DEG, math.degrees(math.asin(off_ra)))

    def _safe_routes(self, rd0, candidates):
        """The candidates that keep outside the cone by their `landing_error`, and
        above the mount's floor, as (closest approach to the Sun, cost, name, waypoints)."""
        sun_up = self.sky.sun()[1] >= SUN_SAFE_ALT
        return [
            (sep, self.route_cost(rd0, wps), name, wps)
            for name, wps in candidates
            if (sep := self.route_min_sep(rd0, wps))
            >= self.cone + (self.landing_error(wps) if sun_up else 0.0)
            and self.route_min_alt(rd0, wps) >= self.MIN_ALT_DEG - ROUTE_FLOOR_SLACK_DEG
        ]

    def path_min_sep(self, rd0, rd1, margin=None):
        """Smallest Sun separation (deg) a goto from rd0 to rd1 can bring, whatever
        speeds the two axes run at. Sun position is recomputed now, at call time.

        Each axis only moves towards its end, so the tube stays inside the RA/Dec
        rectangle between rd0 and rd1. Its edges are the two ways that move one
        axis at a time. The Sun is either inside it, and some way passes over the
        Sun, or the edges come nearest. Sampling a few ways through the middle is
        not enough: both axes at one speed, the shorter ending first, passed 13 deg
        from a Sun that the diagonal cleared (simulated 2026-12-31).

        `margin`, by default the `landing_error` of rd1, is taken off because the
        goto may land that far away. It grows from nothing at rd0, where the mount
        is known to be: taken off in full there, it would refuse a slew straight
        away from the Sun to a tube just outside the cone.
        """
        saz, salt = self.sky.sun()
        if salt < SUN_SAFE_ALT:
            return 180.0  # Sun is set; no path can approach it
        if margin is None:
            margin = self.landing_error([rd1])
        if self._over_sun(rd0, rd1, self.sky.altaz_to_radec(saz, salt)):
            return 0.0
        return min(
            self._clearance(*p, saz, salt, room) - margin * min(1.0, i / PATH_SAMPLES)
            for corner in ((rd1[0], rd0[1]), (rd0[0], rd1[1]))
            for i, (p, room) in enumerate(
                zip(
                    self._route_altaz(rd0, [corner, rd1], PATH_SAMPLES),
                    self._route_room(rd0, [corner, rd1], PATH_SAMPLES),
                    strict=True,
                )
            )
        )

    @staticmethod
    def _over_sun(rd0, rd1, sun):
        """Is the Sun (ra, dec) inside the RA/Dec rectangle a goto may cross?"""
        dra, to_sun = wrap_ra(rd1[0] - rd0[0]), wrap_ra(sun[0] - rd0[0])
        return min(0.0, dra) <= to_sun <= max(0.0, dra) and (
            min(rd0[1], rd1[1]) <= sun[1] <= max(rd0[1], rd1[1])
        )

    def _one_goto_sep(self, rd0, rd1):
        """`path_min_sep` for a slew sent as a single goto: 0 if it turns further in RA
        than MAX_RA_LEG_H, because `path_min_sep` looks at the short way round and near
        12 h the mount may take the other. Such a slew has to be driven in legs."""
        sep = self.path_min_sep(rd0, rd1)
        far = abs(wrap_ra(rd1[0] - rd0[0])) > self.MAX_RA_LEG_H
        return 0.0 if far and self.sky.sun()[1] >= SUN_SAFE_ALT else sep

    def _moving(self):
        try:
            return bool(self.sc.moving())
        except Exception as e:
            # Unknown counts as still: the goto then gives up on its stall rule.
            log.warning("could not read whether the mount is moving: %s", e)
            return False

    def _goto_wait(self, ra, dec, settle, leaving=False):
        # Before every goto: the human can switch to direct sun, or the Sun catch up with
        # the tube, in the middle of a slew.
        if not leaving and self._inside_ban():
            raise SunGuard(
                f"stopped: {IN_SUN_RULE} may move, and the tube is there. {self.BY_HAND}"
            )
        self.sc.goto(ra, dec)
        deadline = time.time() + GOTO_TIMEOUT
        best = float("inf")
        last_progress = time.time()
        moved = False
        while time.time() < deadline:
            time.sleep(0.7)
            rd = self.sc.equ_coord()
            # True angular separation, never a raw RA difference. RA converges to
            # a singularity at the poles: at this site, due north at altitude
            # ~= latitude IS the celestial pole, so scanning azimuth 0 walks
            # straight onto it and an arcminute of position error there swings RA
            # by hours. A raw-RA test can never be satisfied, which stalled a live
            # sweep at Dec 89.8 that the mount had in fact reached.
            if rd:
                sep = ang_sep(rd[0] * 15.0, rd[1], ra * 15.0, dec)
                if sep < ARRIVE_DEG:
                    self._sun_refusals = 0
                    time.sleep(settle)
                    return
                if sep < best - PROGRESS_DEG:
                    best, last_progress = sep, time.time()
            # Extend while the mount is still CLOSING ON THE TARGET. Extending on
            # motion alone was wrong: a mount that moves without converging
            # renews the deadline forever, and on 2026-08-06 one spent 288
            # seconds doing exactly that — reaching the right declination and
            # never the right RA. Requiring measurable progress turns that into a
            # 25 second failure and, more usefully, tells the difference between
            # "still slewing" and "moving but not arriving".
            stalled = time.time() - last_progress > NO_PROGRESS_S
            # "Moved" is the MOUNT'S OWN motion report, not an inference from
            # the separation. Deriving it from `sep < best` made a stowed mount
            # look like it had moved, because `best` starts at infinity so the
            # first reading always beat it — and the failure then blamed a
            # convergence problem for a closed arm. A stowed mount answers every
            # query and reports no motion; one that is genuinely slewing
            # and failing to converge reports motion the whole time. That is the
            # difference between opening the arm and hunting a pointing bug.
            is_moving = self._moving()
            moved = moved or is_moving
            if is_moving and not stalled:
                deadline = max(deadline, time.time() + GOTO_TIMEOUT)
            elif stalled and not is_moving:
                break
            # Stalled AND still moving: stop EXTENDING the deadline, but let
            # the attempt run to it. A large arm reconfiguration doglegs — on
            # 2026-08-07 a ~120 degree RA swing paused its closure for more
            # than NO_PROGRESS_S mid-path and landed seconds after the old rule
            # gave up, so two consecutive gotos were reported failed while both
            # in fact arrived, and the second failure blamed the position the
            # FIRST goto had just reached. The 2026-08-06 case this rule was
            # built for — moving the whole time, never converging, 288 s —
            # still fails: no progress means no extension, so it ends within
            # GOTO_TIMEOUT of its last real progress instead of unbounded.
        # Never fall through silently. A goto that quietly fails to arrive voids
        # every Sun-safety guarantee: the caller believes the scope is where it
        # asked, and plans the next path from a position the mount never reached.
        # Seen for real with the arm closed — point reported a successful landing
        # while the mount had not moved at all.
        rd = self.sc.equ_coord()
        where = f"RA {rd[0]:.3f} Dec {rd[1]:.2f}" if rd else "unreadable"
        if moved:
            self._sun_refusals = 0
        if not moved:
            # A mount that never moved toward a Sun-adjacent target has
            # plausibly refused it ITSELF: the Seestar's own solar protection
            # is wider than our cone, and on 2026-08-07 it sat motionless on a
            # goto ~35 deg from the Sun that the configured 30 deg cone had
            # cleared. That is a refusal to respect — the firmware agreeing
            # with the guard's purpose — not a mount fault to count toward
            # aborting the run. Gated on the Sun actually being up: a mount
            # that will not move toward a target with the Sun below SAFE_ALT
            # is broken or stowed, whatever direction it faces.
            taz, talt = self.sky.radec_to_altaz(ra, dec)
            saz, salt = self.sky.sun()
            sun_sep = ang_sep(taz, talt, saz, salt)
            if salt >= SUN_SAFE_ALT and sun_sep < self.cone + FIRMWARE_SUN_MARGIN:
                # CAPPED. A frozen mount shares this signature, and near local
                # noon the reclass band can cover most of the reachable sky —
                # unlimited reclassification would log a jammed arm as ordinary
                # Sun-skips for the rest of the run, evading the stuck-mount
                # abort that exists because exactly that has cost sessions.
                # Three in a row with no motion in between stops being solar
                # protection and starts being a mount that cannot move.
                self._sun_refusals += 1
                if self._sun_refusals < 3:
                    raise SunGuard(
                        f"the mount refused to move toward ({taz:.1f},{talt:.1f}), "
                        f"{sun_sep:.1f} deg from the Sun — its own solar protection "
                        "appears wider than the configured cone; treating as Sun-blocked"
                    )
                raise PointingError(
                    f"{self._sun_refusals} consecutive gotos never moved, all near the "
                    "Sun. Solar protection could explain one or two, but a mount whose "
                    "every attempt sits motionless is stowed, jammed or not tracking — "
                    "check the arm."
                )
        why = (
            f"closed to {best:.1f} deg and then stopped improving"
            if moved
            else "never moved toward it at all"
        )
        raise PointingError(
            f"goto did not arrive (wanted RA {ra:.3f} Dec {dec:.2f}, at {where}): {why}. "
            "A mount that is stowed, parked or not tracking never moves; one that moves "
            "but will not converge is usually being asked for a position it cannot reach."
        )

    def avoid_pole(self, az, alt):
        """Nudge a target in azimuth if it lands on a celestial pole.

        Due north at altitude equal to the site latitude IS the pole, so a
        horizon sweep of azimuth 0 walks straight onto it. Pointing there is
        not merely inaccurate: RA becomes undefined, the mount makes enormous
        RA swings to reach nearby targets, and a live sweep stalled there twice.

        Azimuth is nudged rather than altitude because altitude is the quantity
        being measured — moving it would corrupt the horizon reading, whereas a
        degree or two of azimuth is well inside the mask's own resolution. The
        actual azimuth used is returned so callers record what was measured.
        """
        for delta in (0.0, 1.5, -1.5, 3.0, -3.0, 5.0, -5.0):
            cand_az = (az + delta) % 360.0
            _, dec = self.sky.altaz_to_radec(cand_az, alt)
            if abs(dec) <= MAX_TARGET_DEC:
                return cand_az, alt
        # Every nudge still lands on the pole: shift altitude as a last resort
        # so the column yields something rather than aborting the whole sweep.
        return (az + 1.5) % 360.0, alt + 1.5

    def point_to(self, az, alt):
        """Slew to (az, alt) along a Sun-safe path. Returns the final az/alt."""
        self.notice = None
        self._sun_check(az, alt)
        if self.dry:
            return az, alt
        self._leave_ban()
        cur = self.sc.equ_coord()
        if cur is None:
            raise PointingUnreadable("cannot read current pointing; refusing to slew")
        # If the tube is already inside the cone, LEAVE rather than refuse. The
        # old code raised here, which trapped it: every slew was refused,
        # including one straight away from the Sun.
        here = self.sky.radec_to_altaz(*cur)
        saz, salt = self.sky.sun()
        if salt >= SUN_SAFE_ALT and ang_sep(*here, saz, salt) < self.cone:
            self.escape()
            cur = self.sc.equ_coord()
            if cur is None:
                raise PointingUnreadable("lost the pointing during the escape; refusing to slew")
        self._sun_check(*self.sky.radec_to_altaz(*cur))
        az, alt = self.avoid_pole(az, alt)
        if not self._slew(cur, az, alt) and not (
            self._turn_away(az, alt) and self._slew(self._read_pointing(), az, alt)
        ):
            target = self.sky.altaz_to_radec(az, alt)
            now = self._read_pointing()
            direct = self.path_min_sep(now, target, margin=0.0)
            needs = self.cone + self.landing_error([target])
            why = f"a direct slew could pass {direct:.1f} deg from the Sun and needs {needs:.1f}"
            if self.path_min_sep(now, target) >= self.cone:  # refused for its length only
                far = abs(wrap_ra(target[0] - now[0]))
                why = f"a direct slew would turn {far:.1f} h in RA and might go the long way round"
            elif self.in_sun:
                why = f"{IN_SUN_RULE} may be crossed"
            turned = ""
            if ang_sep(cur[0] * 15.0, cur[1], now[0] * 15.0, now[1]) > ARRIVE_DEG:
                at = self.sky.radec_to_altaz(*now)
                turned = (
                    f" The tube was turned away from the Sun and stopped at ({at[0]:.0f},"
                    f"{at[1]:.0f}), {ang_sep(*at, *self.sky.sun()):.1f} deg from it."
                )
            raise SunGuard(
                f"no Sun-safe path to ({az:.0f},{alt:.0f}) "
                f"({why}). " + self._what_was_tried() + turned
            )
        rd = self.sc.equ_coord()
        return self.sky.radec_to_altaz(*rd) if rd else (az, alt)

    def _read_pointing(self):
        rd = self.sc.equ_coord()
        if rd is None:
            raise PointingUnreadable("lost the pointing; refusing to slew")
        return rd

    # Enough 5 deg steps to clear ESCAPE_MARGIN_DEG even from right above the Sun,
    # where a turn gains little at first.
    TURN_AWAY_STEPS = 12

    def _turn_away(self, az, alt):
        """Step away from the Sun when the way to (az, alt) is blocked because the
        tube is just outside the cone. True once it has ESCAPE_MARGIN_DEG more than
        the cone, or the landing error of the target if that is more (12 deg beside a
        pole, where parking at latitude 25 goes), so that a route can be planned again.

        Every landing of a step must end further from the Sun than the tube is now
        and keep outside the cone on the way; else it stops where it is.
        """
        room = self.landing_error([self.sky.altaz_to_radec(az, alt)])
        clear = self.cone + max(self.ESCAPE_MARGIN_DEG, room)
        if self._clearance(az, alt, *self.sky.sun()) < self.cone + room:
            return False  # the target itself is the trouble
        for taken in range(self.TURN_AWAY_STEPS + 1):
            cur = self._read_pointing()
            here = self.sky.radec_to_altaz(*cur)
            sep = self._clearance(*here, *self.sky.sun())
            if sep >= clear:
                return taken > 0  # never near the cone: turning away is not the answer
            if taken == self.TURN_AWAY_STEPS:
                break
            away = self._step_away(cur, sep)
            if away is None:
                break
            log.info("turning away from the Sun, %.1f deg off", sep)
            self._goto_wait(*away, 0.3)
        return False

    def _step_away(self, cur, sep, leaving=False):
        """Where to go one `slew_step` from `cur` along one axis or both to end furthest from
        the Sun, or None if no way there keeps outside the cone and surely ends further
        than `sep`.

        `leaving` the direct-sun ban, all of it is counted as true degrees gained on the Sun
        from `cur` (pass 0 for `sep`): a step must surely end further away, and on the way
        may lose no more than a landing error, or a quarter of what there is. Of the steps
        that do, the one that gets out soonest is taken."""
        sun = self.sky.sun()
        measure = self._gain_from(cur) if leaving else None
        least, samples = self.cone, 5
        step = max(1.0, float(self.slew_step))
        if leaving:
            off = ang_sep(*self.sky.radec_to_altaz(*cur), *sun)
            least = -min(ARRIVE_DEG, off / 4.0)
            samples = 5 if off > 15.0 else 30  # close by, the way past the Sun is short
            step = min(step, 5.0)  # a longer one can cut through the ban from just outside it
        # Landings are ARRIVE_DEG off; a tube already lower than that may stay as low.
        floor = min(self.MIN_ALT_DEG - ARRIVE_DEG, self.sky.radec_to_altaz(*cur)[1]) - 0.01
        found, tries = [], []
        for dra, ddec in itertools.product((0.0, step, -step), repeat=2):
            dec = cur[1] + ddec
            tries.append(((cur[0] + dra / math.cos(math.radians(dec)) / 15.0) % 24.0, dec))
        if leaving:  # level turns too: low in the sky often the only way that stays above the floor
            az, alt = self.sky.radec_to_altaz(*cur)
            tries += [self.sky.altaz_to_radec((az + d) % 360.0, alt) for d in (step, -step)]
        for rd in tries:
            if abs(rd[1]) > MAX_VIA_DEC:
                continue
            az, alt = self.sky.radec_to_altaz(*rd)
            way, end, low = self._worst_landing(cur, rd, measure, samples)
            if way >= least and end > sep and low >= floor:
                score = sun_clearance(az, alt, *sun, 0.0, True) if leaving else end
                # Below the escape floor the driver may refuse the goto: only if nothing else.
                found.append((alt >= (self.ESCAPE_TURN_FLOOR_DEG or self.MIN_ALT_DEG), score, rd))
        return max(found)[2] if found else None

    def _worst_landing(self, rd0, rd1, measure=None, samples=5):
        """For a short goto, over landings ARRIVE_DEG off all round rd1: the nearest it
        can pass the Sun on the way, the nearest it can end, and the lowest it can go.
        Or the least of another `measure` of az and alt, for the first two."""
        sun = self.sky.sun()
        measure = measure or (lambda az, alt, room=1.0: self._clearance(az, alt, *sun, room))
        off = np.radians(np.arange(0, 360, 30))
        ra = (rd1[0] + ARRIVE_DEG * np.sin(off) / math.cos(math.radians(rd1[1])) / 15.0) % 24.0
        dec = rd1[1] + ARRIVE_DEG * np.cos(off)
        # Out by one edge of the rectangle to each landing and back by the other: one path,
        # so one astropy call.
        edges = [
            p for r, d in zip(ra, dec, strict=True) for p in ((r, rd0[1]), (r, d), (rd0[0], d), rd0)
        ]
        path = list(self._route_altaz(rd0, edges, samples))
        t = np.arange(samples + 1) / samples
        gone = []  # how far from rd0 each point of `path` is, for _sun_room
        for r, d in zip(ra, dec, strict=True):
            a, b = abs(wrap_ra(r - rd0[0])) * 15.0, abs(d - rd0[1])
            gone += [a * t, a + b * t, b + a * (1.0 - t), b * (1.0 - t)]
        room = self._sun_room(np.concatenate(gone))
        way = min(measure(*p, k) for p, k in zip(path, room, strict=True))
        low = min(alt for _az, alt in path)
        sun_rd = self.sky.altaz_to_radec(*sun)
        if any(self._over_sun(rd0, end, sun_rd) for end in zip(ra, dec, strict=True)):
            way = -180.0  # the edges can look clear when the Sun is between them
        az, alt = self.sky.radec_to_altaz(ra, dec)
        return way, min(measure(*p) for p in zip(az, alt, strict=True)), low

    def _slew(self, cur, az, alt):
        """Drive to (az, alt) by the first Sun-safe way there is. False, with nothing
        commanded, if there is none."""
        target = self.sky.altaz_to_radec(az, alt)
        if self._one_goto_sep(cur, target) >= self.cone:
            # Every shape is clear, so it does not matter which one the mount
            # picks. One goto is the fastest thing available and it is safe
            # however the mount chooses to get there, on the short way round in RA.
            self._goto_wait(*target, SETTLE)
        elif (plan := self.plan_route(cur, target)) is not None:
            # Some shape is unsafe, which used to end the attempt. It no longer
            # has to: the reason the old code had to assume the worst shape is
            # that it handed the mount one goto and had no say in the route. Here
            # we DRIVE the route, and every leg changes one axis only.
            name, waypoints, _cost = plan
            log_name = name  # kept for the failure message below
            for i, wp in enumerate(waypoints):
                # Re-verify before every leg. A leg can run for minutes and the
                # Sun moves; more to the point, the mount may not have landed
                # where it was sent, so the remaining route is recomputed from
                # where it ACTUALLY is rather than from where it was asked to go.
                here = self.sc.equ_coord()
                if here is None:
                    raise PointingUnreadable("lost the pointing mid-route; refusing to continue")
                self._sun_check(*self.sky.radec_to_altaz(*here))
                # From where it landed the leg to `wp` moves BOTH axes, so the mount
                # may take them together or either one first. Near a pole that
                # matters: 0.55 deg off at Dec 87 is 11 deg of RA.
                corners = ([], [(wp[0], here[1])], [(here[0], wp[1])])
                if min(self.route_min_sep(here, c + waypoints[i:]) for c in corners) < self.cone:
                    raise SunGuard(
                        f"the {log_name} route stopped being safe partway "
                        f"(leg {i + 1} of {len(waypoints)}); the Sun has moved, the "
                        "mount landed off its waypoint, or direct sun was chosen. Nothing further was commanded."
                    )
                self._goto_wait(*wp, SETTLE if i == len(waypoints) - 1 else 0.3)
        else:
            # Route over the top: the Sun is never at high altitude from a
            # mid-latitude site, so a high waypoint clears it when a direct
            # slew would not.
            #
            # Candidates are tried in order and every one is rejected if it
            # lands near a celestial pole. RA is a singularity there, so the
            # mount cannot converge: a waypoint at Dec 89.9 stalled at Dec 80.6
            # and aborted a live sweep. Staying under MAX_VIA_DEC keeps the
            # waypoint somewhere the mount can actually reach.
            mid_az = (az + wrap180(self.current_azalt()[0] - az) / 2) % 360.0
            via = None
            for via_alt in (min(85.0, max(alt, 70.0)), 75.0, 65.0, 55.0):
                for via_az in (mid_az, (mid_az + 30.0) % 360.0, (mid_az - 30.0) % 360.0):
                    cand = self.sky.altaz_to_radec(via_az, via_alt)
                    if abs(cand[1]) > MAX_VIA_DEC:
                        continue
                    if self._one_goto_sep(cur, cand) >= self.cone and self._one_goto_sep(
                        cand, target
                    ) >= self.cone + self.landing_error([cand]):
                        via = cand
                        break
                if via:
                    break
            if via:
                self._goto_wait(*via, 0.3)
                # Re-verify before the second leg. The first one can now run for
                # minutes — GOTO_TIMEOUT is 90s and extends while the mount still
                # reports motion — so the clearance computed above is stale by the
                # time it is used, and the Sun has moved. Recompute against where
                # the mount ACTUALLY landed rather than where it was asked to go,
                # and re-derive the target: az/alt is fixed, but the RA/Dec that
                # holds it drifts about a degree every four minutes.
                landed = self.sc.equ_coord()
                if landed is None:
                    raise PointingUnreadable(
                        "cannot read pointing after the waypoint; refusing to slew"
                    )
                self._sun_check(*self.sky.radec_to_altaz(*landed))
                target = self.sky.altaz_to_radec(az, alt)
                if self.path_min_sep(landed, target) < self.cone:
                    sep = self.path_min_sep(landed, target, margin=0.0)
                    if self.in_sun:
                        raise SunGuard(
                            f"waypoint reached, but the second leg to ({az:.0f},{alt:.0f}) is no "
                            f"longer clear; {IN_SUN_RULE} may be crossed"
                        )
                    raise SunGuard(
                        f"waypoint reached but the Sun has moved: second leg to "
                        f"({az:.0f},{alt:.0f}) could now pass {sep:.1f} deg from it "
                        f"and needs {self.cone + self.landing_error([target]):.1f}"
                    )
                self._goto_wait(*target, SETTLE)
            else:
                return False
        return True

    def _what_was_tried(self):
        saz, salt = self.sky.sun()
        tried = f"The Sun is at ({saz:.0f},{salt:.0f}); going round and over it were tried, and "
        if self.corridor_alt() is not None:
            return tried + "so was going under it."
        return tried + (
            f"going under it needs altitude {-self.safe_depth():.1f}, below this mount's "
            f"floor of {self.MIN_ALT_DEG:.1f}."
        )

    PARK_VIA_ALT = 25.0
    PARK_TIMEOUT_S = 90

    def park(self):
        """Close the arm: Sun-guarded to the up pole's azimuth at PARK_VIA_ALT,
        then park, which stows to Dec -90 in about 25 s. Verified 2026-10-05
        (native) and 2026-10-06 (Alpaca), in the northern hemisphere.

        The stow is the firmware's own move, so its path is checked here as a
        Dec-only leg from the waypoint to the stow, the shape `path_min_sep`
        already models, and refused if it passes the Sun."""
        try:
            if not is_stowed(self.sc.equ_coord()):
                self._park()
        except (SunGuard, PointingError, SeestarError, OSError) as e:
            if self.sky.sun()[1] < SUN_SAFE_ALT:
                raise
            why = str(e).removesuffix("Cover the aperture and move it by hand.").rstrip(". ")
            if self.in_sun:
                why = why.removesuffix(self.BY_HAND.rstrip(".")).rstrip(". ")
                raise type(e)(f"{why}. {self.BY_HAND}") from e
            raise type(e)(f"{why}. {self.LEFT_OPEN}") from e

    LEFT_OPEN = (
        "The telescope may still be open. If so, cover it, or turn it away from the Sun by hand. Do not "
        "park it from another app while it is uncovered in daylight: that may swing it past "
        "the Sun. Once it is covered, or after sunset, park it."
    )

    NO_PARKING = "not parking: the telescope is in direct sun, and the stow crosses its side"

    def _park(self):
        if self.in_sun and self.sky.sun()[1] >= SUN_SAFE_ALT and not self.dry:
            # From the up pole's azimuth to the opposite one: the Sun is always within
            # 90 deg of one of them, so no stow keeps out of the ban.
            raise SunGuard(self.NO_PARKING)
        north = self.sky.loc.lat.deg >= 0
        self.point_to(0.0 if north else 180.0, self.PARK_VIA_ALT)
        if self.dry:
            return
        here = self.sc.equ_coord()
        if here is None:
            raise PointingUnreadable("cannot read the pointing before the stow; not parking")
        sep = self.path_min_sep(here, (here[0], -90.0), margin=0.0)  # not a goto
        if sep < self.cone:
            if self.in_sun:  # switched on the way to the waypoint
                raise SunGuard(self.NO_PARKING)
            raise SunGuard(f"the stow would pass {sep:.1f} deg from the Sun; not parking.")
        self.sc.park()
        deadline = time.time() + self.PARK_TIMEOUT_S
        while True:
            rd = self.sc.equ_coord()
            if is_stowed(rd):
                return
            if time.time() > deadline:
                raise PointingError(
                    f"park did not stow in {self.PARK_TIMEOUT_S} s; mount reads {rd}"
                )
            time.sleep(2)


# ---- horizon search -------------------------------------------------------
COLUMN_STEP_DEG = 1.0  # altitude spacing when testing a column against the Sun


def column_touches_sun(sky, az, alt_min, alt_max, cone, in_sun=False):
    """Does any part of this column come within `cone` of the Sun (`sun_clearance`)?

    THE WHOLE COLUMN, not its endpoints. Checking only alt_min and alt_max is
    the same mistake this module's docstring warns about for slew paths, and it
    fails in exactly the same way: the Sun spends most of the day at a middling
    altitude, which is the MIDDLE of a 0-60 column, so both ends can be clear
    while the scan passes straight through it.

    Measured 2026-08-05 17:46 with the Sun at az 271 alt 25.5: az 250 and az 290
    were both reported safe, and both come within 19 and 17 degrees of it at alt
    25. `Pointer.point_to` refused the individual slews, so nothing was ever in
    danger — but the planner proposed columns the mount would then abandon
    partway up, which wastes the observing time this planner exists to save.
    """
    saz, salt = sky.sun()
    if salt < SUN_SAFE_ALT:
        return False
    lo = max(alt_min, 0.0)
    hi = max(alt_max, lo)
    steps = max(1, int(math.ceil((hi - lo) / COLUMN_STEP_DEG)))
    return any(
        sun_clearance(az, lo + (hi - lo) * i / steps, saz, salt, cone, in_sun) < cone
        for i in range(steps + 1)
    )


def reachable_now(ptr, alt, cone=None):
    """A predicate for `plan.next_column`: can the mount be sent to this azimuth?

    Checks the whole SLEW PATH from where the mount currently is, not the
    endpoint. That distinction is the entire point. Measured here with the Sun
    at az 123.0 alt 55.8, planning a column at az 161.7: the endpoint sits 59.4
    degrees away, comfortably outside a 30 degree cone, while the path passes
    within 7.5. Ranking on endpoint separation would have chosen it.

    The planner cannot decide this for itself — it is geometry plus a clock —
    so it is injected. Note the answer expires: it is true of this moment and
    this mount position, so build the predicate fresh each time you plan.
    """
    cone = ptr.cone if cone is None else cone
    rd0 = ptr.sc.equ_coord()
    if rd0 is None:
        return lambda az: False  # cannot read pointing, so cannot promise a path

    def ok(az):
        try:
            target = ptr.sky.altaz_to_radec(*ptr.avoid_pole(az, alt))
        except Exception:
            return False
        return ptr.path_min_sep(rd0, target) >= cone

    return ok


def hours_until_endpoint_clear(sky, az, alt, cone, within=8.0, step_min=15.0):
    """When does this column's ENDPOINT come out from behind the Sun?

    Returns hours, or None if not within `within`. Named for what it measures
    rather than for what a caller wants, because the two differ: "reachable"
    would promise a slew will be allowed, and this cannot promise that.

    A refused column is not permanently lost — the Sun moves about 15 degrees an
    hour — and under an observing deadline the right move is sometimes to wait
    rather than substitute a worse column. The planner cannot weigh that without
    knowing the wait, so this reports it.

    Deliberately an ENDPOINT test, unlike `reachable_now`, and only ever used to
    report a wait: the path depends on where the mount will be at the time,
    which is unknowable now. Treat the answer as "not before this", never as a
    promise that the slew will be allowed.
    """
    t = 0.0
    while t <= within * 60.0:
        when = _now() + datetime.timedelta(minutes=t)
        s = get_sun(when).transform_to(AltAz(obstime=when, location=sky.loc))
        saz, salt = float(s.az.deg), float(s.alt.deg)
        if salt < SUN_SAFE_ALT or ang_sep(az, alt, saz, salt) >= cone:
            return t / 60.0
        t += step_min
    return None


EDGE_MIN_STEP_FRAC = 0.25  # a step must also be this fraction of the sky reference
EDGE_TOP_FRACTION = 0.9  # a higher split wins if within this fraction of the best
MAX_POINTING_MISSES = 3  # consecutive non-arrivals before a sweep is abandoned
EDGE_SNR = 2.5  # a step must exceed the column's own sample-to-sample noise by
#                 this factor; below it, the "step" is indistinguishable from
#                 measurement scatter and the column is reported as unmeasured


# ---- night ----------------------------------------------------------------
# Below this Sun altitude the scenery stream is blind: measured 2026-08-06, the
# ISP pins exposure at ~30 ms and gain at 112.5 whatever is requested, and
# 16-frame stacks of sky and terrain differ by 0.02 counts in 255. Night columns
# are read from the star-mode imaging channel instead (client.capture_raw16),
# where 2 s exposures separate Bortle-8 skyglow from terrain at >100:1.
NIGHT_SUN_ALT = -12.0
NIGHT_DROP_FRAC = 0.20  # a real edge falls at least this fraction of the running max
NIGHT_NEG_FRAC = 0.08  # sky never darkens by more than this in one step
# Below this open-sky reference the day judge manufactures edges rather than
# refusing: measured 2026-08-07, three columns in a treeline the sweeps put
# above 60 deg came back as confident 13.8-15.0 deg edges at ref 21.3, exactly
# the after-midnight failure M-08 describes (~20 counts, scatter swamps the
# step). A day column measured below this floor is unmeasurable, not an edge.
DAY_REF_FLOOR = 30.0


def below_day_floor(sky_ref):
    # One spelling of the floor test, shared by the live gate and the resume
    # purge so the comparison cannot drift between them.
    return sky_ref is not None and float(sky_ref) < DAY_REF_FLOOR


def set_channel(sc, night, sw=None, log=print):
    """Switch the camera to the channel that can see the current sky.

    Night: the star-mode imaging channel — the scenery stream is blind after
    dark (see NIGHT_SUN_ALT above), and star mode's own pipeline manages
    exposure, so no lock is set. Day: the scenery stream with the exposure
    LOCKED, because auto-exposure renormalises every frame toward mid-grey and
    cancels the sky-versus-terrain difference the measurement depends on.

    THE ORDER IS NOT THE OBVIOUS ONE and cost a run to find. The lock must be
    set while the view is RUNNING: with the view stopped the scope accepts the
    call and silently keeps auto-exposure, reporting the -999000 sentinel. And
    the stop before the start is needed for a different reason — an existing
    lock cannot be CHANGED in place; a second lock_exposure in the same session
    keeps the first value, so the view has to be cycled to clear it.
    """
    sc.stop_view()
    time.sleep(1)
    if night:
        sc.start_view("star")
        time.sleep(6)
        log("channel: star-mode imaging (night), 2 s frames", flush=True)
    else:
        sw = sw or {}
        sc.start_view("scenery")
        time.sleep(3)
        locked = sc.lock_exposure(exp_ms=sw.get("exp_ms"), gain=sw.get("gain"))
        log(f"channel: scenery (day), exposure locked: {locked}", flush=True)


def night_find_edge(profile):
    """Locate the sky->terrain boundary in a NIGHT column profile.

    The day model — two brightness levels — fails at night twice over (M-12):
    lit terrain patches overlap sky levels across altitudes, and under light
    pollution the sky is not a level at all but a smooth gradient brightening
    toward the horizon. What separates them is SHAPE. Skyglow only ever
    brightens downward, and it accelerates doing so; there is no mechanism for
    open sky to darken 20% in one coarse step. Terrain is rough and
    sign-flipping. So the edge is the first PERSISTENT drop against the running
    maximum, and roughness above it is counted only from negative steps —
    bounding step magnitude called two textbook edges "blocked" because the
    real skyglow gradient (+160, +192 counts near the horizon) exceeded it.

    Persistence is not optional. A single dark sample recovered 52.5 degrees up
    an open column on 2026-08-06 — a transient, with the true cliff 40 degrees
    below it — so one sample is never an edge (M-02): the sample after the drop
    must stay down too, or the dip is skipped and the walk continues.

    Returns (index_above_edge, verdict): verdict is "edge" with a valid index,
    or "blocked" / "open" / "short" with index None. A column that brightens
    smoothly to the floor reads "open" even when glare is the real cause
    (az 175 that same night); open columns carry no constraint the fit can
    use, so the honest ambiguity costs nothing.
    """
    lums = [lum for _, lum in profile]
    if len(lums) < 3:
        return None, "short"

    def rough_above(upto):
        neg = [
            j for j in range(upto) if lums[j] - lums[j + 1] > NIGHT_NEG_FRAC * max(lums[: j + 2])
        ]
        return len(neg) > max(1, upto // 4)

    run_max = lums[0]
    for i in range(len(lums) - 1):
        drop = run_max - lums[i + 1]
        if drop > NIGHT_DROP_FRAC * run_max:
            # AN EDGE'S DROP IS NEVER RECOVERED. Below a real horizon everything
            # is terrain, so no later sample may climb back over the sky's old
            # level; a dip that recovers was a transient — a bird, a wisp of
            # cloud, one dark frame — however many samples it lasted. And a drop
            # on the FINAL sample has nothing after it to confirm, so it can
            # never fire: a boundary of the data is not a boundary of the sky.
            recovered = any(v >= run_max - 0.5 * drop for v in lums[i + 2 :])
            unconfirmed = i + 2 >= len(lums)
            if recovered or unconfirmed:
                run_max = max(run_max, lums[i + 1])
                continue
            if rough_above(i):
                return None, "blocked"  # terrain-rough before any edge: blocked all the way up
            return i, "edge"
        run_max = max(run_max, lums[i + 1])
    return (None, "blocked") if rough_above(len(lums) - 1) else (None, "open")


def scan_horizon_night(ptr, sc, az, alt_min, alt_max, coarse_step, tol, frames_dir=None):
    """Night twin of `scan_horizon`: same walk, same return contract, night eye.

    Differences, each measured on 2026-08-06 rather than assumed:
      * frames come from the star-mode imaging channel, not the scenery stream
      * the per-frame statistic is the MEDIAN — hot pixels and streetlights are
        bright outliers inside terrain, and the mean follows them (M-12)
      * the judge is `night_find_edge`
      * a pole-band goto failure skips the SAMPLE, not the column: near due
        north the column crosses declinations where RA will not converge, and
        one lost altitude is recoverable where a lost column is not
      * obstruction type is "" — every silhouette is neutral at night
    """
    if ptr.dry:
        return alt_min, "open_to_min", "open", []

    # The column's own open-sky reference: the ladder starts at alt_max, the
    # most sky it will ever see, and every later frame is scaled against it —
    # the same common-scale rule `save_scan_frame` uses by day, and for the same
    # reason. A per-frame stretch would renormalise dark terrain into amplified
    # noise that looks like sky, destroying the one comparison the pictures
    # exist to support.
    ref = {"lum": None}

    def sample(alt):
        ptr.point_to(az, alt)
        frame = sc.capture_raw16()
        lum = float(np.median(frame))
        if ref["lum"] is None:
            ref["lum"] = lum
        if frames_dir:
            # THE RECORD MUST NEVER COST THE MEASUREMENT. A full disk, a
            # read-only directory or an odd frame shape here would otherwise
            # propagate out of `sample`: in `orient` it is caught far away and
            # misdiagnosed as a dead imaging channel, which cycles the view and
            # re-scans every remaining column; in `run_sweep` nothing catches it
            # at all and the whole in-memory mask goes with it. The luminance is
            # already in hand, so a failure here costs a picture and nothing
            # else.
            try:
                os.makedirs(frames_dir, exist_ok=True)
                with open(f"{frames_dir}/az{int(az):03d}_night.jsonl", "a") as fh:
                    fh.write(json.dumps({"alt": round(alt, 2), "median": round(lum, 1)}) + "\n")
                _save_night_frame(frames_dir, az, alt, lum, frame, ref["lum"])
            except (OSError, ValueError, TypeError) as e:
                print(f"az {int(az):3d} alt {alt:5.1f}: could not save the frame ({e}); "
                      "the measurement stands", file=sys.stderr)  # fmt: skip
        return lum

    profile = []
    alt = alt_max
    while alt >= alt_min - 1e-6:
        try:
            lum = sample(alt)
        except (SunGuard, PointingError):
            # SunGuard is defensively included: today it cannot fire here (the
            # night channel needs sun < NIGHT_SUN_ALT, the goto reclass needs
            # sun >= SUN_SAFE_ALT, 9 degrees apart) — but that gap is held by
            # two constants in two files with nothing coupling them, and a
            # SunGuard escaping this loop would abort the COLUMN where a
            # skipped sample is recoverable.
            alt -= coarse_step
            continue
        profile.append((round(alt, 1), round(lum, 1)))
        alt -= coarse_step

    if len(profile) < 3:
        return alt_max, "inconclusive", "unknown", profile
    idx, verdict = night_find_edge(profile)
    if idx is None:
        if verdict == "blocked":
            return alt_max, "blocked_above", "", profile
        if verdict == "open":
            return alt_min, "open_to_min", "open", profile
        return alt_max, "inconclusive", "unknown", profile

    hi_alt, hi_lum = profile[idx]
    lo_alt, lo_lum = profile[idx + 1]
    mid_lum = (hi_lum + lo_lum) / 2.0
    lo, hi = lo_alt, hi_alt
    while hi - lo > tol:
        mid = (lo + hi) / 2.0
        try:
            lum = sample(mid)
        except (SunGuard, PointingError):
            break  # keep the bracket rather than lose the column
        if lum >= mid_lum:
            hi = mid
        else:
            lo = mid
    return round(hi, 1), "edge(night)", "", profile


def find_edge(profile, sky_ref=None):
    """Locate the sky->terrain step in a column brightness profile.

    `profile` is [(alt, mean_lum), ...] ordered from high altitude down. The fit
    is a change point: for each split, compare the mean brightness above it with
    the mean below, and take the split that maximises the difference. Terrain
    darkens *everything* below the horizon, so a real edge separates two levels;
    a single large drop between neighbouring samples does not qualify, since one
    noisy frame produces exactly that.

    The step is accepted only when it exceeds the column's own sample-to-sample
    noise by EDGE_SNR. That guard matters: with auto-exposure enabled the camera
    normalises each frame toward mid-grey, which flattens real contrast and
    leaves scatter that a naive detector happily reports as a horizon.

    Returns (index_above_edge, step_size, snr); index is None when nothing in the
    column stands clear of its noise.
    """
    if len(profile) < 3:
        return None, 0.0, 0.0
    lums = [lum for _, lum in profile]
    # Scatter from SECOND differences, which cancel any linear trend. Under light
    # pollution the open sky is not flat with altitude — skyglow brightens toward
    # the horizon, measured here as 36.9 at alt 60 rising to 73.7 at alt 11. A
    # first-difference estimate counts that gradient as noise and divides a real
    # step by the trend it sits on: four of five bright columns were rejected
    # that way, with true scatter under 1 count reported as 6-11.
    if len(lums) >= 3:
        sec = [lums[i + 2] - 2 * lums[i + 1] + lums[i] for i in range(len(lums) - 2)]
        # RMS, not median: the median is robust to large excursions, but in a
        # scatter-only profile those excursions ARE the noise, and discounting
        # them lets pure scatter pass as an edge.
        noise = math.sqrt(sum(v * v for v in sec) / len(sec)) / math.sqrt(6.0)
    else:
        noise = sum(abs(lums[i + 1] - lums[i]) for i in range(len(lums) - 1)) / (len(lums) - 1)
    noise = max(noise, 1e-6)
    steps = []
    for k in range(1, len(lums)):
        above = sum(lums[:k]) / k
        below = sum(lums[k:]) / (len(lums) - k)
        steps.append((above - below, k))
    best_step = max(s for s, _ in steps)
    # Take the HIGHEST competitive split, not the largest one. A pale structure
    # in twilight is not a silhouette: a lit roof sits partway between sky and
    # ground, so the column has three levels and two plausible change points —
    # sky/roof and roof/ground. Maximising the step picks between them almost at
    # random (measured on a real column: 98.2 against 99.4, a 1% margin) and the
    # lower one is the roof meeting the ground, not the sky meeting the horizon.
    # Everything below the true horizon is already terrain, so the topmost
    # significant transition is the one being looked for.
    candidates = [(s, k) for s, k in steps if s >= EDGE_TOP_FRACTION * best_step]
    step, k = min(candidates, key=lambda sk: sk[1]) if candidates else (best_step, None)
    snr = step / noise if noise > 0 else 0.0
    # Two gates, because each is blind to what the other catches. SNR is
    # scale-free and cannot tell whether there were enough photons at all; an
    # absolute floor cannot tell a clean step from a noisy one. Without the
    # floor, a trend-insensitive noise estimate makes a 19 percent wobble in the
    # skyglow gradient pass as a horizon.
    big_enough = sky_ref is None or step >= EDGE_MIN_STEP_FRAC * sky_ref
    ok = k is not None and snr >= EDGE_SNR and big_enough
    return (k - 1, step, snr) if ok else (None, step, snr)


def edge_candidates(profile):
    """All change points, best first, as (step, index_above_edge, altitude).

    Exposed so a caller can see whether a column had a genuine choice to make.
    """
    lums = [lum for _, lum in profile]
    out = []
    for k in range(1, len(lums)):
        above = sum(lums[:k]) / k
        below = sum(lums[k:]) / (len(lums) - k)
        out.append((above - below, k - 1, profile[k - 1][0]))
    return sorted(out, reverse=True)


def edge_is_ambiguous(profile, score_tol=0.05, alt_gap=5.0):
    """True when a column has two comparable change points far apart.

    A pale structure in twilight puts the column at three levels — sky, lit
    roof, dark ground — giving two plausible boundaries whose scores can sit
    within a percent of each other while their altitudes differ by tens of
    degrees. Whichever the detector picks is then close to a coin toss.

    The column says this about itself, with no external reference: two strong
    candidates separated in altitude means the answer is not determined by the
    data at hand. Such a column should be re-measured at finer altitude spacing
    rather than trusted, and its verdict flagged until it is.
    """
    cands = edge_candidates(profile)
    if len(cands) < 2:
        return False, None
    best_s, _, best_alt = cands[0]
    for s, _, alt in cands[1:]:
        if s >= (1.0 - score_tol) * best_s and abs(alt - best_alt) >= alt_gap:
            return True, (best_alt, alt, s / best_s if best_s else 0.0)
    return False, None


def _save_night_frame(save_dir, az, alt, lum, frame, ref_lum):
    """One night sample as a viewable 8-bit PNG, on the column's own scale.

    Raw16 night counts run in the low thousands out of 65535, so a straight
    downshift renders every frame black and a per-frame stretch renders every
    frame identical — the first hides the terrain, the second manufactures it.
    Scaling against the column's open-sky sample keeps the ladder comparable
    frame to frame, which is the property that lets a person see whether the
    step the detector found is a roofline or a cloud.

    The filename carries the same fields the day path writes, so one reader
    serves both. The MEDIAN in the name is the exact measured count; the
    picture is the texture behind it, and where the two disagree the number is
    the one that was measured.

    HALF SIZE, AND JPEG, where the day path keeps full-resolution PNG. Not a
    style choice: scaling read noise up onto several 8-bit levels produces an
    image PNG cannot compress, measured at 0.76-1.80 MB per frame against the
    day path's 141 KB, which is ~1.1 GB for a 72-column night sweep on a host
    that may be a Raspberry Pi. The exact measurement is the median, recorded
    losslessly in the filename and the jsonl beside it; this file only has to
    show cloud from canopy from a lit wall, and it still does at half scale.
    """
    import os

    from PIL import Image

    os.makedirs(save_dir, exist_ok=True)
    scale = max(1.3 * (ref_lum or lum or 1.0), 1e-6)
    arr = np.clip(np.asarray(frame, dtype=float) / scale * 255.0, 0, 255).astype(np.uint8)
    if arr.ndim == 3 and arr.shape[-1] == 1:
        arr = arr[..., 0]
    im = Image.fromarray(arr)
    if min(im.size) > 1:
        im = im.resize((max(1, im.width // 2), max(1, im.height // 2)), Image.BILINEAR)
    im.save(f"{save_dir}/az{int(az):03d}_alt{alt:05.1f}_lum{lum:07.1f}.jpg", quality=85)


def save_scan_frame(rgb, az, alt, lum, save_dir, sky_ref=None):
    """Persist one scan sample. Keeping the whole scan, not just the chosen
    boundary, is what makes a run re-analysable: the classifier can be re-tuned
    against real frames instead of guessed thresholds.

    Scaling is FIXED against the run's open-sky reference, never a per-frame
    percentile stretch. A stretch normalises every frame to full range, so a
    uniformly dark terrain frame comes back as amplified noise and looks much
    like open sky — which destroys both visual review and any attempt to recover
    brightness from disk. With a common scale, dark frames stay dark and frames
    are comparable to each other.
    """
    import os

    from PIL import Image

    os.makedirs(save_dir, exist_ok=True)
    scale = (1.3 * sky_ref) if sky_ref else 255.0
    im = Image.fromarray(np.clip(rgb / max(scale, 1e-6) * 255, 0, 255).astype(np.uint8))
    im.save(f"{save_dir}/az{int(az):03d}_alt{alt:05.1f}_lum{lum:05.1f}.png")


def classify_no_edge(profile, sky_ref):
    """A column with no step in it: is it blocked, open, or unreadable?

    Extracted so the LIVE path and the REPLAY path answer it the same way. They
    did not: `scan_horizon` learned to demand contrast before asserting a bound
    (terminus-58) and `guide.replay` kept calling every non-detection a bound, so
    replaying a night manufactured exactly the false bounds the live path had
    stopped producing. A rule that only half the callers obey is not a rule.

    Returns "blocked", "open" or "inconclusive".
    """
    lums = sorted(lum for _, lum in profile)
    if not lums or not sky_ref:
        return "inconclusive"
    median = lums[len(lums) // 2]
    # Median, not peak: a blocked column can still contain one bright sample (a
    # gap in foliage, a streetlight, a passing reflection), and judging by the
    # maximum lets that single outlier declare the whole column open.
    if median < 0.5 * sky_ref:
        # A BOUND IS A STRONG CLAIM AND NEEDS THE CONTRAST TO SUPPORT IT.
        # `orient.fit` scores it one-sided, so a false one is not a symmetric
        # error the robust loss can absorb — it is a lever, and the fit can only
        # reduce that residual by rotating the whole sphere. The separation must
        # therefore stand clear of the column's own scatter, which is
        # self-calibrating: trivial under a bright sky, impossible once the sky
        # falls toward the terrain's own brightness. Which is when it stopped
        # being true.
        spread = (lums[-1] - lums[0]) or 1e-9
        if (0.5 * sky_ref - median) < spread:
            return "inconclusive"
        return "blocked"
    if lums[0] >= 0.5 * sky_ref:
        return "open"
    return "inconclusive"


def scan_horizon(
    ptr,
    sc,
    az,
    alt_min,
    alt_max,
    coarse_step,
    tol,
    sky_ref=None,
    frames_dir=None,
    repeats=1,
    sun_alt=None,
):
    """Walk a column from `alt_max` down, then refine the brightness step.

    Returns (horizon_alt, status, obstruction_type, profile). `profile` is the
    raw [(alt, mean_lum)] samples — recorded so a column can be re-judged later
    without re-observing it.
    """
    if ptr.dry:
        return alt_min, "open_to_min", "open", []

    def sample(alt):
        """Brightest of `repeats` captures at this pointing.

        Under drifting cloud the sky's brightness varies while terrain stays
        black, so the maximum is what separates them: repeated looks can only
        find sky, never invent it. Averaging would let a momentarily dark sky
        drift toward the terrain level and blur the very step being measured.
        """
        ptr.point_to(az, alt)
        best_rgb, best_lum = None, -1.0
        for _ in range(max(1, repeats)):
            rgb = sc.capture_rgb(warmup=0.3)
            lum = float((rgb.sum(2) / 3.0).mean())
            if lum > best_lum:
                best_rgb, best_lum = rgb, lum
        if frames_dir:
            save_scan_frame(best_rgb, az, alt, best_lum, frames_dir, sky_ref)
        return best_rgb, best_lum

    profile, frames = [], {}
    alt = alt_max
    while alt >= alt_min - 1e-6:
        rgb, lum = sample(alt)
        profile.append((round(alt, 1), round(lum, 1)))
        frames[round(alt, 1)] = rgb
        alt -= coarse_step

    idx, drop, rel = find_edge(profile)
    if idx is None:
        # No step: either the whole column is open, or it is blocked all the way
        # up. Only brightness relative to known open sky can tell those apart, so
        # without a reference the column is reported as unknown rather than
        # guessed at — an unmeasured azimuth is safer than a wrong one.
        if sky_ref is None:
            return alt_max, "no_reference", "unknown", profile
        verdict = classify_no_edge(profile, sky_ref)
        if verdict == "blocked":
            dark = frames[profile[0][0]]
            _, v, st, _ = classify(dark, sky_ref)
            return alt_max, "blocked_above", obstruction_type(v, st, sun_alt), profile
        if verdict == "open":
            return alt_min, "open_to_min", "open", profile
        return alt_max, "inconclusive", "unknown", profile

    hi_alt, hi_lum = profile[idx]
    lo_alt, lo_lum = profile[idx + 1]
    mid_lum = (hi_lum + lo_lum) / 2.0  # halfway across this column's own step
    lo, hi = lo_alt, hi_alt
    while hi - lo > tol:
        mid = (lo + hi) / 2.0
        _, lum = sample(mid)
        if lum >= mid_lum:
            hi = mid
        else:
            lo = mid
    _, v, st, _ = classify(frames[lo_alt], hi_lum)
    return round(hi, 1), f"edge(rel {rel:.2f})", obstruction_type(v, st, sun_alt), profile


def save_boundary_frame(sc, ptr, az, alt, typ, save_dir, sky_ref=None):
    from PIL import Image, ImageDraw

    os.makedirs(save_dir, exist_ok=True)
    ptr.point_to(az, alt)
    rgb = sc.capture_rgb()
    scale = (1.3 * sky_ref) if sky_ref else 255.0
    im = Image.fromarray(np.clip(rgb / max(scale, 1e-6) * 255, 0, 255).astype(np.uint8))
    ImageDraw.Draw(im).text((12, 12), f"az {az}  alt {alt}  {typ}", fill=(255, 0, 0))
    path = f"{save_dir}/az{int(az):03d}.png"
    im.save(path)
    return path


def run_sweep(
    sc,
    sky,
    cfg,
    az_start=0,
    az_end=350,
    save_dir=None,
    dry=False,
    log=print,
    azimuths=None,
    should_stop=None,
):
    """Sweep azimuths, returning ({az: {...}}, [skipped_az], {az: profile}).

    Each column is a record, not a pair. It was `(alt, type)`, and the shape was
    losing the one thing the fit most needs to know: whether the column is a
    BOUND. `scan_horizon` returns status 'blocked_above' when it searched from
    the ceiling down and never found an edge — the horizon is AT LEAST alt_max —
    and `orient.fit` scores that one-sidedly. That status was logged and thrown
    away, so the mask could not distinguish it from an exact measurement at the
    ceiling, and `orient.from_mask` could not reconstruct it. See terminus-51.

    `export._column` still accepts the old pair, so a caller or a test that hands
    one over keeps working.

    `azimuths` scans an explicit list instead of the uniform az_start/az_end
    grid. The planner produces a list of interesting columns rather than a
    range, and re-measuring the handful that came back unresolved should not
    cost a whole circle.

    Each column's raw brightness profile is returned alongside the verdict, so a
    run can be re-judged later without re-observing the sky.

    `should_stop()` is checked BEFORE each column and ends the sweep cleanly. It
    exists because terminus-17 happened: the observing deadline was enforced by
    the caller before launch, a run overran it by fourteen minutes, and the
    reason it overran is that the sky brightened toward dawn, more columns
    resolved, and the run slowed down exactly as the deadline approached. A
    caller that starts an N-column run cannot know how long N columns will take,
    and the estimate degrades in the direction that matters.
    """
    in_sun = cfg.get("in_sun", True)  # unless the human said shade
    ptr = Pointer(sc, sky, cfg["sun_cone_deg"], cfg["slew_step_deg"], dry, in_sun)
    # HOW FAR BELOW THE HORIZON THIS MOUNT CAN POINT IS AN OPERATOR MEASUREMENT,
    # and it has to reach the Pointer that actually runs the sweep. `cli._pointer`
    # applied it and this constructor did not, so `min_alt_deg` was live for
    # `point` and `orient` and silently dead for `sweep` — the one command that
    # runs unattended for hours, and the one where the corridor and escape
    # machinery is most likely to fire. The default is a guess (terminus-64);
    # the config exists precisely to replace it with a measurement.
    if cfg.get("min_alt_deg") is not None:
        ptr.MIN_ALT_DEG = float(cfg["min_alt_deg"])
    saz, salt = sky.sun()
    log(f"Sun az {saz:.0f} alt {salt:.0f}", flush=True)
    mask, skipped, profiles = {}, [], {}
    # THE CHANNEL FOLLOWS THE SUN, per column rather than per run: a sweep spans
    # hours and legitimately crosses twilight, which is exactly when the scenery
    # stream goes blind (NIGHT_SUN_ALT above). The day detector on the night sky
    # returns confident darkness, not measurements — a whole hemisphere was once
    # recorded as blocked that way (S-04).
    night = bool(salt < NIGHT_SUN_ALT)
    if not dry:
        set_channel(sc, night, cfg, log)
    # Seed the open-sky brightness from a near-zenith frame, opposite the Sun.
    # Without it the first column has nothing to compare against, and a fully
    # blocked column is indistinguishable from a clear one. Day only: the night
    # judge works from each column's own gradient and needs no reference.
    sky_ref = None
    misses = 0  # consecutive pointing failures; see MAX_POINTING_MISSES
    if not dry and not night:
        try:
            zen_az = (saz + 180.0) % 360.0
            ptr.point_to(zen_az, 75.0)
            sky_ref = sky_reference(sc.capture_rgb(warmup=0.3))
            log(f"sky reference (az {zen_az:.0f} alt 75): {sky_ref:.1f}", flush=True)
        except (SunGuard, PointingError, OSError) as e:
            # PointingError belongs here for the same reason it does on the
            # mid-sweep refresh: seeding is a convenience, not a measurement, and
            # a mount that cannot reach the zenith will fail the columns too,
            # where the miss counter judges it properly. Letting it escape from
            # HERE is the worst case — it is the earliest goto in the sweep, so a
            # dead mount raises before a single column exists, and that exception
            # carries no partial result for the caller to save.
            log(f"could not seed sky reference: {e}", flush=True)
    ref_taken = time.time()
    if azimuths is None:
        # Once round at most, and past north it goes on from 0.
        columns = list(
            dict.fromkeys(a % 360 for a in range(int(az_start), int(az_end) + 1, cfg["az_step"]))
        )
    else:
        columns = sorted({int(round(a)) % 360 for a in azimuths})
    for az in columns:
        if column_touches_sun(sky, az, cfg["alt_min"], cfg["alt_max"], cfg["sun_cone_deg"], in_sun):
            skipped.append(az)
            log(f"az {az:3d}: skipped ({'direct sun' if in_sun else 'Sun cone'})", flush=True)
            continue
        if should_stop is not None and should_stop():
            log("stopping: the observing window has closed", flush=True)
            break
        # Re-seed the reference as the sky changes. A full sweep spans hours, and
        # across twilight the sky itself changes by orders of magnitude while a
        # once-measured reference stays pinned at its daylight value. Everything
        # is then judged against a sky that no longer exists, and every remaining
        # column reports "blocked" — a whole hemisphere lost to a stale number.
        # (Day only: the night channel carries no sky reference at all.)
        if not night and sky_ref is not None and time.time() - ref_taken > SKY_REF_MAX_AGE:
            try:
                saz_now, _ = sky.sun()
                ptr.point_to((saz_now + 180.0) % 360.0, 75.0)
                new_ref = sky_reference(sc.capture_rgb(warmup=0.3))
                log(f"sky reference refreshed: {sky_ref:.1f} -> {new_ref:.1f}", flush=True)
                sky_ref, ref_taken = new_ref, time.time()
            except (SunGuard, PointingError, OSError, SeestarError) as e:
                log(f"sky reference refresh failed ({e}); keeping {sky_ref:.1f}", flush=True)
                ref_taken = time.time()
        # The Sun is re-read per column rather than reused from the seed: a full
        # sweep spans hours and can start in daylight and end after sunset, so
        # one altitude taken at the top would let the late columns inherit a
        # daylight claim they never earned.
        #
        # Guarded, and OUTSIDE the try below, for two reasons. That try catches
        # only SunGuard and PointingError, so an OSError from here would escape
        # cmd_sweep's abort handler and take the whole in-memory mask with it —
        # a column that had already cleared the Sun-cone gate killing a sweep
        # that was otherwise fine. And the fallback is the LAST KNOWN altitude,
        # not None: None means "the caller did not say" and would restore the
        # daylight assumption, which is the wrong way to fail at night. The Sun
        # moves about 15 deg an hour, so yesterday's value is stale, but the
        # value from the previous column is not.
        try:
            salt = sky.sun()[1]
        except (OSError, ValueError) as e:
            log(f"az {az:3d}: could not re-read the Sun ({e}); keeping alt {salt:.1f}", flush=True)
        # The regime is re-decided per column from the Sun just read, so a sweep
        # that starts in daylight and runs into the dark switches channels at
        # the boundary instead of measuring darkness with the day eye.
        want_night = bool(salt < NIGHT_SUN_ALT)
        if want_night != night:
            log(f"az {az:3d}: sun alt {salt:.1f} — switching channel", flush=True)
            if not dry:
                set_channel(sc, want_night, cfg, log)
            night = want_night
        try:
            if night:
                alt, status, typ, profile = scan_horizon_night(
                    ptr,
                    sc,
                    az,
                    cfg["alt_min"],
                    cfg["alt_max"],
                    cfg.get("coarse_step", 5.0),
                    cfg["alt_tol"],
                    frames_dir=(f"{save_dir}/scan" if (save_dir and not dry) else None),
                )
                if profile:
                    # The channel travels WITH the profile. Night medians are
                    # raw16 counts, day means are RGB — the same numbers under
                    # a different unit — and a replay that judged one with the
                    # other's judge would be confidently wrong (F-13). Plain
                    # lists stay the day shape, so old profiles files replay
                    # unchanged.
                    profiles[az] = {"channel": "star4800", "profile": profile}
            else:
                alt, status, typ, profile = scan_horizon(
                    ptr,
                    sc,
                    az,
                    cfg["alt_min"],
                    cfg["alt_max"],
                    cfg.get("coarse_step", 5.0),
                    cfg["alt_tol"],
                    sky_ref,
                    frames_dir=(f"{save_dir}/scan" if (save_dir and not dry) else None),
                    repeats=cfg.get("samples_per_point", 1),
                    sun_alt=salt,
                )
                if profile:
                    profiles[az] = profile
                    peak = max(lum for _, lum in profile)
                    sky_ref = peak if sky_ref is None else max(sky_ref, peak)
            frame = (
                save_boundary_frame(sc, ptr, az, alt, typ, save_dir, sky_ref)
                if (save_dir and not dry and not night)
                else "-"
            )
            mask[az] = {"alt": alt, "type": typ, "bound": status == "blocked_above"}
            log(f"az {az:3d}: alt {alt:5.1f}  {typ:9s} [{status}]  {frame}", flush=True)
        except SunGuard as e:
            skipped.append(az)
            log(f"az {az:3d}: skipped ({e})", flush=True)
        except PointingError as e:
            # One column that would not arrive is not worth losing a night over,
            # but a mount that cannot point is: skipping every column silently
            # would produce an empty mask and hide exactly the failure this
            # exception was added to surface (a goto once reported success while
            # the arm was closed and nothing moved). So skip, and give up if they
            # keep coming.
            skipped.append(az)
            misses += 1
            log(f"az {az:3d}: skipped ({e}) [{misses}/{MAX_POINTING_MISSES}]", flush=True)
            if misses >= MAX_POINTING_MISSES:
                # Abandon the sweep, but do NOT discard what it measured. The
                # default az_step is 5 degrees, so three consecutive misses span
                # only a 15 degree arc — narrow enough to be a local stall near
                # the pole rather than a dead mount. Losing thirty good columns
                # to that would be a worse bug than the one being guarded
                # against. The partial result rides on the exception so the
                # caller can save it and still fail loudly.
                err = PointingError(
                    f"{misses} consecutive pointing failures ending at az {az}; "
                    f"the mount is not tracking commands"
                )
                err.partial = (mask, skipped, profiles)
                raise err from e
        else:
            misses = 0

    # ---- adaptive refinement ------------------------------------------------
    # A uniform step wastes time on flat stretches (a long roofline) and still
    # misses narrow features (a gap between houses, one tree) wherever the
    # horizon moves faster than the step. Subdivide only between neighbours that
    # disagree, which is where the detail actually is.
    refine_to = cfg.get("az_refine_deg", 0)
    trigger = cfg.get("refine_threshold_deg", 10.0)
    budget = cfg.get("refine_max_columns", 24)
    if refine_to and not dry:
        work = True
        # THE DEADLINE IS CHECKED PER COLUMN, NOT PER ROUND. Checking only at the
        # top of the `while` let a single round insert up to `refine_max_columns`
        # (24 by default) further columns after the window had already closed —
        # each one a slew plus a coarse walk plus a bisection. That is
        # terminus-17 reopened inside the one phase where a dawn deadline is
        # most likely to be near: refinement runs last, and it speeds up as the
        # sky brightens and more columns resolve, so the estimate degrades in
        # the direction that matters. SAFE-02.
        stopped = False
        while work and budget > 0 and not stopped:
            work = False
            known = sorted(mask, key=lambda az: (az - columns[0]) % 360)  # across north too
            for a0, a1 in zip(known, known[1:], strict=False):
                if should_stop is not None and should_stop():
                    log("stopping refinement: the observing window has closed", flush=True)
                    stopped = True
                    break
                gap = (a1 - a0) % 360
                if gap > 2 * cfg["az_step"]:
                    continue  # a Sun-skipped hole, not a measured neighbour
                if gap / 2 < refine_to or abs(mask[a1]["alt"] - mask[a0]["alt"]) < trigger:
                    continue
                mid = int(round(a0 + gap / 2)) % 360
                if mid in mask or budget <= 0:
                    continue
                try:
                    alt, status, typ, profile = scan_horizon(
                        ptr,
                        sc,
                        mid,
                        cfg["alt_min"],
                        cfg["alt_max"],
                        cfg.get("coarse_step", 5.0),
                        cfg["alt_tol"],
                        sky_ref,
                        frames_dir=(f"{save_dir}/scan" if save_dir else None),
                    )
                    mask[mid] = {"alt": alt, "type": typ, "bound": status == "blocked_above"}
                    if profile:
                        profiles[mid] = profile
                    if save_dir:
                        save_boundary_frame(sc, ptr, mid, alt, typ, save_dir, sky_ref)
                    budget -= 1
                    work = True
                    log(
                        f"az {mid:3d}: alt {alt:5.1f}  {typ:9s} [refine {a0}-{a1}]",
                        flush=True,
                    )
                except (SunGuard, PointingError) as e:
                    log(f"az {mid:3d}: refine skipped ({e})", flush=True)
    return mask, skipped, profiles


# ---- targeted measurement -------------------------------------------------
def plan_targeted(prior_alt, sigma=3.0, span=2.5, step=None, repeats=3):
    """Altitudes to sample when the horizon is already roughly known.

    A blind scan spends every pointing locating a boundary to within its own
    step size and returns a single number with no error bar. Given a prior — a
    photo-derived horizon, or a previous sweep — the same budget can be spent
    *at* the boundary instead, sampling it repeatedly.

    That buys two things a blind scan cannot give. Repeats at one altitude turn
    a moving branch from an unmeasurable bias into measurable variance, so wind
    shows up as spread rather than as a wrong answer. And sampling across the
    boundary rather than down to it yields the transition's width, which is the
    honest uncertainty of a canopy edge that genuinely is not a line.

    Returns [(altitude, repeats), ...] from high to low.
    """
    step = step or max(0.5, sigma * span / 5.0)
    lo = prior_alt - sigma * span
    hi = prior_alt + sigma * span
    n = max(3, int(round((hi - lo) / step)) + 1)
    alts = [hi - i * (hi - lo) / (n - 1) for i in range(n)]
    return [(round(a, 2), repeats) for a in alts]


def fit_transition(samples, sky_ref, frac=SKY_LUM_FRACTION):
    """Estimate the horizon and its uncertainty from repeated samples.

    `samples` is [(altitude, [lum, lum, ...]), ...]. Each altitude is scored by
    the fraction of its repeats that read as sky, giving a soft profile rather
    than a hard one; the horizon is where that fraction crosses one half, found
    by linear interpolation between the bracketing altitudes.

    Returns (altitude, sigma, detail). `sigma` is the width of the transition —
    the altitude span over which the sky fraction goes from mostly-sky to
    mostly-terrain. A wall gives a narrow transition; a windblown canopy gives a
    wide one, and that width is the uncertainty the mask should carry.
    """
    thresh = frac * sky_ref
    rows = []
    for alt, lums in sorted(samples, key=lambda s: -s[0]):
        if not lums:
            continue
        rows.append((alt, sum(1 for v in lums if v >= thresh) / len(lums), len(lums)))
    if len(rows) < 2:
        return None, None, {"reason": "not enough altitudes"}
    if rows[0][1] < 0.5:
        return None, None, {"reason": "no sky at the top of the sampled range"}
    if rows[-1][1] >= 0.5:
        return None, None, {"reason": "still sky at the bottom of the sampled range"}
    cross = None
    for i in range(len(rows) - 1):
        (a0, f0, _), (a1, f1, _) = rows[i], rows[i + 1]
        if f0 >= 0.5 > f1:
            t = (f0 - 0.5) / (f0 - f1) if f0 != f1 else 0.5
            cross = a0 + t * (a1 - a0)
            break
    if cross is None:
        return None, None, {"reason": "no crossing"}
    upper = [a for a, f, _ in rows if f >= 0.84]
    lower = [a for a, f, _ in rows if f <= 0.16]
    width = (min(upper) - max(lower)) if (upper and lower) else None
    sigma = abs(width) / 2.0 if width is not None else None
    return (
        round(cross, 2),
        round(sigma, 2) if sigma is not None else None,
        {"profile": rows, "n_alts": len(rows)},
    )


# ---- per-boundary models --------------------------------------------------
# A roofline and a tree crown are not the same kind of edge, so they should not
# be measured or judged by the same rule. Which one a column holds currently
# comes from the photo segmentation, because at 250mm focused at infinity every
# terrestrial target is far inside the hyperfocal distance, so the scope sees a
# blur and can report brightness but not identity.
#
# That is a limit of the focus position, not of the instrument. The scope can
# autofocus in scenery mode and resolve terrestrial detail, which would make
# type measurable from the telescope too and the two sources cross-checkable
# rather than one substituting for the other. See terminus-32; nothing below
# depends on it yet.
BOUNDARY_MODELS = {
    # A hard edge really is a step. Demand a clean one, expect it to be narrow,
    # and treat a wide transition as evidence something is wrong — most likely a
    # pale surface in twilight sitting partway between sky and ground.
    "structure": {
        "edge_snr": 2.5,
        "run": 6,
        "expect_width_deg": 1.0,
        "max_width_deg": 4.0,
        "repeats": 2,
        "buffer_deg": 1.0,
        "seasonal": False,
    },
    # Foliage is partially transmissive and moves. A wide transition is the
    # correct answer, not a failure, so accept a weaker step but insist on more
    # repeats to separate wind from structure.
    "tree": {
        "edge_snr": 2.0,
        "run": 4,
        "expect_width_deg": 4.0,
        "max_width_deg": 12.0,
        "repeats": 4,
        "buffer_deg": 3.0,
        "seasonal": True,
    },
}
DEFAULT_MODEL = "structure"


def boundary_model(kind):
    """Measurement and acceptance parameters for a boundary of this kind.

    Refuses an EMPTY kind rather than defaulting it. An empty type means the
    column was measured but not named — see `obstruction_type` — and quietly
    handing it the structure model would be the same bug this module's own
    comment above describes, one layer down: a tree column measured at night
    would be judged by the rule for a wall, which is exactly the case that
    matters most. Nothing calls this yet, so raising costs nothing now and turns
    a silent default into a decision at the moment someone wires it up.

    An unrecognised but non-empty kind still falls back, because that is a
    spelling mistake rather than an absence of evidence.
    """
    if not (kind or "").strip():
        raise ValueError(
            "no obstruction type for this column, so no boundary model applies. "
            "Decide explicitly: measure the type from the photo (type_source: "
            "photo), or pick a model deliberately and record why."
        )
    return BOUNDARY_MODELS.get(kind.lower(), BOUNDARY_MODELS[DEFAULT_MODEL])


def judge_width(kind, width_deg):
    """Is a measured transition width consistent with this kind of boundary?

    Returns (verdict, note). The interesting case is a structure boundary that
    comes back wide: a wall does not have a soft edge, so the width is telling
    you the column is not what it was labelled, or that the sky/terrain contrast
    has collapsed — exactly what a lit roof against a darkening sky produces.
    """
    if not (kind or "").strip():
        return "unknown", "the column has no type, so there is no rule to judge its width by"
    m = boundary_model(kind)
    if width_deg is None:
        return "unknown", "no width measured"
    if width_deg > m["max_width_deg"]:
        if kind == "structure":
            return "suspect", (
                f"a hard edge should be sharp; {width_deg:.1f} deg of transition "
                "suggests a pale surface against a dim sky, or a mislabelled column"
            )
        return "suspect", f"{width_deg:.1f} deg exceeds even foliage tolerance"
    if kind == "tree" and width_deg < 0.5:
        return "suspect", "foliage with a knife edge is more likely a mislabelled structure"
    return "ok", f"{width_deg:.1f} deg is consistent with {kind}"
