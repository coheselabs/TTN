"""How the cloud answers a measurement it cannot store."""

import json

import psycopg2
import pytest

from cloud import data_pipeline, server

GOOD = {"target_name": "Z Cam", "bjd": 2461391.7, "magnitude": 11.2,
        "uncertainty": 0.05, "quality_flag": "good"}


@pytest.fixture
def quiet(monkeypatch):
    monkeypatch.setattr(data_pipeline.incidents, "log", lambda *a, **k: None)


def test_bounds_failure_is_marked_rejected(quiet, caplog):
    result = data_pipeline.ingest_measurement("node_x", dict(GOOD, magnitude=99.0))
    assert result["rejected"] is True
    assert "Measurement refused from node_x" in caplog.text


@pytest.mark.parametrize("error,flag", [(psycopg2.DataError("bad"), "rejected"),
                                        (psycopg2.OperationalError("down"), "retry")])
def test_storage_failures_say_whether_to_retry(quiet, monkeypatch, error, flag):
    def boom(*a, **k):
        raise error

    monkeypatch.setattr(data_pipeline.db, "execute", boom)
    assert data_pipeline.ingest_measurement("node_x", dict(GOOD))[flag] is True


@pytest.mark.parametrize("result,status", [
    ({"ok": True, "id": 1}, 200),
    ({"ok": False, "rejected": True}, 200),
    ({"ok": False, "retry": True}, 503),
])
def test_route_status(monkeypatch, result, status):
    monkeypatch.setattr(server.data_pipeline, "ingest_measurement",
                        lambda *a: result)
    with server.app.test_request_context(json={"measurement": GOOD}):
        _, code = server.api_measurements.__wrapped__({"node_id": "node_x"})
    assert code == status


def test_grading_reasons_are_stored_and_logged(quiet, monkeypatch, caplog):
    seen = {}

    def fake(sql, params, **k):
        seen["sql"], seen["params"] = sql, params
        return 1

    monkeypatch.setattr(data_pipeline.db, "execute", fake)
    monkeypatch.setattr(data_pipeline, "cross_validate", lambda *a: None)
    reasons = [{"check": "snr", "value": 5.7, "threshold": 10.0, "outcome": "fail"}]
    with caplog.at_level("INFO"):
        data_pipeline.ingest_measurement(
            "node_x", dict(GOOD, quality_flag="poor", comparison_stars=3,
                           quality_reasons=reasons))
    assert seen["sql"].count("%s") == len(seen["params"])
    assert json.loads(seen["params"][-1]) == reasons
    assert "quality=poor (snr=5.7 fail)" in caplog.text
