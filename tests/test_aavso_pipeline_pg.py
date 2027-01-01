"""The AAVSO queue against a real PostgreSQL: what is sent, held and told."""
import json
from datetime import datetime, timedelta, timezone

import pytest

from src import aavso_webobs
from tests.fuzz import pgtmp

pytestmark = pytest.mark.skipif(not pgtmp.available(), reason="needs PostgreSQL")


@pytest.fixture(scope="module")
def pg():
    from cloud import db
    with pgtmp.TempPostgres() as server:
        db.init(server.dsn)
        yield db


@pytest.fixture
def cloud(pg, monkeypatch, tmp_path):
    from cloud import data_pipeline, ops_alerts
    for table in ("member_highlights", "notifications", "measurements",
                  "aavso_batches", "node_members", "members", "targets"):
        pg.execute(f"DELETE FROM {table}")
    monkeypatch.setattr(ops_alerts, "send", lambda *a, **k: None)
    sent = []

    def submit(text, name, cfg, expected=None, **k):
        sent.append([e.name for e in expected])
        return aavso_webobs.Result(submit.status, accepted=len(expected),
                                   delivered=submit.delivered)
    submit.status, submit.delivered = "accepted", None
    monkeypatch.setattr(aavso_webobs, "submit", submit)
    config = {"aavso": {"observer_code": "EGBA", "dry_run": False, "username": "u",
                        "password": "p", "audit_dir": str(tmp_path)}}
    return data_pipeline, pg, submit, sent, config


def _insert(db, table, **values):
    """Insert the given values that are columns of the table."""
    cols = {r["column_name"] for r in db.query(
        "SELECT column_name FROM information_schema.columns WHERE table_name = %s",
        (table,))}
    row = {k: v for k, v in values.items() if k in cols}
    db.execute(f"INSERT INTO {table} ({','.join(row)}) VALUES "
               f"({','.join(['%s'] * len(row))}) ON CONFLICT DO NOTHING",
               tuple(row.values()))


def add(db, star, hours_ago, node="n1", **extra):
    row = {"node_id": node, "target_name": star, "bjd": 2461396.5, "hjd": 2461396.499,
           "magnitude": 10.0, "uncertainty": 0.02, "filter": "CV",
           "quality_flag": "good", "validation_status": "single",
           "received_at": (datetime.now(timezone.utc)
                           - timedelta(hours=hours_ago)).isoformat(), **extra}
    return db.execute(
        f"INSERT INTO measurements ({','.join(row)}) VALUES "
        f"({','.join(['%s'] * len(row))})", tuple(row.values()), returning_id=True)


def test_first_observation_goes_out_sooner_and_the_member_is_told(cloud):
    pipeline, db, submit, sent, config = cloud
    now = datetime.now(timezone.utc).isoformat()
    _insert(db, "users", id="u1", user_id="u1", email="pat@example.com",
            password_hash="x", salt="x", created_at=now)
    _insert(db, "members", user_id="u1", created_at=now, joined_at=now)
    _insert(db, "node_members", node_id="n1", user_id="u1", role="owner",
            claimed_at=now)
    add(db, "RR Cet", 0.5)
    assert pipeline.submit_pending_batch(config)["status"] == "empty"

    add(db, "X Ari", 2)
    assert pipeline.submit_pending_batch(config)["status"] == "accepted"
    assert sent == [["X Ari"]]
    note = db.query_one("SELECT type, payload FROM notifications WHERE user_id = 'u1'")
    assert note["type"] == "aavso_accepted" and json.loads(note["payload"])["first"]
    assert db.query_one("SELECT headline FROM member_highlights")["headline"].startswith(
        "Your first observation")

    # Established now, so the next one waits the normal six hours.
    add(db, "SZ Lyn", 2)
    assert pipeline.submit_pending_batch(config)["status"] == "empty"


def test_mistimed_stacks_are_held_and_fixed_ones_are_sent(cloud):
    pipeline, db, submit, sent, config = cloud
    add(db, "RX And", 9, fits_file="RX_And_coadd11_19ca7a26.fits")
    add(db, "SS Cyg", 9, fits_file="SS_Cyg_coadd20_19ca7a26.fits", time_ref="mid_exposure")
    pipeline.submit_pending_batch(config)
    assert sent == [["SS Cyg"]]


def test_unconfirmed_is_never_sent_twice_but_is_found_later(cloud, monkeypatch):
    pipeline, db, submit, sent, config = cloud
    add(db, "RX And", 9)
    submit.status, submit.delivered = "unconfirmed", [False]
    assert pipeline.submit_pending_batch(config)["status"] == "unconfirmed"
    config["aavso"]["retry_after_failure_hours"] = 0
    assert pipeline.submit_pending_batch(config)["status"] == "empty"
    assert len(sent) == 1

    monkeypatch.setattr(aavso_webobs, "find_delivered", lambda e, c: [True] * len(e))
    assert pipeline.reconcile_with_archive(config) == 1
    assert db.query_one("SELECT aavso_submitted AS s FROM measurements")["s"] == 1


def test_first_light_until_something_reportable_was_measured(cloud):
    from cloud import first_light
    _, db, *_ = cloud
    assert first_light.needs_first_light("n1")
    add(db, "WASP-33 b", 1)
    add(db, "RR Cet", 1, quality_flag="poor")
    assert first_light.needs_first_light("n1")
    first_light._register(first_light.STARS[0])
    first_light._register(first_light.STARS[0])
    row = db.query_one("SELECT active, ra_deg FROM targets WHERE name = 'RR Cet'")
    assert row["active"] == 0 and row["ra_deg"] == pytest.approx(23.03404)
    add(db, "X Ari", 1)
    assert not first_light.needs_first_light("n1")


def test_a_new_telescope_gets_its_star_from_the_real_planner(cloud, caplog,
                                                            monkeypatch):
    from cloud import conditions, nightly, registry
    from cloud.chorus import planner
    _, db, *_ = cloud
    # An unanswered night only starts after the evening deadline, and a cloudy
    # forecast holds it: pin both, or the result depends on when this runs.
    # 20:00 at the node (UTC-5), with no forecast to be had.
    evening = (datetime.now(timezone.utc) - timedelta(hours=5)).replace(
        hour=20, minute=0) + timedelta(hours=5)
    monkeypatch.setattr(nightly, "_now", lambda: evening)
    monkeypatch.setattr(conditions, "fetch_astronomy_weather", lambda *a, **k: None)
    monkeypatch.setattr(conditions, "fetch_weather", lambda *a, **k: None)
    now = datetime.now(timezone.utc).isoformat()
    _insert(db, "nodes", node_id="new", api_key="test-key", api_key_hash="x", latitude=40.9,
            longitude=-73.7, utc_offset_hours=-5, status="active", aperture_mm=50,
            focal_length_mm=250, min_altitude_deg=25, horizon_mask="[]",
            filters='["CV"]', registered_at=now, created_at=now, last_heartbeat=now,
            mount_type="alt_az", limiting_magnitude=14.0)
    node = next(n for n in registry.list_nodes() if n["node_id"] == "new")
    config = {"scheduler": {"first_light": True}}
    plan = planner.plan_single_node(node, config)
    assert "First-light star skipped" not in caplog.text
    first = [i for i in plan.items if (i.explanation or {}).get("first_light")]
    assert len(first) == 1 and first[0].target_id
    saved = db.query_one("SELECT * FROM plans WHERE node_id = 'new'")
    assert first[0].target in str(dict(saved))
    # Not handed to the rest of the fleet.
    assert db.query_one("SELECT active FROM targets WHERE name = %s",
                        (first[0].target,))["active"] == 0

    add(db, "RR Cet", 1, node="new")
    plan = planner.plan_single_node(node, config)
    assert not [i for i in plan.items if (i.explanation or {}).get("first_light")]
