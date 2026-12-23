#!/usr/bin/env python3
"""Generate reference vectors for the collector.ps1 tests.

The Python reference implementation below is copied verbatim from the fix
contract; the PowerShell collector must match it exactly. Writes
vectors.json next to this script (or to the path given as argv[1]);
the output is deterministic, so the committed vectors.json can be
regenerated and diffed at any time. Consumed by test_functions.ps1.
"""
import base64
import hashlib
import itertools
import json
import string
import sys
from pathlib import Path

OUT = Path(sys.argv[1]) if len(sys.argv) > 1 else Path(__file__).resolve().parent / "vectors.json"


def event_base(row):
    return '.'.join(base64.b64encode(str(row.get(k) or '').encode('utf-8')).decode('ascii')
                    for k in ('source', 'kb', 'date', 'operation', 'title'))


def event_id(base, occurrence):
    return hashlib.sha256(f'{base}.{occurrence}'.encode('ascii')).hexdigest()


def find_case_pair():
    """Two distinct ASCII strings whose base64 encodings differ ONLY in
    letter case. Used to prove the collector counts occurrences with a
    case-sensitive dictionary (a case-insensitive one would merge them)."""
    chars = string.ascii_letters + string.digits
    for tup in itertools.product(chars, repeat=3):
        s1 = ''.join(tup)
        b1 = base64.b64encode(s1.encode('ascii')).decode('ascii')
        swapped = b1.swapcase()
        if swapped == b1:
            continue
        try:
            raw = base64.b64decode(swapped, validate=True)
        except Exception:
            continue
        if any(c > 0x7F for c in raw):
            continue
        s2 = raw.decode('ascii')
        if s2 == s1:
            continue
        # canonical re-encode must reproduce the swapped string
        if base64.b64encode(s2.encode('ascii')).decode('ascii') != swapped:
            continue
        return s1, s2, b1, swapped
    raise SystemExit("no case pair found")


def main():
    s1, s2, b1, b2 = find_case_pair()
    assert b1.lower() == b2.lower() and b1 != b2
    print(f"case pair: {s1!r} -> {b1!r}  vs  {s2!r} -> {b2!r}")

    rows = [
        {"source": "history", "kb": "KB5034122", "date": "2024-01-10T10:00:00.000Z",
         "operation": "Installation",
         "title": "2024-01 Cumulative Update for Windows 11 (KB5034122)"},
        {"source": "history", "kb": "KB2267602", "date": "2024-01-10T09:00:00.000Z",
         "operation": "Installation",
         "title": "Definitionsupdate für Windows Defender Antivirus (KB2267602)"},
        {"source": "history", "kb": "", "date": "", "operation": "Other",
         "title": "Update 😀 emoji surrogate pair"},
        {"source": "hotfix", "kb": None, "date": None, "operation": None, "title": None},
        {"source": "none", "kb": "", "date": "", "operation": "", "title": ""},
        {"source": "history", "kb": "KB1", "date": "d", "operation": "o",
         "title": "quote\" and\nnewline and back\\slash"},
        {"source": "history", "kb": "KB1", "date": "d", "operation": "o", "title": s1},
        {"source": "history", "kb": "KB1", "date": "d", "operation": "o", "title": s2},
    ]

    vectors = []
    for r in rows:
        base = event_base(r)
        vectors.append({
            "row": r,
            "base": base,
            "ids": [event_id(base, o) for o in (1, 2, 3)],
        })

    # sanity: the case pair bases differ only in case
    assert vectors[6]["base"].lower() == vectors[7]["base"].lower()
    assert vectors[6]["base"] != vectors[7]["base"]
    # and their occurrence-1 ids differ (case-sensitive counting)
    assert vectors[6]["ids"][0] != vectors[7]["ids"][0]

    kb_vectors = [
        # title, support_url, expected kb
        ["2024-01 Cumulative Update for Windows 11 (KB5034122)", "", "KB5034122"],
        ["Security Update kb1234567 (lowercase)", "", "kb1234567"],  # legacy keeps case
        ["Update KB12345 five digits", "", "KB12345"],
        ["Update KB123 only three", "", ""],
        ["Driver Update", "http://support.microsoft.com/kb/2919355", "KB2919355"],
        ["Driver Update", "https://support.microsoft.com/help/4034122/windows-10-update", "KB4034122"],
        ["Driver Update", "http://go.microsoft.com/fwlink/?kbid=1234567", "KB1234567"],
        ["No KB here", "", ""],
        ["KB12345678 eight digits", "", "KB1234567"],  # legacy 7-digit prefix (stability lock)
        ["Update (KB1234567) and (KB7654321)", "", "KB1234567"],  # first match wins
        ["", "", ""],
        ["Update KB 2024 rollout", "", ""],  # space after KB: no false positive
        ["CVE-2024-1234 fix", "", ""],
        ["(KB2267602) Defender", "http://support.microsoft.com/kb/9999999", "KB2267602"],
        ["Mixed Case Kb1234567 Title", "", "Kb1234567"],  # legacy capture, original case
    ]

    with open(OUT, "w", encoding="utf-8") as f:
        json.dump({"event_vectors": vectors, "kb_vectors": kb_vectors,
                   "case_pair": [s1, s2]}, f, ensure_ascii=False, indent=1)
    print(f"wrote {OUT}: {len(vectors)} event vectors, {len(kb_vectors)} kb vectors")


if __name__ == "__main__":
    main()
