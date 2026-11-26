import pytest

from app import db


def _unique_batch(prefix="B"):
    # TestClient keeps one DB for the whole session; make ids unique.
    import uuid
    return f"{prefix}-{uuid.uuid4().hex[:8]}"


def test_healthz(client):
    resp = client.get("/healthz")
    assert resp.status_code == 200
    assert resp.json() == {"status": "ok"}


def test_full_workflow_consistent_supply_and_pending(client):
    batch_id = _unique_batch()
    resp = client.post("/api/batches", json={
        "batch_id": batch_id,
        "probe_id": "probe-7",
        "records": [
            {"sample_id": 5, "temp_code": 50},
            {"sample_id": 1, "temp_code": 10},
            {"sample_id": 3, "temp_code": 30},
            {"sample_id": 2, "temp_code": 25},
            {"sample_id": 4, "temp_code": 40},
        ],
    })
    assert resp.status_code == 201
    body = resp.json()
    # Stored sorted by sample_id.
    assert [r["sample_id"] for r in body["records"]] == [1, 2, 3, 4, 5]
    assert body["version"] == 0

    # No checks yet: nothing supplied.
    resp = client.get(f"/api/batches/{batch_id}/supply")
    assert resp.status_code == 200
    body = resp.json()
    assert body["supply_status"] == "no_checks_yet"
    assert body["available"] == []
    assert len(body["pending"]) == 5

    # First check must base on seen_version 0.
    resp = client.post(f"/api/batches/{batch_id}/checks", json={
        "sample_id": 2, "low_c": "0.20", "high_c": "0.30", "seen_version": 0,
    })
    assert resp.status_code == 201
    assert resp.json()["version"] == 1

    resp = client.get(f"/api/batches/{batch_id}/supply")
    assert resp.status_code == 200
    body = resp.json()
    assert body["version"] == 1
    assert body["passing_segments"] == [[1, 2], [1, 3], [1, 4]]
    # Sample 2 has one value across all passing segments; head and tail are
    # never inside a segment so their 0.1 C value is constant too.
    assert {
        (item["sample_id"], item["temperature_c"]) for item in body["available"]
    } == {(1, 1.0), (2, 0.25), (5, 5.0)}
    pending_ids = {item["sample_id"] for item in body["pending"]}
    assert pending_ids == {3, 4}


def test_check_conflict_stops_whole_batch(client):
    batch_id = _unique_batch("C")
    client.post("/api/batches", json={
        "batch_id": batch_id,
        "probe_id": "probe-7",
        "records": [
            {"sample_id": 1, "temp_code": 10},
            {"sample_id": 2, "temp_code": 25},
            {"sample_id": 3, "temp_code": 30},
        ],
    })
    resp = client.post(f"/api/batches/{batch_id}/checks", json={
        "sample_id": 2, "low_c": "5.00", "high_c": "6.00", "seen_version": 0,
    })
    assert resp.status_code == 201
    resp = client.get(f"/api/batches/{batch_id}/supply")
    assert resp.status_code == 409
    detail = resp.json()["detail"]
    assert detail["error"] == "check_conflict"
    assert {item["sample_id"] for item in detail["pending"]} == {1, 2, 3}


def test_stale_check_is_rejected_and_keeps_old_version(client):
    batch_id = _unique_batch("S")
    client.post("/api/batches", json={
        "batch_id": batch_id,
        "probe_id": "probe-7",
        "records": [
            {"sample_id": 1, "temp_code": 10},
            {"sample_id": 2, "temp_code": 20},
            {"sample_id": 3, "temp_code": 30},
        ],
    })
    first = client.post(f"/api/batches/{batch_id}/checks", json={
        "sample_id": 2, "low_c": "0.15", "high_c": "0.25", "seen_version": 0,
    })
    assert first.status_code == 201
    stale = client.post(f"/api/batches/{batch_id}/checks", json={
        "sample_id": 2, "low_c": "0.10", "high_c": "0.20", "seen_version": 0,
    })
    assert stale.status_code == 409
    assert stale.json()["detail"]["error"] == "stale_version"

    # Version unchanged, original check still in force.
    meta = client.get(f"/api/batches/{batch_id}").json()
    assert meta["version"] == 1
    supply = client.get(f"/api/batches/{batch_id}/supply").json()
    assert supply["version"] == 1


def test_version_diff_add_change_withdraw(client):
    batch_id = _unique_batch("D")
    client.post("/api/batches", json={
        "batch_id": batch_id,
        "probe_id": "probe-7",
        "records": [
            {"sample_id": 1, "temp_code": 10},
            {"sample_id": 2, "temp_code": 25},
            {"sample_id": 3, "temp_code": 30},
        ],
    })
    # v1: only segment (1,2) passes; sample 2 = 0.25 C, head/tail = 1.0/3.0.
    client.post(f"/api/batches/{batch_id}/checks", json={
        "sample_id": 2, "low_c": "0.20", "high_c": "0.30", "seen_version": 0,
    })
    diff = client.get(
        f"/api/batches/{batch_id}/supply", params={"since_version": 0}
    ).json()
    assert {item["sample_id"] for item in diff["added"]} == {1, 2, 3}
    assert diff["changed"] == []
    assert diff["withdrawn"] == []

    # v2: tighten the interval around sample 2 so no segment passes -> all
    # previously supplied samples are withdrawn.
    client.post(f"/api/batches/{batch_id}/checks", json={
        "sample_id": 2, "low_c": "9.00", "high_c": "9.50", "seen_version": 1,
    })
    conflict = client.get(
        f"/api/batches/{batch_id}/supply", params={"since_version": 1}
    )
    assert conflict.status_code == 409
    assert conflict.json()["detail"]["error"] == "check_conflict"

    # v3: correct back, supply resumes. Diff against v1 is empty because v3
    # restores exactly v1's supplied values; diff against stopped v2 shows
    # every sample as newly added.
    client.post(f"/api/batches/{batch_id}/checks", json={
        "sample_id": 2, "low_c": "0.20", "high_c": "0.30", "seen_version": 2,
    })
    diff = client.get(
        f"/api/batches/{batch_id}/supply", params={"since_version": 1}
    ).json()
    assert diff["version"] == 3
    assert diff["added"] == []
    assert diff["changed"] == []
    assert diff["withdrawn"] == []

    diff = client.get(
        f"/api/batches/{batch_id}/supply", params={"since_version": 2}
    ).json()
    assert {item["sample_id"] for item in diff["added"]} == {1, 2, 3}
    assert diff["withdrawn"] == []


def test_changed_value_diff(client):
    batch_id = _unique_batch("V")
    # 4 records: valid segments (1,2),(1,3),(2,3). Sample at idx 1 (id 2) is
    # inside some, outside others, so its value depends on which pass.
    client.post("/api/batches", json={
        "batch_id": batch_id,
        "probe_id": "probe-7",
        "records": [
            {"sample_id": 1, "temp_code": 10},
            {"sample_id": 2, "temp_code": 25},
            {"sample_id": 3, "temp_code": 25},
            {"sample_id": 4, "temp_code": 40},
        ],
    })
    # v1: only (1,2) and (1,3) can satisfy a check on sample 2 (0.25 C);
    # sample 3 is inside (1,3) -> 0.25, outside (1,2) -> 2.5: pending.
    client.post(f"/api/batches/{batch_id}/checks", json={
        "sample_id": 2, "low_c": "0.20", "high_c": "0.30", "seen_version": 0,
    })
    v1 = client.get(f"/api/batches/{batch_id}/supply").json()
    assert {item["sample_id"] for item in v1["available"]} == {1, 2, 4}

    # v2: also check sample 3 at 0.25 C -> only segment (1,3) still passes;
    # sample 2 remains 0.25, sample 3 becomes available (added).
    client.post(f"/api/batches/{batch_id}/checks", json={
        "sample_id": 3, "low_c": "0.20", "high_c": "0.30", "seen_version": 1,
    })
    diff = client.get(
        f"/api/batches/{batch_id}/supply", params={"since_version": 1}
    ).json()
    assert [item["sample_id"] for item in diff["added"]] == [3]
    assert diff["changed"] == []
    assert diff["withdrawn"] == []


def test_write_failure_rolls_back_and_keeps_old_version(client, monkeypatch):
    batch_id = _unique_batch("W")
    client.post("/api/batches", json={
        "batch_id": batch_id,
        "probe_id": "probe-7",
        "records": [
            {"sample_id": 1, "temp_code": 10},
            {"sample_id": 2, "temp_code": 20},
            {"sample_id": 3, "temp_code": 30},
        ],
    })
    client.post(f"/api/batches/{batch_id}/checks", json={
        "sample_id": 2, "low_c": "0.15", "high_c": "0.25", "seen_version": 0,
    })

    def boom(*args, **kwargs):
        raise RuntimeError("disk full")

    monkeypatch.setattr(db, "insert_check", boom)
    resp = client.post(f"/api/batches/{batch_id}/checks", json={
        "sample_id": 2, "low_c": "0.10", "high_c": "0.20", "seen_version": 1,
    })
    assert resp.status_code == 500
    assert resp.json()["detail"]["error"] == "write_failed"
    monkeypatch.undo()

    # Old check version and supply are untouched.
    meta = client.get(f"/api/batches/{batch_id}").json()
    assert meta["version"] == 1
    supply = client.get(f"/api/batches/{batch_id}/supply").json()
    assert supply["version"] == 1


def test_value_correction_produces_changed_diff(client):
    batch_id = _unique_batch("X")
    # 5 records; sample 2 (idx 1) can only be inside segments starting at 1.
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
    # v1: segments (1,2),(1,3),(1,4) pass; sample 2 inside all -> 0.25 C.
    client.post(f"/api/batches/{batch_id}/checks", json={
        "sample_id": 2, "low_c": "0.20", "high_c": "0.30", "seen_version": 0,
    })
    v1 = client.get(f"/api/batches/{batch_id}/supply").json()
    sample2_v1 = next(
        item for item in v1["available"] if item["sample_id"] == 2
    )
    assert sample2_v1["temperature_c"] == 0.25

    # v2: correct the field interval to the 0.1 C reading (2.5 C). Segments
    # where sample 2 is inside now fail; the only passing segments start at 2,
    # so sample 2 stays available but its value changes 0.25 -> 2.5.
    client.post(f"/api/batches/{batch_id}/checks", json={
        "sample_id": 2, "low_c": "2.40", "high_c": "2.60", "seen_version": 1,
    })
    diff = client.get(
        f"/api/batches/{batch_id}/supply", params={"since_version": 1}
    ).json()
    assert diff["version"] == 2
    assert diff["changed"] == [{
        "sample_id": 2,
        "previous_temperature_c": 0.25,
        "temperature_c": 2.5,
    }]
    # Head and tail keep their constant 0.1 C values: no other change.
    assert diff["added"] == []
    assert diff["withdrawn"] == []


def test_validation_errors(client):
    batch_id = _unique_batch("E")
    # Duplicate sample ids.
    resp = client.post("/api/batches", json={
        "batch_id": batch_id,
        "probe_id": "probe-7",
        "records": [
            {"sample_id": 1, "temp_code": 10},
            {"sample_id": 1, "temp_code": 11},
        ],
    })
    assert resp.status_code == 422

    # Over 200 records.
    resp = client.post("/api/batches", json={
        "batch_id": _unique_batch("E2"),
        "probe_id": "probe-7",
        "records": [
            {"sample_id": i, "temp_code": i} for i in range(201)
        ],
    })
    assert resp.status_code == 422

    # Reusing a batch id.
    resp = client.post("/api/batches", json={
        "batch_id": batch_id,
        "probe_id": "probe-7",
        "records": [{"sample_id": 1, "temp_code": 10}],
    })
    # First attempt failed on duplicate ids before insert, so id is still free:
    # create it properly now, then the second call must conflict.
    if resp.status_code != 409:
        client.post("/api/batches", json={
            "batch_id": batch_id,
            "probe_id": "probe-7",
            "records": [{"sample_id": 1, "temp_code": 10}],
        })
        resp = client.post("/api/batches", json={
            "batch_id": batch_id,
            "probe_id": "probe-7",
            "records": [{"sample_id": 1, "temp_code": 10}],
        })
    assert resp.status_code == 409

    # Unknown sample in a check.
    resp = client.post(f"/api/batches/{batch_id}/checks", json={
        "sample_id": 999, "low_c": "0.1", "high_c": "0.2", "seen_version": 0,
    })
    assert resp.status_code == 404

    # Inverted interval.
    resp = client.post(f"/api/batches/{batch_id}/checks", json={
        "sample_id": 1, "low_c": "0.9", "high_c": "0.1", "seen_version": 0,
    })
    assert resp.status_code == 422

    # Unknown version in diff query.
    resp = client.get(
        f"/api/batches/{batch_id}/supply", params={"since_version": 99}
    )
    assert resp.status_code == 409
