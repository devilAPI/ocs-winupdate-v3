#!/usr/bin/env python3
"""Reference implementation for the collector/backend EVENT_ID contract."""

import base64
import hashlib
import json
import sys
from collections import defaultdict

FIELDS = ("source", "kb", "date", "operation", "title")


def event_base(row):
    return ".".join(
        base64.b64encode(str(row.get(field) or "").encode("utf-8")).decode("ascii")
        for field in FIELDS
    )


def event_id(base, occurrence):
    return hashlib.sha256(f"{base}.{occurrence}".encode("ascii")).hexdigest()


def assign_event_ids(rows):
    occurrences = defaultdict(int)
    result = []
    for row in rows:
        base = event_base(row)
        occurrences[base] += 1
        result.append(event_id(base, occurrences[base]))
    return result


def main():
    rows = json.load(open(sys.argv[1], encoding="utf-8"))
    json.dump(assign_event_ids(rows), sys.stdout, indent=2)
    sys.stdout.write("\n")


if __name__ == "__main__":
    main()
