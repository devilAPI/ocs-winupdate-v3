#!/usr/bin/env python3
"""Independent verification of the collector's scenario outputs.

Recomputes EVENT_ID for every emitted row with the Python reference
implementation from the fix contract (case-sensitive occurrence counting in
row order) and checks the report-level invariants. This is deliberately
non-circular: it never uses the collector's own functions.

Usage: python3 verify_outputs.py [out-dir]
Out-dir defaults to the "out" directory next to this script; pass the same
-OutDir given to test_script.ps1.
"""
import base64
import hashlib
import json
import re
import sys
from pathlib import Path

OUT = Path(sys.argv[1]) if len(sys.argv) > 1 else Path(__file__).resolve().parent / "out"
UUID_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")
HEX64_RE = re.compile(r"^[0-9a-f]{64}$")
REQUIRED_KEYS = {
    "KB", "TITLE", "DATE", "OPERATION", "STATUS", "RESULT_CODE", "SUPPORT_URL",
    "DESCRIPTION", "SOURCE", "LAST_SEARCH", "LAST_INSTALL", "PENDING_REBOOT",
    "SERVICE_STATE", "ERROR", "REPORT_ID", "REPORT_ROWS", "EVENT_ID",
}


def event_base(row):
    return '.'.join(base64.b64encode(str(row.get(k) or '').encode('utf-8')).decode('ascii')
                    for k in ('SOURCE', 'KB', 'DATE', 'OPERATION', 'TITLE'))


def event_id(base, occurrence):
    return hashlib.sha256(f'{base}.{occurrence}'.encode('ascii')).hexdigest()


def verify_file(path):
    failures = []
    rows = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(rows, list):
        return [f"{path.name}: root is not a JSON array"]
    if not rows:
        return [f"{path.name}: empty report"]

    report_id = rows[0].get("REPORT_ID")
    if not (isinstance(report_id, str) and UUID_RE.match(report_id)):
        failures.append(f"{path.name}: REPORT_ID not a lowercase UUID: {report_id!r}")

    occurrences = {}  # case-sensitive, like the Python reference dict
    seen_ids = set()
    for i, row in enumerate(rows):
        keys = set(row.keys())
        if keys != REQUIRED_KEYS:
            failures.append(f"{path.name}: row {i} keys differ: missing={REQUIRED_KEYS - keys} extra={keys - REQUIRED_KEYS}")
        if row.get("REPORT_ID") != report_id:
            failures.append(f"{path.name}: row {i} REPORT_ID differs")
        if row.get("REPORT_ROWS") != str(len(rows)):
            failures.append(f"{path.name}: row {i} REPORT_ROWS={row.get('REPORT_ROWS')!r} expected {len(rows)}")
        base = event_base(row)
        n = occurrences.get(base, 0) + 1
        occurrences[base] = n
        expected = event_id(base, n)
        if row.get("EVENT_ID") != expected:
            failures.append(f"{path.name}: row {i} EVENT_ID mismatch: got {row.get('EVENT_ID')!r} expected {expected!r}")
        if not (isinstance(row.get("EVENT_ID"), str) and HEX64_RE.match(row["EVENT_ID"])):
            failures.append(f"{path.name}: row {i} EVENT_ID not 64 lowercase hex")
        if row["EVENT_ID"] in seen_ids:
            failures.append(f"{path.name}: row {i} duplicate EVENT_ID {row['EVENT_ID']}")
        seen_ids.add(row["EVENT_ID"])
    return failures


def main():
    all_failures = []
    files = sorted(OUT.glob("*.json"))
    if not files:
        print("no scenario outputs found")
        return 1
    for f in files:
        failures = verify_file(f)
        rows = json.loads(f.read_text(encoding="utf-8"))
        status = "OK " if not failures else "FAIL"
        print(f"{status} {f.name}: {len(rows)} rows, {len(failures)} problems")
        all_failures.extend(failures)
    for f in all_failures:
        print("  " + f)
    print(f"\n{len(files)} files verified, {len(all_failures)} failures")
    return 1 if all_failures else 0


if __name__ == "__main__":
    sys.exit(main())
