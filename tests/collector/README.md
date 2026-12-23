# Collector tests

Tests for `winupdate/backend/winupdate/collector.ps1` (the WinUpd template-section
collector). They run the **real shipped collector** — function-level tests extract
its functions via the PowerShell AST, full-script tests dot-source the script
itself — so no test copy can drift from the implementation.

## Requirements

- **PowerShell 7 (`pwsh`)** — required by this harness for `System.Text.Json`
  (exact string-preserving JSON parsing). It runs on Linux, macOS and Windows.
  The collector itself targets Windows PowerShell 5.1 and is also verified on
  the real Windows 11 test machine; the mock harness is not a 5.1 compatibility
  test.
- **Python 3** — only for regenerating the reference vectors and for the
  independent output verification (see below). The pwsh tests alone need no Python.
- **No Windows machine needed**: all COM and registry probes are mocked (see below).

## Commands

Run from the repository root:

```sh
# 1. Function-level tests (KB extraction, EVENT_ID parity with the Python
#    reference vectors, history paging/bounds, report metadata). Exit 0 = pass.
pwsh -File tests/collector/test_functions.ps1

# 2. Full-script tests: the collector runs end to end against mocked probes;
#    scenario reports are written as JSON to the -OutDir directory
#    (default: tests/collector/out/, which is git-ignored).
pwsh -File tests/collector/test_script.ps1 -OutDir /tmp/collector-out

# 3. Independent Python verification of the scenario outputs from step 2
#    (pass the same directory).
python3 tests/collector/verify_outputs.py /tmp/collector-out

# Optional: regenerate vectors.json (deterministic; diff stays empty).
python3 tests/collector/gen_vectors.py
```

All three steps exit non-zero on any failure and print `FAIL:` lines naming the
failed checks.

## Files

| File | Purpose |
| ---- | ------- |
| `test_functions.ps1` | Function-level tests against the collector's real functions (AST-extracted) and `vectors.json`. |
| `test_script.ps1` | Full-script scenario tests (S1–S10) with mocked Windows probes; writes `*.json` reports plus a profiling `profile.jsonl` to `-OutDir`. |
| `helpers.ps1` | Shared helpers: exact JSON parsing (`ConvertFrom-JsonExact`), `Check`, `Test-Summary`. Dot-sourced by `test_script.ps1`. |
| `gen_vectors.py` | Generates `vectors.json`: Python reference EVENT_ID/KB vectors from the fix contract. Deterministic. |
| `vectors.json` | Committed reference vectors consumed by `test_functions.ps1`. |
| `verify_outputs.py` | Independent Python verifier for the scenario outputs (see below). |

Generated scenario outputs (`out/*.json`, including the ~7 MB `s5_bound.json`
with 10 000 rows) are **not committed**; `out/` is excluded by the local
`.gitignore`.

## Mocked probes

`test_script.ps1` defines mock functions that shadow the real cmdlets before
dot-sourcing the collector in a child scope: `New-Object -ComObject`
(`Microsoft.Update.AutoUpdate` / `Microsoft.Update.Session` incl. the update
searcher), `Get-Service wuauserv`, the registry probes `Test-Path` / `Get-Item` /
`Get-ItemProperty` (reboot indicators, computer name) and `Get-HotFix`. No real
COM, service, registry or hotfix calls happen, which is why the suite runs
unchanged on Linux. Scenario S7 intentionally points the profiling env var at a
nonexistent directory to prove a profiling write failure cannot break the report.

## Independent EVENT_ID verification

`verify_outputs.py` is deliberately **non-circular**: it never calls the
collector's own functions. For every row of every scenario report it recomputes
the identity with the Python reference implementation from the fix contract —
`EVENT_ID = SHA256("<base>.<occurrence>")` where `base` is the `.`-joined
base64 (UTF-8) of `SOURCE, KB, DATE, OPERATION, TITLE` (null → empty) and
`occurrence` counts that base case-sensitively in row order — and compares it to
the emitted `EVENT_ID`. It also checks the report-level invariants: exactly the
17 contract keys per row, `REPORT_ID` a lowercase UUID identical on all rows,
`REPORT_ROWS` equal to the row count as a decimal string, and `EVENT_ID` unique
within the report (64 lowercase hex chars).
