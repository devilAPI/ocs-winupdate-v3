"""Baseline snapshot-write benchmark for the legacy c99ef43 implementation.

Intentionally not named test_*.py so current releases do not run legacy
assertions during normal discovery. Reproduce only in an isolated c99ef43 test
environment by invoking this file explicitly with pytest -s; never use a shared
database. Current scaling regressions live in the backend test_scaling module.
"""

import json
import time
import tracemalloc

import pytest
from django.db import connection
from django.test.utils import CaptureQueriesContext

from asset.inventory_base.models import InventoryBase
from extensions.winupdate.ingestion import ingest_asset
from extensions.winupdate.models import WinupdItem


def _row(index):
    return {
        "kb": f"KB{index:07d}",
        "title": f"Performance update {index}",
        "date": "2026-12-23T13:03:39.000Z",
        "operation": "Installation",
        "status": "Failed" if index % 10 == 0 else "Succeeded",
        "result_code": "1" if index % 10 == 0 else "2",
        "support_url": "https://support.microsoft.com/",
        "description": "x" * 200,
        "source": "history",
        "last_search": "2026-12-23T13:03:39.000Z",
        "last_install": "2026-12-23T13:03:39.000Z",
        "pending_reboot": "False",
        "service_state": "Running",
        "error": "",
    }


@pytest.mark.parametrize("row_count", [100, 1000, 5000])
def test_snapshot_write_scaling(db, row_count):
    asset = InventoryBase.objects.create(name="PERF-INGEST", uuid="perf-ingest")
    rows = [_row(index) for index in range(row_count)]

    tracemalloc.start()
    started = time.perf_counter()
    with CaptureQueriesContext(connection) as queries:
        state = ingest_asset(asset, rows=rows)
    elapsed = time.perf_counter() - started
    _, peak = tracemalloc.get_traced_memory()
    tracemalloc.stop()

    print(
        "PERF_INGEST "
        + json.dumps(
            {
                "rows": row_count,
                "queries": len(queries),
                "max_sql_bytes": max(len(query["sql"]) for query in queries),
                "elapsed_ms": round(elapsed * 1000, 2),
                "peak_allocated_bytes": peak,
                "stored": WinupdItem.objects.filter(asset=asset).count(),
                "history_count": state.history_count,
            },
            sort_keys=True,
        )
    )
