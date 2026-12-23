# Performance evidence and regression tests

Performance claims in this project are separated into **measured results** and
**remaining hypotheses**. All database benchmarks must run against an isolated
test database, never the shared OCS database.

## Current regression coverage

The current backend scaling tests are in
`winupdate/backend/winupdate/tests/test_scaling.py`. They cover:

- constant query counts as the asset count grows (no GET ingestion sweep);
- bounded dashboard pages and deterministic list ordering;
- byte-bounded report writes instead of one growing SQL statement;
- zero writes when the same report and inventory timestamp are read again;
- proof that GET list/dashboard/export endpoints never call ingestion.

Run them inside the isolated OCS test environment:

```bash
python -m pytest extensions/winupdate/tests/test_scaling.py -q
```

SQLite timings are indicative only. Query counts and statement sizes are the
stronger evidence. PostgreSQL lock behavior, fetch behavior, and query plans
must be checked separately with the production database driver and `EXPLAIN`.

## Measured legacy baseline (`c99ef43`)

The two `baseline_*.py` files preserve the reproducible legacy benchmarks.
They are intentionally **not** named `test_*.py`, so a current test run does not
execute obsolete assertions. To reproduce them, check out `c99ef43` in an
isolated environment and invoke the desired file explicitly with `pytest -s`.

### GET ingestion sweep

Fresh states, 25 items per asset:

| Assets | Machines queries | Dashboard queries |
|---:|---:|---:|
| 10 | 14 (`N+4`) | 15 (`N+5`) |
| 100 | 104 (`N+4`) | 105 (`N+5`) |
| 500 | 504 (`N+4`) | 505 (`N+5`) |

Paired 500-asset measurement:

| Variant | Machines | Dashboard |
|---|---:|---:|
| Legacy | 504 queries, 173.53 ms | 505 queries, 203.22 ms |
| Sweep disabled | 2 queries, 6.73 ms | 3 queries, 20.72 ms |

Responses were byte-identical (23,993 and 110,004 bytes). Removing the sweep
eliminated over 99% of queries and about 96% / 90% of the measured backend
time. The remaining dashboard serialization cost was unchanged.

### Legacy snapshot writes

| Rows | Largest SQL statement | Elapsed | Peak traced allocation |
|---:|---:|---:|---:|
| 100 | 41,579 bytes | 25.70 ms | 630,321 bytes |
| 1,000 | 414,809 bytes | 207.86 ms | 5,209,350 bytes |
| 5,000 | 2,077,609 bytes | 1,145.84 ms | 24,214,324 bytes |

Batching caps statement size; stable-event upserts and no-op detection address
the underlying delete/reinsert work. Neither technique makes required I/O
constant-time.

## Measured current version

`current_scaling.py` is the repeatable current-version benchmark. Invoke it
explicitly in an isolated environment with `pytest -s`; it is not part of
normal test discovery. The fresh isolated run completed **6/6 benchmarks**
and the extension suite completed **127/127 tests**.

### Reads: constant query counts

| Assets | Machines | Items | Dashboard | Dashboard response |
|---:|---:|---:|---:|---:|
| 10 | 2 queries, 7.00 ms | 2 queries, 7.37 ms | 4 queries, 7.28 ms | 8,785 bytes |
| 100 | 2 queries, 4.95 ms | 2 queries, 7.94 ms | 4 queries, 6.61 ms | 33,669 bytes |
| 500 | 2 queries, 5.65 ms | 2 queries, 8.00 ms | 4 queries, 9.55 ms | 33,835 bytes |

Each list request was limited to 100 rows. Unlike the legacy 504/505-query
500-asset reads, query counts now stay flat. Dashboard machines are capped at
100 with next/previous links, so its response stops growing with fleet size.
These are isolated SQLite timings, not PostgreSQL production latency claims.

### Writes: bounded statements, explicit O(N) remainder

| Rows | Path | Write statements | Largest UTF-8 SQL statement | Elapsed |
|---:|---|---:|---:|---:|
| 100 | Create | 3 | 31,954 bytes | 26.39 ms |
| 1,000 | Create | 13 | 31,954 bytes | 196.99 ms |
| 5,000 | Create | 56 | 31,954 bytes | 1,139.18 ms |
| 100 | New report, metadata only | 2 | 16,314 bytes | 21.02 ms |
| 1,000 | New report, metadata only | 7 | 41,058 bytes | 149.17 ms |
| 5,000 | New report, metadata only | 31 | 41,802 bytes | 887.89 ms |
| 100 | Same report + inventory timestamp | **0** | **0 bytes** | 1.42 ms |
| 1,000 | Same report + inventory timestamp | **0** | **0 bytes** | 5.31 ms |
| 5,000 | Same report + inventory timestamp | **0** | **0 bytes** | 24.91 ms |

The legacy 5,000-row create emitted one 2,077,609-byte statement and reached
24,214,324 bytes of peak traced allocation. The current create capped the
statement at 31,954 bytes and reached 12,061,749 bytes. Its elapsed time was
1,139.18 ms versus the legacy 1,145.84 ms: **statement size and peak memory
improved, but total O(N) write time remained effectively unchanged**. A new report advances
`last_seen`/`report_id` for unchanged present rows so tombstone retention is
correct; that deliberate metadata write volume is not represented as a no-op.
Only re-reading the same report with the same inventory timestamp is a
zero-write no-op.

## Collector measurements

`collector_array_benchmark.ps1` measures the isolated reference-copy operation,
not total collector runtime:

| Rows | `$array += $row` | `List.Add($row)` |
|---:|---:|---:|
| 1,000 | 46.37 ms | 20.63 ms |
| 3,000 | 159.26 ms | 3.83 ms |
| 6,000 | 506.63 ms | 9.87 ms |

At 6,000 rows the isolated copy was about 50× slower with `+=`. This is **not**
an end-to-end collector speedup claim.

The final collector was also run twice on the Windows 11 test machine (80 rows:
78 history + 2 hotfix). Both reports had empty `ERROR`, valid independent
`EVENT_ID` recomputation, and 80/80 stable identities across runs.

| Phase | Run 1 | Run 2 |
|---|---:|---:|
| AutoUpdate COM | 732.0 ms | 465.9 ms |
| History | 446.1 ms | 117.5 ms |
| `Get-HotFix` | 1,529.5 ms | 1,352.9 ms |
| Metadata | 53.8 ms | 43.9 ms |
| JSON serialization | 19.9 ms | 18.1 ms |
| Total collector | 2,889.6 ms | 2,100.7 ms |

At this history size, required Windows `Get-HotFix` and AutoUpdate COM I/O
dominates. Linear collection and paged history fix scaling hazards, but do not
remove that synchronous I/O. Large-history paging is covered by mocked page,
null/empty-page, and 10,000-row bound tests; a real large-history Windows
machine has not been benchmarked.

## Remaining measurements

- PostgreSQL `EXPLAIN (ANALYZE)` for first/deep pages and the new indexes.
- Production-driver memory/fetch behavior for report reads and CSV streaming.
- Browser waterfall and retained-row counts for server-side Datatables.
- Real large-history collector timing with per-phase profiling.
