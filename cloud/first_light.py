"""
Give a new telescope a first night that ends with an AAVSO observation.

Most of the nightly programme is transiting planets, which AAVSO does not take
as variable-star observations, or faint targets. A telescope that has never
produced a reportable measurement therefore gets one easy variable star at the
start of its night, ahead of the planner's own choices, until it has one.

The stars are short-period pulsators that stay between about magnitude 8.7 and
11 all night, every night: bright enough for a small telescope in one frame,
not so bright that they saturate. Coordinates and ranges are from VSX.
"""

from __future__ import annotations

import hashlib
import json
import logging
from datetime import datetime, timedelta, timezone
from typing import Optional

from cloud import db
from src.shared_models import EXOPLANET_NAME_PATTERN, PlanItem

logger = logging.getLogger("cloud.first_light")

#: name, RA (deg), Dec (deg), V at maximum
STARS = (
    ("RR Cet", 23.03404, 1.34175, 9.15),
    ("SS For", 31.96658, -26.86603, 9.45),
    ("X Ari", 47.12867, 10.44589, 8.97),
    ("SZ Lyn", 122.39896, 44.47156, 9.08),
    ("TT Lyn", 135.78246, 44.58558, 9.42),
    ("RR Leo", 151.93108, 23.99175, 9.92),
    ("TU UMa", 172.45204, 30.06733, 9.26),
    ("SW Dra", 184.44429, 69.51061, 9.94),
    ("SV Hya", 187.62710, -26.04753, 9.78),
    ("RS Boo", 218.38837, 31.75461, 9.69),
    ("MT Tel", 285.55117, -46.65336, 8.70),
    ("XZ Cyg", 293.12212, 56.38819, 8.75),
    ("V Ind", 317.87462, -45.07456, 9.33),
    ("CY Aqr", 339.44937, 1.53439, 10.42),
    ("DY Peg", 347.21329, 17.21556, 10.00),
)

#: High enough for clean photometry, clear of the zenith, where an alt-az
#: mount cannot follow a star well.
_MIN_ALT, _MAX_ALT = 35.0, 75.0
_MINUTES = 15.0
_MAX_FRAMES = 30


def needs_first_light(node_id: str) -> bool:
    """True until the telescope has measured something AAVSO would take."""
    return not db.query_one(
        """SELECT 1 AS x FROM measurements m
             LEFT JOIN targets t ON t.name = m.target_name
            WHERE m.node_id = %s AND m.quality_flag IN ('good', 'acceptable')
              AND COALESCE(UPPER(t.target_type), '') <> 'EXOPLANET'
              AND m.target_name !~ %s LIMIT 1""",
        (node_id, EXOPLANET_NAME_PATTERN))


def choose(ctx, now: Optional[datetime] = None) -> Optional[tuple]:
    """(start time, star) for the earliest slot with a well-placed star."""
    from cloud.conditions import altaz_curve, horizon_min_alt
    from cloud.network_planner import STEP_MIN

    now = now or datetime.now(timezone.utc)
    end = ctx.slot_utc(ctx.n_slots)
    best = None
    for star in STARS:
        up = [max(_MIN_ALT, ctx.min_alt, horizon_min_alt(ctx.horizon_mask, az))
              <= alt <= _MAX_ALT and (when, alt)
              for when, alt, az in altaz_curve(star[1], star[2], ctx.lat, ctx.lon,
                                               ctx.t0, end, step_min=STEP_MIN)]
        # Well placed now and still so when the visit ends.
        for here, after in zip(up, up[1:]):
            if not (here and after) or here[0] < now - timedelta(minutes=5):
                continue
            rank = (here[0], -here[1])
            if best is None or rank < best[0]:
                best = (rank, here[0], star)
            break
    return best and (best[1], best[2])


def _overlaps(item, start: datetime, end: datetime) -> bool:
    try:
        begins = datetime.fromisoformat(item.starts_at_utc.replace("Z", "+00:00"))
    except (AttributeError, ValueError):
        return False
    minutes = max(float(item.duration_minutes or 0.0),
                  float(item.expDur) * int(item.expCount) / 60.0)
    return begins < end and begins + timedelta(minutes=minutes) > start


def _register(star: tuple) -> str:
    """Make sure the star has a target row (its coordinates date the report).

    Inactive, so the planner does not give it to the whole fleet.
    """
    from cloud.alerts import TYPE_PRIORITY, _target_id_for

    name, ra, dec, mag = star
    target_id = _target_id_for(name)
    now = datetime.now(timezone.utc).isoformat()
    db.execute(
        """INSERT INTO targets
               (target_id, name, ra_deg, dec_deg, mag, mag_band, target_type,
                priority, sources, discovered_at, last_updated, active)
           VALUES (%s,%s,%s,%s,%s,'V','VAR',%s,%s,%s,%s,0)
           ON CONFLICT DO NOTHING""",
        (target_id, name, ra, dec, mag, TYPE_PRIORITY["VAR"],
         json.dumps(["first_light"]), now, now))
    return target_id


def add_to_plan(ctx, node: dict, items: list, config: dict,
                save: bool = True) -> list:
    """``items`` with a first-light star in it, when this telescope needs one."""
    if not (config.get("scheduler") or {}).get("first_light", False):
        return items
    if not needs_first_light(ctx.node_id):
        return items
    pick = choose(ctx)
    if pick is None:
        logger.info("No first-light star is well placed for %s tonight", ctx.node_id)
        return items
    from cloud.scheduler import choose_exposure

    when, star = pick
    name, ra, dec, mag = star
    exp, count = choose_exposure(mag, node)
    count = min(count, _MAX_FRAMES, max(5, int(_MINUTES * 60 * 0.7 / exp)))
    target_id = _register(star) if save else ""
    first = PlanItem(
        target=name, target_id=target_id, ra=round(ra / 15.0, 6), dec=round(dec, 6),
        expDur=exp, expCount=count,
        startTime=(when + ctx.utc_offset).strftime("%H:%M"),
        starts_at_utc=when.isoformat(),
        latest_start_utc=(when + timedelta(minutes=60)).isoformat(),
        filter="CV", task_type="science", priority=1.0,
        item_id="item_" + hashlib.sha256(
            f"{ctx.node_id}:{name}:{when.isoformat()}".encode()).hexdigest()[:16],
        notes=f"First light: an easy variable star for AAVSO (mag {mag})",
        explanation={"engine": "chorus", "first_light": True})
    end = when + timedelta(minutes=_MINUTES)
    kept = [i for i in items if not _overlaps(i, when, end)]
    logger.info("First-light star %s for %s at %s (replaces %d item(s))",
                name, ctx.node_id, when.isoformat(), len(items) - len(kept))
    return sorted(kept + [first], key=lambda i: i.starts_at_utc or i.startTime)
