"""Sunrise and sunset at the site.

One caller: the floodlight's device timer, which has to follow the season
without anything in this system running at dawn. NOAA's low-accuracy series is
within about two minutes at inhabited latitudes, which is far inside what a
lamp window needs.
"""

from __future__ import annotations

import math
from datetime import UTC, date, datetime, time, timedelta

# The sun's upper limb on the horizon, with standard refraction.
_ZENITH = math.radians(90.833)


def sun_times(day: date, lat: float, lon: float) -> tuple[datetime, datetime] | None:
    """(sunrise, sunset) in UTC for the solar day `day` at lat/lon in degrees,
    east positive. None when the sun does not cross the horizon that day."""
    g = 2 * math.pi / 365 * (day.timetuple().tm_yday - 1)
    eqtime = 229.18 * (
        0.000075
        + 0.001868 * math.cos(g)
        - 0.032077 * math.sin(g)
        - 0.014615 * math.cos(2 * g)
        - 0.040849 * math.sin(2 * g)
    )
    decl = (
        0.006918
        - 0.399912 * math.cos(g)
        + 0.070257 * math.sin(g)
        - 0.006758 * math.cos(2 * g)
        + 0.000907 * math.sin(2 * g)
        - 0.002697 * math.cos(3 * g)
        + 0.00148 * math.sin(3 * g)
    )
    phi = math.radians(lat)
    cos_ha = math.cos(_ZENITH) / (math.cos(phi) * math.cos(decl)) - math.tan(
        phi
    ) * math.tan(decl)
    if not -1.0 < cos_ha < 1.0:
        return None
    ha = math.degrees(math.acos(cos_ha))
    midnight = datetime.combine(day, time(), UTC)
    return (
        midnight + timedelta(minutes=720 - 4 * (lon + ha) - eqtime),
        midnight + timedelta(minutes=720 - 4 * (lon - ha) - eqtime),
    )
