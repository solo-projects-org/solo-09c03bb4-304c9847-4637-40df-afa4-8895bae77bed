from decimal import Decimal

from app.services import Check, evaluate_batch, plan_retest


def _check(cid, version, sample_id, low, high):
    return Check(cid, version, sample_id, Decimal(low), Decimal(high))


# 5 sorted records; head/tail are never inside a segment.
RECORDS = [(1, 10), (2, 25), (3, 30), (4, 40), (5, 50)]


def test_plan_picks_minimum_failing_set_and_a_passing_trial_segment():
    # Sample 2 interval is satisfiable (0.25 inside, 2.5 outside); sample 3
    # interval can never match either reading (0.30 / 3.0) -> its check must
    # be retested. Minimum retest set size is 1.
    checks = [
        _check(11, 1, 2, "0.20", "0.30"),
        _check(12, 2, 3, "9.00", "9.50"),
    ]
    plan = plan_retest(RECORDS, checks, frozenset({11}))

    assert plan.status == "feasible"
    assert [c.check_id for c in plan.retest_checks] == [12]
    segment = plan.trial_segment
    assert segment is not None
    start, end = segment
    assert 1 <= start < end <= 4

    # The returned segment must satisfy every check not in the retest set.
    surviving = [checks[0]]
    sample_index = {sid: idx for idx, (sid, _) in enumerate(RECORDS)}
    for check in surviving:
        idx = sample_index[check.sample_id]
        value = Decimal(RECORDS[idx][1] * (1 if start <= idx < end else 10)) / 100
        assert check.low_c <= value <= check.high_c


def test_plan_chooses_segment_with_fewest_failures():
    # 4 records: internal positions are idx 1 and 2. The check on sample 2 is
    # satisfiable (0.25 inside a segment, 2.5 outside); the check on sample 3
    # matches neither of its readings (0.30 / 3.0) and must be retested.
    # Every feasible segment therefore fails exactly one check.
    records = [(1, 10), (2, 25), (3, 30), (4, 40)]
    checks = [
        _check(21, 1, 2, "0.20", "0.30"),
        _check(22, 2, 3, "8.00", "8.50"),
    ]
    plan = plan_retest(records, checks, frozenset())
    assert plan.status == "feasible"
    assert [check.check_id for check in plan.retest_checks] == [22]

    # The surviving check really passes at the chosen segment.
    start, end = plan.trial_segment
    sample_index = {sid: idx for idx, (sid, _) in enumerate(records)}
    idx = sample_index[2]
    value = Decimal(records[idx][1] * (1 if start <= idx < end else 10)) / 100
    assert Decimal("0.20") <= value <= Decimal("0.30")


def test_frozen_impossible_check_makes_plan_infeasible():
    checks = [
        _check(31, 1, 2, "0.20", "0.30"),
        _check(32, 2, 3, "9.00", "9.50"),
    ]
    # The unsatisfiable check is pinned: no segment can ever pass it.
    plan = plan_retest(RECORDS, checks, frozenset({32}))
    assert plan.status == "no_segment_passed"
    assert plan.retest_checks == ()
    assert plan.trial_segment is None
    assert "frozen" in plan.reason


def test_all_checks_frozen_and_conflicting_reports_no_modifiable_check():
    checks = [_check(41, 1, 3, "9.00", "9.50")]
    plan = plan_retest(RECORDS, checks, frozenset({41}))
    assert plan.status == "all_checks_frozen"
    assert plan.retest_checks == ()
    assert plan.trial_segment is None


def test_plan_without_failures_needs_no_retest():
    # Only a satisfiable check on sample 2; some segments pass already.
    checks = [_check(51, 1, 2, "0.20", "0.30")]
    plan = plan_retest(RECORDS, checks, frozenset())
    assert plan.status == "feasible"
    assert plan.retest_checks == ()
    assert plan.trial_segment is not None
    entries, passing = evaluate_batch(RECORDS, checks)
    assert plan.trial_segment in passing
    assert all(entry.status == "available" or entry.reason for entry in entries)


def test_batch_below_three_records_has_no_segment():
    tiny = [(1, 10), (2, 20)]
    plan = plan_retest(tiny, [_check(61, 1, 1, "1.00", "1.00")], frozenset())
    assert plan.status == "no_segment_passed"
    assert "no internal trial segment" in plan.reason
