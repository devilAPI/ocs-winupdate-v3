"""Current-version scaling measurements; run explicitly in an isolated OCS testbed.

This file is intentionally not named test_*.py so normal discovery does not run
timing benchmarks. From an isolated backend checkout with this repository's
extension installed, run::

    pytest -s tests/performance/current_scaling.py

Never run against a shared database. SQLite timings are indicative; query
counts, response sizes, and UTF-8 statement sizes are the stronger evidence.
PostgreSQL plans and driver buffering require separate production-driver tests.
"""

import json
import time
import tracemalloc

import pytest
from django.contrib.auth.models import User
from django.db import connection
from django.test.utils import CaptureQueriesContext
from rest_framework.test import APIRequestFactory

from asset.inventory_base.models import InventoryBase
from extensions.winupdate.ingestion import ingest_asset
from extensions.winupdate.tests.report_factory import make_report, make_row
from extensions.winupdate.tests.test_scaling import _measure, _populate
from extensions.winupdate.views import (
    WinupdDashboardView,
    WinupdItemViewSet,
    WinupdStateViewSet,
)


def _writes(queries):
    return [
        query["sql"]
        for query in queries
        if query["sql"].lstrip().upper().startswith(("INSERT", "UPDATE", "DELETE"))
    ]


def _write_metrics(queries, started):
    statements = _writes(queries)
    return {
        "writes": len(statements),
        "max_sql_utf8_bytes": max(
            (len(sql.encode("utf-8")) for sql in statements), default=0
        ),
        "elapsed_ms": round((time.perf_counter() - started) * 1000, 2),
    }


@pytest.mark.parametrize("assets", [10, 100, 500])
def test_current_read_scaling(db, assets):
    _populate(assets, items_per_asset=25)
    user = User.objects.create_superuser("current-perf", "perf@example.invalid", "pw")
    factory = APIRequestFactory()
    result = {"assets": assets, "items": assets * 25}
    for name, view, url in (
        (
            "machines",
            WinupdStateViewSet.as_view({"get": "list"}),
            "/winupdate/machines/",
        ),
        ("items", WinupdItemViewSet.as_view({"get": "list"}), "/winupdate/items/"),
        ("dashboard", WinupdDashboardView.as_view(), "/winupdate/dashboard/"),
    ):
        started = time.perf_counter()
        response, queries, body_bytes, _ = _measure(
            view, factory.get(url, {"limit": 100}), user
        )
        result[name] = {
            "status": response.status_code,
            "queries": queries,
            "response_bytes": body_bytes,
            "elapsed_ms": round((time.perf_counter() - started) * 1000, 2),
        }
    print("CURRENT_READ " + json.dumps(result, sort_keys=True))


def _rows(row_count):
    return [
        make_row(
            kb=f"KB{index:07d}",
            title=f"Current performance update {index} 😀",
            description=("x" * 10000) if index % 1700 == 0 else "d",
        )
        for index in range(row_count)
    ]


@pytest.mark.parametrize("row_count", [100, 1000, 5000])
def test_current_write_scaling(db, row_count):
    asset = InventoryBase.objects.create(
        name=f"CURRENT-WRITE-{row_count}", uuid=f"current-write-{row_count}"
    )
    rows, _ = make_report(_rows(row_count))

    tracemalloc.start()
    started = time.perf_counter()
    with CaptureQueriesContext(connection) as create_queries:
        ingest_asset(asset, rows=rows)
    create = _write_metrics(create_queries, started)
    _, create["peak_allocated_bytes"] = tracemalloc.get_traced_memory()
    tracemalloc.stop()

    # Same logical rows but a new REPORT_ID: content stays untouched while
    # last_seen/report_id metadata advances in bounded batches.
    new_rows, _ = make_report(_rows(row_count))
    started = time.perf_counter()
    with CaptureQueriesContext(connection) as metadata_queries:
        ingest_asset(asset, rows=new_rows)
    metadata = _write_metrics(metadata_queries, started)

    # Exact same report and inventory timestamp: complete zero-write no-op.
    started = time.perf_counter()
    with CaptureQueriesContext(connection) as noop_queries:
        ingest_asset(asset, rows=new_rows)
    noop = _write_metrics(noop_queries, started)

    print(
        "CURRENT_WRITE "
        + json.dumps(
            {
                "rows": row_count,
                "create": create,
                "new_report_metadata": metadata,
                "same_report_noop": noop,
            },
            sort_keys=True,
        )
    )
