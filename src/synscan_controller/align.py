"""Star alignment support: a small bright-star catalog and sidereal-time-based
star selection for the CLI ``align 1|2|3`` procedure.

The align procedure itself lives in :mod:`synscan_controller.cli`: for each
chosen star the controller slews there (via the existing ``goto``), the user
centers the star in the eyepiece/camera and confirms in the CLI, and the
controller sends the sync command of the detected protocol dialect
(v3 hex ``:sXXXXXXXX,XXXXXXXX#``; v4 ASCII ``:Sr…#`` + ``:Sd…#`` + ``:CM#``).

Star choice is deliberately simple and *rough*: a built-in list of bright
stars (J2000 RA/Dec) is filtered by a local-sidereal-time/altitude estimate
(cutoff :data:`MIN_ALTITUDE_DEG`) so the first star is actually up, then
picked highest-altitude-first with at least :data:`MIN_RA_SEPARATION_HOURS`
of RA separation for sky coverage.  The sidereal time uses the standard
low-precision GMST formula (good to ~1 s per day); no precession, refraction
or horizon model — good enough to put a bright star in the finder, which is
all the procedure needs.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import UTC, datetime

#: Minimum altitude (deg) for a star to count as "up".
MIN_ALTITUDE_DEG = 20.0
#: Minimum RA separation (hours, circular) between chosen alignment stars.
MIN_RA_SEPARATION_HOURS = 2.0


@dataclass(frozen=True)
class AlignmentStar:
    """A bright alignment star: J2000 coordinates."""

    name: str
    ra_hours: float  # right ascension, decimal hours 0..24
    dec_deg: float  # declination, signed degrees -90..+90


#: Built-in catalog of bright stars (J2000), spread across RA so any sidereal
#: time has several candidates up: Vega, Altair, Deneb, Arcturus, Capella,
#: Betelgeuse, Polaris, Procyon, Regulus, Spica, Antares, Fomalhaut.
BRIGHT_STARS: tuple[AlignmentStar, ...] = (
    AlignmentStar("Polaris", 2.5303, 89.2642),
    AlignmentStar("Capella", 5.2781, 45.9981),
    AlignmentStar("Betelgeuse", 5.9195, 7.4069),
    AlignmentStar("Procyon", 7.6550, 5.2250),
    AlignmentStar("Regulus", 10.1394, 11.9672),
    AlignmentStar("Spica", 13.4200, -11.1614),
    AlignmentStar("Arcturus", 14.2611, 19.1825),
    AlignmentStar("Antares", 16.4900, -26.4319),
    AlignmentStar("Vega", 18.6156, 38.7836),
    AlignmentStar("Altair", 19.8464, 8.8683),
    AlignmentStar("Deneb", 20.6906, 45.2803),
    AlignmentStar("Fomalhaut", 22.9608, -29.6222),
)

_J2000 = datetime(2000, 1, 1, 12, 0, tzinfo=UTC)


def gmst_hours(now_utc: datetime) -> float:
    """Greenwich mean sidereal time in decimal hours (low-precision formula)."""
    if now_utc.tzinfo is None:
        now_utc = now_utc.replace(tzinfo=UTC)
    days = (now_utc - _J2000).total_seconds() / 86400.0
    gmst_deg = (280.46061837 + 360.98564736629 * days) % 360.0
    return gmst_deg / 15.0


def local_sidereal_time_hours(now_utc: datetime, *, longitude_east: float) -> float:
    """Local sidereal time in decimal hours for an east-positive longitude."""
    return (gmst_hours(now_utc) + longitude_east / 15.0) % 24.0


def altitude_deg(
    *, ra_hours: float, dec_deg: float, lst_hours: float, latitude_deg: float
) -> float:
    """Rough topocentric altitude (deg) of a star; no refraction/horizon model."""
    hour_angle = math.radians((lst_hours - ra_hours) * 15.0)
    dec = math.radians(dec_deg)
    lat = math.radians(latitude_deg)
    sin_alt = (
        math.sin(lat) * math.sin(dec)
        + math.cos(lat) * math.cos(dec) * math.cos(hour_angle)
    )
    return math.degrees(math.asin(max(-1.0, min(1.0, sin_alt))))


def ra_separation_hours(a_hours: float, b_hours: float) -> float:
    """Circular RA separation in hours (0..12)."""
    d = abs((a_hours - b_hours) % 24.0)
    return min(d, 24.0 - d)


def select_alignment_stars(
    count: int, *, now_utc: datetime, latitude: float, longitude_east: float
) -> list[AlignmentStar]:
    """Pick ``count`` alignment stars that are up right now, best first.

    Candidates are catalog stars above :data:`MIN_ALTITUDE_DEG`, sorted by
    descending altitude; stars are picked greedily while keeping at least
    :data:`MIN_RA_SEPARATION_HOURS` of RA from every already-picked star
    (the separation rule is relaxed if the sky is too sparse).

    Raises :class:`ValueError` if ``count`` < 1 or fewer than ``count``
    bright stars are up at this time and location.
    """
    if count < 1:
        raise ValueError(f"count must be >= 1, got {count}")
    lst = local_sidereal_time_hours(now_utc, longitude_east=longitude_east)

    def alt_of(star: AlignmentStar) -> float:
        return altitude_deg(
            ra_hours=star.ra_hours,
            dec_deg=star.dec_deg,
            lst_hours=lst,
            latitude_deg=latitude,
        )

    candidates = sorted(
        (s for s in BRIGHT_STARS if alt_of(s) >= MIN_ALTITUDE_DEG),
        key=lambda s: -alt_of(s),
    )
    picked: list[AlignmentStar] = []
    for star in candidates:
        if len(picked) == count:
            break
        if all(
            ra_separation_hours(star.ra_hours, p.ra_hours) >= MIN_RA_SEPARATION_HOURS
            for p in picked
        ):
            picked.append(star)
    if len(picked) < count:  # sparse sky: relax the separation rule
        for star in candidates:
            if len(picked) == count:
                break
            if star not in picked:
                picked.append(star)
    if len(picked) < count:
        raise ValueError(
            f"only {len(picked)} bright stars above {MIN_ALTITUDE_DEG:.0f} deg at this "
            f"time/location; cannot pick {count}"
        )
    return picked
