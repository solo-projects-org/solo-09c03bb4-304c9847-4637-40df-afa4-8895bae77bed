from decimal import Decimal

from app.services import (
    Check,
    candidate_segments,
    converted_centi,
    diff_snapshots,
    evaluate_batch,
    parse_decimal_interval,
    SnapshotEntry,
)


def test_candidate_segments_are_strictly_internal():
    assert list(candidate_segments(2)) == []
    assert list(candidate_segments(3)) == [(1, 2)]
    assert list(candidate_segments(5)) == [
        (1, 2), (1, 3), (1, 4),
        (2, 3), (2, 4),
        (3, 4),
    ]
    for start, end in candidate_segments(10):
        assert start >= 1 and end <= 9 and start < end


def test_conversion_scales():
    assert converted_centi(25, inside_segment=True) == 25
    assert converted_centi(25, inside_segment=False) == 250
    assert converted_centi(-3, inside_segment=True) == -3


def _check(cid, version, sample_id, low, high):
    return Check(cid, version, sample_id, Decimal(low), Decimal(high))


def test_consistent_value_is_supplied_inconsistent_is_pending():
    # 5 samples: 1..5, temp codes chosen so sample 2 reads 0.25 inside and
    # 2.5 outside; sample 4 (never inside any valid segment) stays at 0.1.
    records = [(1, 10), (2, 25), (3, 30), (4, 40), (5, 50)]
    checks = [_check(1, 1, 2, "0.20", "0.30")]
    entries, passing = evaluate_batch(records, checks)

    # Only segments containing index of sample 2 (idx 1) can pass:
    # segments starting at 1: (1,2),(1,3),(1,4).
    assert passing == [(1, 2), (1, 3), (1, 4)]

    by_sample = {e.sample_id: e for e in entries}
    # Sample 2 is inside every passing segment -> constant 0.25 C.
    assert by_sample[2].status == "available"
    assert by_sample[2].temperature_c == 0.25
    # Head (sample 1) and tail (sample 5) are never inside any segment, so
    # their 0.1 C conversion is constant across all passing segments.
    assert by_sample[1].status == "available"
    assert by_sample[1].temperature_c == 1.0
    assert by_sample[5].status == "available"
    assert by_sample[5].temperature_c == 5.0
    # Sample 3 / 4 sit inside some passing segments but outside others:
    # their converted values differ -> pending.
    for sid in (3, 4):
        assert by_sample[sid].status == "pending"
        assert by_sample[sid].temperature_c is None


def test_all_segments_passing_are_consistent_for_head_tail():
    records = [(1, 10), (2, 20), (3, 30)]
    entries, passing = evaluate_batch(records, [])
    assert passing == [(1, 2)]
    by_sample = {e.sample_id: e for e in entries}
    # No checks: every candidate passes vacuously; head and tail have one
    # constant value each (only the 0.1 resolution ever applies to them).
    assert by_sample[1].temperature_c == 1.0
    assert by_sample[3].temperature_c == 3.0
    # The middle record is inside the only candidate -> 0.01 C scale.
    assert by_sample[2].temperature_c == 0.2


def test_no_passing_segment_marks_everything_pending():
    records = [(1, 10), (2, 25), (3, 30)]
    # Sample 2 can only ever be inside segment (1,2): value 0.25 C.
    checks = [_check(1, 1, 2, "5.00", "6.00")]
    entries, passing = evaluate_batch(records, checks)
    assert passing == []
    assert all(e.status == "pending" and e.reason == "no_segment_passed"
               for e in entries)


def test_correction_replaces_previous_check_for_same_sample():
    records = [(1, 10), (2, 25), (3, 30)]
    entries1, passing1 = evaluate_batch(
        records, [_check(1, 1, 2, "0.20", "0.30")]
    )
    assert passing1 == [(1, 2)]
    # Newer check at version 2 supersedes version 1; old interval no longer
    # constrains anything.
    entries2, passing2 = evaluate_batch(
        records,
        [_check(1, 1, 2, "0.20", "0.30"),
         _check(2, 2, 2, "2.00", "3.00")],
    )
    assert passing2 == []  # 0.25 can never read 2.x in the only segment
    assert all(e.status == "pending" for e in entries2)


def test_diff_added_changed_withdrawn():
    prev = {
        1: SnapshotEntry(1, 10, "available", 1.0, ""),
        2: SnapshotEntry(2, 20, "available", 2.0, ""),
        3: SnapshotEntry(3, 30, "available", 3.0, ""),
    }
    cur = {
        # 1 unchanged
        1: SnapshotEntry(1, 10, "available", 1.0, ""),
        # 2 changed
        2: SnapshotEntry(2, 20, "available", 2.5, ""),
        # 3 withdrawn
        3: SnapshotEntry(3, 30, "pending", None, "no_segment_passed"),
        # 4 newly available
        4: SnapshotEntry(4, 40, "available", 4.0, ""),
    }
    added, changed, withdrawn = diff_snapshots(prev, cur)
    assert added == [{"sample_id": 4, "temperature_c": 4.0}]
    assert changed == [{
        "sample_id": 2,
        "previous_temperature_c": 2.0,
        "temperature_c": 2.5,
    }]
    assert withdrawn == [{
        "sample_id": 3,
        "previous_temperature_c": 3.0,
        "reason": "no_segment_passed",
    }]


def test_interval_parsing():
    assert parse_decimal_interval("0.1", "0.2") == (Decimal("0.1"), Decimal("0.2"))
    assert parse_decimal_interval(1, 1) == (Decimal("1"), Decimal("1"))  # closed
    try:
        parse_decimal_interval("0.3", "0.2")
    except ValueError:
        pass
    else:  # pragma: no cover
        raise AssertionError("expected ValueError")
