"""FastAPI entrypoint for the cold-probe intake / check / supply API."""

from __future__ import annotations

from contextlib import asynccontextmanager
from typing import Optional

from fastapi import Depends, FastAPI, HTTPException, Query, status
from sqlite3 import Connection

from . import db
from .models import (
    AddedItem,
    AvailableItem,
    BatchIn,
    ChangedItem,
    CheckIn,
    CheckResponse,
    PendingItem,
    SupplyResponse,
    WithdrawnItem,
    validate_interval,
)
from .services import diff_snapshots, evaluate_batch, snapshot_map


@asynccontextmanager
async def lifespan(app: FastAPI):
    db.init_db()
    yield


app = FastAPI(
    title="Cold Store Probe Intake API",
    version="1.0.0",
    description=(
        "Intake of raw probe records, firmware-resolution check workflow and "
        "versioned downstream supply."
    ),
    lifespan=lifespan,
)


def get_conn() -> Connection:
    conn = db.connect()
    try:
        yield conn
    finally:
        conn.close()


@app.get("/healthz")
def healthz():
    return {"status": "ok"}


@app.post("/api/batches", status_code=status.HTTP_201_CREATED)
def create_batch(payload: BatchIn, conn: Connection = Depends(get_conn)):
    if db.get_batch(conn, payload.batch_id) is not None:
        raise HTTPException(status_code=409, detail="batch_id already exists")

    sample_ids = [r.sample_id for r in payload.records]
    if len(set(sample_ids)) != len(sample_ids):
        raise HTTPException(status_code=422, detail="sample_id values must be unique")

    records = sorted(
        ((r.sample_id, r.temp_code) for r in payload.records),
        key=lambda item: item[0],
    )
    try:
        with db.transaction(conn):
            db.insert_batch(conn, payload.batch_id, payload.probe_id, records)
    except Exception as exc:  # pragma: no cover - defensive
        raise HTTPException(status_code=500, detail=f"write failed: {exc}") from exc

    return {
        "batch_id": payload.batch_id,
        "probe_id": payload.probe_id,
        "record_count": len(records),
        "records": [
            {"sample_id": sample_id, "temp_code": temp_code}
            for sample_id, temp_code in records
        ],
        "version": 0,
    }


@app.get("/api/batches")
def list_batches(conn: Connection = Depends(get_conn)):
    rows = db.list_batches(conn)
    return [
        {
            "batch_id": row["batch_id"],
            "probe_id": row["probe_id"],
            "created_at": row["created_at"],
            "record_count": row["record_count"],
            "version": row["version"],
        }
        for row in rows
    ]


@app.get("/api/batches/{batch_id}")
def get_batch(batch_id: str, conn: Connection = Depends(get_conn)):
    row = db.get_batch(conn, batch_id)
    if row is None:
        raise HTTPException(status_code=404, detail="batch not found")
    return {
        "batch_id": row["batch_id"],
        "probe_id": row["probe_id"],
        "created_at": row["created_at"],
        "version": db.current_version(conn, batch_id),
        "records": [
            {"sample_id": sample_id, "temp_code": temp_code}
            for sample_id, temp_code in db.get_records(conn, batch_id)
        ],
    }


@app.post("/api/batches/{batch_id}/checks", response_model=CheckResponse,
          status_code=status.HTTP_201_CREATED)
def add_check(batch_id: str, payload: CheckIn, conn: Connection = Depends(get_conn)):
    if db.get_batch(conn, batch_id) is None:
        raise HTTPException(status_code=404, detail="batch not found")
    if not db.sample_exists(conn, batch_id, payload.sample_id):
        raise HTTPException(status_code=404, detail="sample_id not found in batch")

    try:
        low, high = validate_interval(payload)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc

    try:
        with db.transaction(conn):
            current = db.current_version(conn, batch_id)
            if payload.seen_version != current:
                raise HTTPException(
                    status_code=409,
                    detail={
                        "error": "stale_version",
                        "seen_version": payload.seen_version,
                        "current_version": current,
                    },
                )
            new_version = current + 1
            check_id = db.insert_check(
                conn, batch_id, new_version, payload.sample_id, low, high
            )
    except HTTPException:
        raise
    except Exception as exc:
        # Transaction was rolled back: checks and supply keep the old version.
        raise HTTPException(
            status_code=500,
            detail={"error": "write_failed", "message": str(exc)},
        ) from exc

    return CheckResponse(
        batch_id=batch_id,
        version=new_version,
        check_id=check_id,
        sample_id=payload.sample_id,
        low_c=low,
        high_c=high,
    )


@app.get("/api/batches/{batch_id}/supply", response_model=SupplyResponse)
def get_supply(
    batch_id: str,
    since_version: Optional[int] = Query(
        default=None,
        ge=0,
        description="Last version the consumer already fetched; omitted for a full fetch.",
    ),
    conn: Connection = Depends(get_conn),
):
    if db.get_batch(conn, batch_id) is None:
        raise HTTPException(status_code=404, detail="batch not found")

    current = db.current_version(conn, batch_id)
    if since_version is not None and since_version > current:
        raise HTTPException(
            status_code=409,
            detail={
                "error": "unknown_version",
                "since_version": since_version,
                "current_version": current,
            },
        )

    records = db.get_records(conn, batch_id)
    checks = db.get_checks(conn, batch_id)

    if not checks:
        return SupplyResponse(
            batch_id=batch_id,
            version=0,
            supply_status="no_checks_yet",
            passing_segments=[],
            available=[],
            pending=[
                PendingItem(sample_id=sample_id, reason="no_checks_yet")
                for sample_id, _ in records
            ],
        )

    entries, passing = evaluate_batch(records, checks)

    if not passing:
        raise HTTPException(
            status_code=409,
            detail={
                "error": "check_conflict",
                "batch_id": batch_id,
                "version": current,
                "message": "no trial segment satisfies every check; batch supply stopped",
                "pending": [
                    {"sample_id": e.sample_id, "reason": e.reason} for e in entries
                ],
            },
        )

    available = [
        AvailableItem(sample_id=e.sample_id, temperature_c=e.temperature_c)
        for e in entries
        if e.status == "available"
    ]
    pending = [
        PendingItem(sample_id=e.sample_id, reason=e.reason)
        for e in entries
        if e.status == "pending"
    ]

    response = SupplyResponse(
        batch_id=batch_id,
        version=current,
        supply_status="ok",
        passing_segments=[list(segment) for segment in passing],
        available=available,
        pending=pending,
    )

    if since_version is not None:
        if since_version == 0:
            previous_map = {}
        else:
            previous_checks = db.get_checks(conn, batch_id, max_version=since_version)
            previous_entries, previous_passing = evaluate_batch(records, previous_checks)
            if not previous_passing:
                # Whole batch was stopped at that version; nothing was supplied.
                previous_map = {}
            else:
                previous_map = snapshot_map(previous_entries)
        current_map = snapshot_map(entries)
        added_dicts, changed_dicts, withdrawn_dicts = diff_snapshots(
            previous_map, current_map
        )
        response.since_version = since_version
        response.added = [AddedItem(**item) for item in added_dicts]
        response.changed = [ChangedItem(**item) for item in changed_dicts]
        response.withdrawn = [WithdrawnItem(**item) for item in withdrawn_dicts]

    return response
