import pytest

from app import db


def _unique_batch(prefix="R"):
    import uuid
    return f"{prefix}-{uuid.uuid4().hex[:8]}"


def _stopped_batch(client, n=5):
    """Create the standard 5-record batch and stop it with an impossible check.

    Returns (batch_id, current_version, checks) where ``checks`` maps the
    sample id to its latest check row id.
    """
    batch_id = _unique_batch()
    client.post("/api/batches", json={
        "batch_id": batch_id,
        "probe_id": "probe-7",
        "records": [
            {"sample_id": 1, "temp_code": 10},
            {"sample_id": 2, "temp_code": 25},
            {"sample_id": 3, "temp_code": 30},
            {"sample_id": 4, "temp_code": 40},
            {"sample_id": 5, "temp_code": 50},
        ],
    })
    # v1: satisfiable check on sample 2 (0.25 C when inside a segment).
    r1 = client.post(f"/api/batches/{batch_id}/checks", json={
        "sample_id": 2, "low_c": "0.20", "high_c": "0.30", "seen_version": 0,
    }).json()
    # v2: impossible interval on sample 3 (its readings are 0.30 / 3.0 C).
    r2 = client.post(f"/api/batches/{batch_id}/checks", json={
        "sample_id": 3, "low_c": "9.00", "high_c": "9.50", "seen_version": 1,
    }).json()
    conflict = client.get(f"/api/batches/{batch_id}/supply")
    assert conflict.status_code == 409
    return batch_id, 2, {2: r1["check_id"], 3: r2["check_id"]}


def test_retest_plan_returns_version_minimum_set_and_trial_segment(client):
    batch_id, version, check_ids = _stopped_batch(client)
    resp = client.post(f"/api/batches/{batch_id}/retest-plan", json={
        "seen_version": version,
        "frozen_check_ids": [check_ids[2]],
    })
    assert resp.status_code == 200
    body = resp.json()
    assert body["version"] == version
    assert body["plan_status"] == "feasible"
    # Only the impossible check on sample 3 must be re-measured.
    assert [item["check_id"] for item in body["retest_checks"]] == [check_ids[3]]
    assert [item["sample_id"] for item in body["retest_checks"]] == [3]
    segment = body["trial_segment"]
    assert segment is not None and len(segment) == 2
    assert body["passing_segments"] == [segment]


def test_retest_plan_with_stale_version_is_rejected(client):
    batch_id, version, check_ids = _stopped_batch(client)
    resp = client.post(f"/api/batches/{batch_id}/retest-plan", json={
        "seen_version": version - 1,
        "frozen_check_ids": [check_ids[2]],
    })
    assert resp.status_code == 409
    assert resp.json()["detail"]["error"] == "stale_version"


def test_retest_plan_rejects_superseded_or_unknown_frozen_check(client):
    batch_id, version, check_ids = _stopped_batch(client)
    resp = client.post(f"/api/batches/{batch_id}/retest-plan", json={
        "seen_version": version,
        "frozen_check_ids": [999999],
    })
    assert resp.status_code == 409
    assert resp.json()["detail"]["error"] == "check_not_current"

    # Correct sample 3 at version 3: check id from v2 is no longer current.
    corrected = client.post(f"/api/batches/{batch_id}/checks", json={
        "sample_id": 3, "low_c": "0.25", "high_c": "0.35", "seen_version": 2,
    }).json()
    assert corrected["version"] == 3
    resp = client.post(f"/api/batches/{batch_id}/retest-plan", json={
        "seen_version": 3,
        "frozen_check_ids": [check_ids[3]],
    })
    assert resp.status_code == 409
    assert resp.json()["detail"]["error"] == "check_not_current"


def test_retest_plan_no_solution_when_frozen_check_is_unsatisfiable(client):
    batch_id, version, check_ids = _stopped_batch(client)
    resp = client.post(f"/api/batches/{batch_id}/retest-plan", json={
        "seen_version": version,
        "frozen_check_ids": [check_ids[3]],
    })
    assert resp.status_code == 200
    body = resp.json()
    assert body["plan_status"] == "no_segment_passed"
    assert body["retest_checks"] == []
    assert body["trial_segment"] is None
    assert body["reason"]


def test_full_stop_to_resume_flow_records_group_at_one_version(client):
    batch_id, version, check_ids = _stopped_batch(client)

    # Foreman asks for the minimum plan while pinning the good check.
    plan = client.post(f"/api/batches/{batch_id}/retest-plan", json={
        "seen_version": version,
        "frozen_check_ids": [check_ids[2]],
    }).json()
    retest_id = plan["retest_checks"][0]["check_id"]
    assert retest_id == check_ids[3]

    # Backfill the whole group once, with the new field temperature interval.
    submit = client.post(f"/api/batches/{batch_id}/retests", json={
        "seen_version": version,
        "items": [{
            "check_id": retest_id,
            "sample_id": 3,
            "low_c": "0.25",
            "high_c": "0.35",
        }],
    })
    assert submit.status_code == 201
    body = submit.json()
    assert body["version"] == version + 1
    assert body["supply_status"] == "ok"
    assert body["passing_segments"]
    recorded = body["recorded"]
    assert len(recorded) == 1
    assert recorded[0]["replaced_check_id"] == retest_id
    assert recorded[0]["check_id"] != retest_id
    assert recorded[0]["version"] == version + 1

    # Supply resumes under the original rules at the new shared version.
    supply = client.get(f"/api/batches/{batch_id}/supply")
    assert supply.status_code == 200
    supply_body = supply.json()
    assert supply_body["version"] == version + 1
    assert supply_body["supply_status"] == "ok"
    available = {item["sample_id"]: item["temperature_c"]
                 for item in supply_body["available"]}
    assert available.get(3) == 0.30  # inside the passing segments: code 30 -> 0.30

    # Old check rows are retained as the version archive.
    from app.db import connect, get_db_path
    conn = connect(get_db_path())
    try:
        all_rows = conn.execute(
            "SELECT check_id, version FROM checks WHERE batch_id = ? ORDER BY check_id",
            (batch_id,),
        ).fetchall()
    finally:
        conn.close()
    versions = [row["version"] for row in all_rows]
    assert versions == [1, 2, 3]
    assert retest_id in [row["check_id"] for row in all_rows]


def test_retest_submit_stale_version_writes_nothing(client):
    batch_id, version, check_ids = _stopped_batch(client)
    resp = client.post(f"/api/batches/{batch_id}/retests", json={
        "seen_version": version - 1,
        "items": [{
            "check_id": check_ids[3], "sample_id": 3,
            "low_c": "0.25", "high_c": "0.35",
        }],
    })
    assert resp.status_code == 409
    assert resp.json()["detail"]["error"] == "stale_version"
    meta = client.get(f"/api/batches/{batch_id}").json()
    assert meta["version"] == version
    # Still stopped.
    assert client.get(f"/api/batches/{batch_id}/supply").status_code == 409


def test_retest_submit_rejects_missing_and_superseded_check(client):
    batch_id, version, check_ids = _stopped_batch(client)
    resp = client.post(f"/api/batches/{batch_id}/retests", json={
        "seen_version": version,
        "items": [{
            "check_id": 999999, "sample_id": 3,
            "low_c": "0.25", "high_c": "0.35",
        }],
    })
    assert resp.status_code == 409
    assert resp.json()["detail"]["error"] == "check_not_current"

    # A check id that belongs to an older (superseded) row is rejected too.
    corrected = client.post(f"/api/batches/{batch_id}/checks", json={
        "sample_id": 3, "low_c": "0.25", "high_c": "0.35", "seen_version": 2,
    }).json()
    resp = client.post(f"/api/batches/{batch_id}/retests", json={
        "seen_version": 3,
        "items": [{
            "check_id": check_ids[3], "sample_id": 3,
            "low_c": "0.25", "high_c": "0.35",
        }],
    })
    assert resp.status_code == 409
    assert resp.json()["detail"]["error"] == "check_not_current"
    meta = client.get(f"/api/batches/{batch_id}").json()
    assert meta["version"] == 3  # only the correction above was written


def test_retest_submit_check_sample_mismatch_is_rejected(client):
    batch_id, version, check_ids = _stopped_batch(client)
    resp = client.post(f"/api/batches/{batch_id}/retests", json={
        "seen_version": version,
        "items": [{
            "check_id": check_ids[3], "sample_id": 4,
            "low_c": "0.25", "high_c": "0.35",
        }],
    })
    assert resp.status_code == 409
    assert resp.json()["detail"]["error"] == "check_sample_mismatch"
    assert client.get(f"/api/batches/{batch_id}").json()["version"] == version


def test_retest_submit_still_conflicting_writes_nothing(client):
    batch_id, version, check_ids = _stopped_batch(client)
    # New interval that no reading of sample 3 can hit (0.30 inside / 3.0
    # outside): the rehearsal finds no passing segment.
    resp = client.post(f"/api/batches/{batch_id}/retests", json={
        "seen_version": version,
        "items": [{
            "check_id": check_ids[3], "sample_id": 3,
            "low_c": "7.00", "high_c": "7.50",
        }],
    })
    assert resp.status_code == 409
    assert resp.json()["detail"]["error"] == "retest_still_conflicts"
    assert client.get(f"/api/batches/{batch_id}").json()["version"] == version
    assert client.get(f"/api/batches/{batch_id}/supply").status_code == 409


def test_retest_submit_write_failure_rolls_back_entire_group(client, monkeypatch):
    batch_id, version, check_ids = _stopped_batch(client)

    def boom(*args, **kwargs):
        raise RuntimeError("disk full")

    monkeypatch.setattr(db, "insert_retest_group", boom)
    resp = client.post(f"/api/batches/{batch_id}/retests", json={
        "seen_version": version,
        "items": [{
            "check_id": check_ids[3], "sample_id": 3,
            "low_c": "0.25", "high_c": "0.35",
        }],
    })
    assert resp.status_code == 500
    assert resp.json()["detail"]["error"] == "write_failed"
    monkeypatch.undo()

    # Version, checks and stopped state are all untouched.
    assert client.get(f"/api/batches/{batch_id}").json()["version"] == version
    assert client.get(f"/api/batches/{batch_id}/supply").status_code == 409


def test_retest_submit_rejects_duplicate_check_ids_and_bad_intervals(client):
    batch_id, version, check_ids = _stopped_batch(client)
    resp = client.post(f"/api/batches/{batch_id}/retests", json={
        "seen_version": version,
        "items": [
            {"check_id": check_ids[3], "sample_id": 3,
             "low_c": "0.25", "high_c": "0.35"},
            {"check_id": check_ids[3], "sample_id": 3,
             "low_c": "0.20", "high_c": "0.30"},
        ],
    })
    assert resp.status_code == 422

    resp = client.post(f"/api/batches/{batch_id}/retests", json={
        "seen_version": version,
        "items": [{
            "check_id": check_ids[3], "sample_id": 3,
            "low_c": "0.90", "high_c": "0.10",
        }],
    })
    assert resp.status_code == 422
    assert client.get(f"/api/batches/{batch_id}").json()["version"] == version


def test_group_retest_shares_one_version_even_with_multiple_checks(client):
    batch_id = _unique_batch("G")
    client.post("/api/batches", json={
        "batch_id": batch_id,
        "probe_id": "probe-7",
        "records": [
            {"sample_id": 1, "temp_code": 10},
            {"sample_id": 2, "temp_code": 25},
            {"sample_id": 3, "temp_code": 30},
            {"sample_id": 4, "temp_code": 40},
            {"sample_id": 5, "temp_code": 50},
        ],
    })
    c2 = client.post(f"/api/batches/{batch_id}/checks", json={
        "sample_id": 2, "low_c": "9.00", "high_c": "9.50", "seen_version": 0,
    }).json()
    c3 = client.post(f"/api/batches/{batch_id}/checks", json={
        "sample_id": 3, "low_c": "8.00", "high_c": "8.50", "seen_version": 1,
    }).json()
    assert client.get(f"/api/batches/{batch_id}/supply").status_code == 409

    plan = client.post(f"/api/batches/{batch_id}/retest-plan", json={
        "seen_version": 2, "frozen_check_ids": [],
    }).json()
    assert plan["plan_status"] == "feasible"
    # Both intervals are impossible at either resolution, so every segment
    # fails both checks: the minimum set contains both, and the trial segment
    # only tells us which resolutions the new intervals must match.
    assert {item["check_id"] for item in plan["retest_checks"]} == {
        c2["check_id"], c3["check_id"]
    }

    # Submit both re-measurements as one group: both land at version 3.
    resp = client.post(f"/api/batches/{batch_id}/retests", json={
        "seen_version": 2,
        "items": [
            {"check_id": c2["check_id"], "sample_id": 2,
             "low_c": "0.20", "high_c": "0.30"},
            {"check_id": c3["check_id"], "sample_id": 3,
             "low_c": "0.25", "high_c": "0.35"},
        ],
    })
    assert resp.status_code == 201
    body = resp.json()
    assert body["version"] == 3
    assert {item["version"] for item in body["recorded"]} == {3}
    supply = client.get(f"/api/batches/{batch_id}/supply").json()
    assert supply["version"] == 3
    assert supply["supply_status"] == "ok"
    # Both corrected samples read at 0.01 C only inside segments that contain
    # both internal positions: start=1 and end 3 or 4.
    assert supply["passing_segments"] == [[1, 3], [1, 4]]


def test_retest_endpoints_404_for_unknown_batch(client):
    resp = client.post("/api/batches/nope/retest-plan", json={
        "seen_version": 0, "frozen_check_ids": [],
    })
    assert resp.status_code == 404
    resp = client.post("/api/batches/nope/retests", json={
        "seen_version": 0,
        "items": [{"check_id": 1, "sample_id": 1,
                  "low_c": "0.1", "high_c": "0.2"}],
    })
    assert resp.status_code == 404
