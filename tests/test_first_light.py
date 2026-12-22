"""A new telescope's first night includes a star AAVSO will take."""
from datetime import datetime, timedelta, timezone
from unittest import mock

import pytest

from cloud import first_light
from cloud.network_planner import NodeContext
from src.shared_models import PlanItem

ON = {"scheduler": {"first_light": True}}


def ctx(lat=40.9, lon=-73.7, month=12, mask=()):
    t0 = datetime(2026, month, 21, 0, 0, tzinfo=timezone.utc) - timedelta(hours=lon / 15)
    t0 -= timedelta(hours=5)                     # about 19:00 local solar time
    return NodeContext(node={}, node_id="n1", lat=lat, lon=lon, t0=t0,
                       t1=t0 + timedelta(hours=9), n_slots=36,
                       utc_offset=timedelta(hours=-5), min_alt=25.0,
                       horizon_mask=list(mask), filters=["CV"], cooled=False,
                       mount_type="alt_az", cloud_relax=0.0, max_targets=12)


def item(name, at, minutes=10):
    return PlanItem(target=name, starts_at_utc=at.isoformat(), expDur=10,
                    expCount=int(minutes * 6))


@pytest.mark.parametrize("lat", [55.0, 40.9, 20.0, -33.9])
@pytest.mark.parametrize("month", [1, 3, 5, 7, 9, 11])
def test_there_is_a_star_early_in_every_night(lat, month):
    from cloud.conditions import target_alt
    c = ctx(lat=lat, month=month)
    when, star = first_light.choose(c, now=c.t0)
    assert 35 <= target_alt(star[1], star[2], c.lat, c.lon, when) <= 75
    assert when - c.t0 <= timedelta(hours=5)


def plan(c, items, needs=True, config=ON):
    with mock.patch.object(first_light, "needs_first_light", return_value=needs), \
         mock.patch.object(first_light, "_register", return_value="tgt_x"), \
         mock.patch.object(first_light, "choose",
                           return_value=(c.t0, first_light.STARS[2])):
        return first_light.add_to_plan(c, {}, items, config)


def test_it_takes_the_slot_and_keeps_the_rest():
    c = ctx()
    out = plan(c, [item("planet b", c.t0), item("later", c.t0 + timedelta(hours=2))])
    assert [i.target for i in out] == ["X Ari", "later"]
    assert out[0].expCount * out[0].expDur <= 15 * 60
    assert out[0].ra == pytest.approx(47.12867 / 15, abs=1e-5)


def test_only_for_telescopes_that_need_it():
    c = ctx()
    items = [item("planet b", c.t0)]
    assert plan(c, items, needs=False) is items
    assert plan(c, items, config={}) is items


def test_a_blocked_sky_leaves_the_plan_alone():
    c = ctx(mask=[[89, 0], [89, 180]])
    assert first_light.choose(c, now=c.t0) is None
