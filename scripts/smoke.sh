#!/usr/bin/env bash
# End-to-end smoke test against a running instance.
# Usage: BASE=http://localhost:8000 bash scripts/smoke.sh
set -euo pipefail

BASE="${BASE:-http://localhost:8000}"
BID="smoke-$(date +%s)"
j() { python3 -m json.tool; }

echo "== create batch $BID (records intentionally unsorted) =="
curl -sS -X POST "$BASE/api/batches" -H 'Content-Type: application/json' -d "{
  \"batch_id\":\"$BID\",\"probe_id\":\"probe-7\",
  \"records\":[
    {\"sample_id\":5,\"temp_code\":50},
    {\"sample_id\":1,\"temp_code\":10},
    {\"sample_id\":3,\"temp_code\":30},
    {\"sample_id\":2,\"temp_code\":25},
    {\"sample_id\":4,\"temp_code\":40}
  ]}" | j

echo "== supply before any check (nothing can be released yet) =="
curl -sS "$BASE/api/batches/$BID/supply" | j

echo "== check #1: sample 2 field-measured interval 0.20..0.30 C, seen_version 0 =="
curl -sS -X POST "$BASE/api/batches/$BID/checks" -H 'Content-Type: application/json' \
  -d '{"sample_id":2,"low_c":"0.20","high_c":"0.30","seen_version":0}' | j

echo "== full supply at version 1 =="
curl -sS "$BASE/api/batches/$BID/supply" | j

echo "== stale check (seen_version 0 while current is 1) -> 409 =="
curl -sS -o /dev/null -w 'HTTP %{http_code}\n' -X POST "$BASE/api/batches/$BID/checks" \
  -H 'Content-Type: application/json' \
  -d '{"sample_id":3,"low_c":"0.10","high_c":"0.50","seen_version":0}'

echo "== check #2: add interval for sample 3, based on seen_version 1 =="
curl -sS -X POST "$BASE/api/batches/$BID/checks" -H 'Content-Type: application/json' \
  -d '{"sample_id":3,"low_c":"0.25","high_c":"0.35","seen_version":1}' | j

echo "== diff from version 1 to current: added / changed / withdrawn =="
curl -sS "$BASE/api/batches/$BID/supply?since_version=1" | j

echo "== check #3: impossible interval -> whole batch stops with conflict =="
curl -sS -X POST "$BASE/api/batches/$BID/checks" -H 'Content-Type: application/json' \
  -d '{"sample_id":2,"low_c":"9.00","high_c":"9.50","seen_version":2}' | j
curl -sS -o /dev/null -w 'supply now returns HTTP %{http_code} (check_conflict)\n' \
  "$BASE/api/batches/$BID/supply"
