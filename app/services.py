"""Core domain logic: candidate trial segments, check evaluation, snapshots and diffs.

Background
----------
A probe batch was logged without the positions where the probe switched between
the old and new firmware. Records in the (unknown) middle stretch were produced
by the new firmware and use a 0.01 C resolution; the remaining records
(including head and tail) use the legacy 0.1 C resolution.

Because the switch positions are unknown, every *strictly internal, contiguous,
non-empty* stretch of the sorted records is a candidate trial segment. Quality
inspectors submit, per sample, the Celsius interval measured on site together
with the check version they based their input on. A candidate passes when every
submitted check is satisfied when evaluated with that candidate's resolutions.
A record can only be supplied downstream when every passing candidate converts
it to the same temperature; otherwise it is pending. With no passing candidate
the whole batch is stopped (check conflict).

All temperature arithmetic uses integer hundredths of a degree (centi-degree)
internally so floating point never affects interval comparisons.
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal, localcontext
from typing import Iterable, Optional

SCALE_HIGH = 1  # 0.01 C per code, inside the trial segment
SCALE_LOW = 10  # 0.1 C per code, outside the trial segment


class DomainError(ValueError):
    """Raised for invalid domain input."""


@dataclass(frozen=True)
class Check:
    """One inspector input for a single sample at a check version."""

    check_id: int
    version: int
    sample_id: int
    low_c: Decimal
    high_c: Decimal


@dataclass(frozen=True)
class SnapshotEntry:
    sample_id: int
    temp_code: int
    status: str  # "available" | "pending"
    temperature_c: Optional[float]
    reason: str


def candidate_segments(n: int) -> Iterable[tuple[int, int]]:
    """Yield every candidate trial segment as half-open [start, end).

    A segment must be contiguous, non-empty and strictly middle: it may not
    include the first or the last record of the sorted batch.
    """
    if n < 3:
        return
    for start in range(1, n):
        for end in range(start + 1, n):
            yield start, end


def converted_centi(temp_code: int, inside_segment: bool) -> int:
    """Convert an integer temperature code to hundredths of a degree."""
    return temp_code * (SCALE_HIGH if inside_segment else SCALE_LOW)


def segment_passes(
    n: int,
    start: int,
    end: int,
    sample_index: dict[int, int],
    records: list[tuple[int, int]],
    checks: list[Check],
) -> bool:
    """A segment passes only if every check's converted value lies in its interval."""
    for check in checks:
        idx = sample_index.get(check.sample_id)
        if idx is None:
            return False
        temp_code = records[idx][1]
        inside = start <= idx < end
        value = Decimal(converted_centi(temp_code, inside)) / Decimal(100)
        if not (check.low_c <= value <= check.high_c):
            return False
    return True


def _latest_checks(checks: list[Check]) -> dict[int, Check]:
    """Keep only the newest check per sample (highest check version wins)."""
    latest: dict[int, Check] = {}
    for check in sorted(checks, key=lambda c: c.check_id):
        latest[check.sample_id] = check
    return latest


def evaluate_batch(
    records: list[tuple[int, int]],
    checks: list[Check],
) -> tuple[list[SnapshotEntry], list[tuple[int, int]]]:
    """Evaluate a batch at one check version.

    Returns the per-sample snapshot and the list of passing segments
    [(start, end), ...]. When no check exists yet, every candidate passes
    vacuously; callers decide how to present that state.
    """
    n = len(records)
    sample_index = {sample_id: idx for idx, (sample_id, _) in enumerate(records)}
    active_checks = list(_latest_checks(checks).values())

    passing = [
        (start, end)
        for start, end in candidate_segments(n)
        if segment_passes(n, start, end, sample_index, records, active_checks)
    ]

    entries: list[SnapshotEntry] = []
    for idx, (sample_id, temp_code) in enumerate(records):
        values = {
            converted_centi(temp_code, inside_segment=start <= idx < end)
            for start, end in passing
        }
        if len(passing) == 0:
            status, reason, temperature = (
                "pending",
                "no_segment_passed",
                None,
            )
        elif len(values) == 1:
            centi = next(iter(values))
            status, reason, temperature = (
                "available",
                "consistent_across_passing_segments",
                float(Decimal(centi) / Decimal(100)),
            )
        else:
            status, reason, temperature = "pending", "inconsistent_conversion", None
        entries.append(
            SnapshotEntry(sample_id, temp_code, status, temperature, reason)
        )
    return entries, passing


def parse_decimal_interval(low_c, high_c) -> tuple[Decimal, Decimal]:
    """Validate inspector interval input and return exact Decimals."""
    try:
        low = Decimal(str(low_c))
        high = Decimal(str(high_c))
    except Exception as exc:  # pragma: no cover - defensive
        raise DomainError("interval endpoints must be decimal numbers") from exc
    if not low.is_finite() or not high.is_finite():
        raise DomainError("interval endpoints must be finite numbers")
    if low > high:
        raise DomainError("low_c must not be greater than high_c")
    return low, high


def snapshot_map(entries: list[SnapshotEntry]) -> dict[int, SnapshotEntry]:
    return {entry.sample_id: entry for entry in entries}


def diff_snapshots(
    previous: dict[int, SnapshotEntry],
    current: dict[int, SnapshotEntry],
) -> tuple[list[dict], list[dict], list[dict]]:
    """Compute added / changed / withdrawn supply entries between two versions.

    Returned items are plain dicts with the exact keys of the API models.
    """
    added: list[dict] = []
    changed: list[dict] = []
    withdrawn: list[dict] = []

    for sample_id, cur in current.items():
        prev = previous.get(sample_id)
        if cur.status != "available":
            if prev is not None and prev.status == "available":
                withdrawn.append(
                    {
                        "sample_id": sample_id,
                        "previous_temperature_c": prev.temperature_c,
                        "reason": cur.reason,
                    }
                )
            continue
        if prev is None or prev.status != "available":
            added.append(
                {"sample_id": sample_id, "temperature_c": cur.temperature_c}
            )
        elif prev.temperature_c != cur.temperature_c:
            changed.append(
                {
                    "sample_id": sample_id,
                    "previous_temperature_c": prev.temperature_c,
                    "temperature_c": cur.temperature_c,
                }
            )

    for sample_id, prev in previous.items():
        if sample_id not in current and prev.status == "available":
            withdrawn.append(
                {
                    "sample_id": sample_id,
                    "previous_temperature_c": prev.temperature_c,
                    "reason": "sample_removed",
                }
            )

    return added, changed, withdrawn


def decimal_to_str(value: Decimal) -> str:
    """Stable textual form for interval storage."""
    with localcontext() as ctx:
        ctx.prec = 40
        return format(value.normalize(), "f")
