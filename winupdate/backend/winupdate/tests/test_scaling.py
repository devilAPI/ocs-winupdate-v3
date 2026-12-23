"""Scaling regression tests (performance contract).

Asserts, with captured SQL on the test database:
- read query counts do NOT grow with the asset count (no GET sweeps, bounded
  paginated reads);
- GET endpoints never ingest, even when stale section data exists;
- the dashboard response stays bounded (paginated machines page + links);
- write SQL statements stay byte-bounded whatever the report size (stable-event
  upsert with byte-bounded batches instead of one giant delete/reinsert),
  including multibyte (UTF-8 byte-counted) content;
- huge pagination offsets are rejected.

Note: these measure SQLite test-database behavior. The one-SELECT read is
executed as a single statement on every backend, but wire buffering differs
(server-side cursors on PostgreSQL vs client-side fetches elsewhere) - do not
claim identical wire behavior or PostgreSQL execution plans (deep-OFFSET
costs, index usage) without EXPLAIN measurements during rig integration.
"""

import pytest
from django.contrib.auth.models import User
from django.core.management import call_command
from django.db import connection
from django.test.utils import CaptureQueriesContext
from rest_framework.test import APIRequestFactory, force_authenticate

from asset.inventory_base.models import InventoryBase
from extensions.winupdate import ingestion, views
from extensions.winupdate.ingestion import MAX_STATEMENT_BYTES, ingest_asset
from extensions.winupdate.models import WinupdItem, WinupdState
from extensions.winupdate.tests.report_factory import make_report, make_row, store_report
from extensions.winupdate.views import (
    WinupdDashboardView,
    WinupdItemsExportView,
    WinupdItemViewSet,
    WinupdMachinesExportView,
    WinupdStateViewSet,
)


def _measure(view, request, user, stream=False):
    force_authenticate(request, user=user)
    with CaptureQueriesContext(connection) as queries:
        response = view(request)
        if stream:
            body = b"".join(response.streaming_content)
        else:
            response.render()
            body = response.content
    return response, len(queries), len(body), [q["sql"] for q in queries]


def _populate(n, start=0, items_per_asset=3):
    """n assets with a state row and present items (no section data)."""
    names = [f"SC-{start + i:05d}" for i in range(n)]
    InventoryBase.objects.bulk_create(
        [InventoryBase(name=name, uuid=f"uuid-{name}") for name in names],
        batch_size=500,
    )
    assets = list(InventoryBase.objects.filter(name__in=names).order_by("id"))
    WinupdState.objects.bulk_create(
        [
            WinupdState(
                asset=asset,
                history_count=items_per_asset,
                service_state="Running",
                last_scan=asset.last_update,
                inventory_last_update=asset.last_update,
                last_report_id="00000000-0000-0000-0000-000000000000",
            )
            for asset in assets
        ],
        batch_size=500,
    )
    items = []
    for asset in assets:
        for index in range(items_per_asset):
            items.append(
                WinupdItem(
                    asset=asset,
                    kb=f"KB{index:07d}",
                    title=f"Scale update {index}",
                    date="2026-12-23T13:03:39.000Z",
                    operation="Installation",
                    status="Failed" if index == 0 else "Succeeded",
                    result_code="1" if index == 0 else "2",
                    source="history",
                    description="x" * 200,
                    event_id=f"{asset.id:016x}{index:048x}",
                    report_id="00000000-0000-0000-0000-000000000000",
                    present=True,
                )
            )
    WinupdItem.objects.bulk_create(items, batch_size=500)
    return assets


@pytest.fixture
def admin(db):
    return User.objects.create_superuser("scaleadmin", "s@a.a", "pw")


def test_read_query_counts_do_not_grow_with_asset_count(admin):
    factory = APIRequestFactory()

    def measure_all():
        machines = _measure(
            WinupdStateViewSet.as_view({"get": "list"}),
            factory.get("/winupdate/machines/", {"limit": 100}),
            admin,
        )
        items = _measure(
            WinupdItemViewSet.as_view({"get": "list"}),
            factory.get("/winupdate/items/", {"limit": 100}),
            admin,
        )
        dashboard = _measure(
            WinupdDashboardView.as_view(), factory.get("/winupdate/dashboard/"), admin
        )
        return machines, items, dashboard

    _populate(10)
    small = measure_all()
    _populate(240, start=10)
    large = measure_all()

    for name, small_result, large_result in zip(
        ("machines", "items", "dashboard"), small, large
    ):
        assert small_result[1] == large_result[1], (
            f"{name} queries grew with asset count: "
            f"{small_result[1]} -> {large_result[1]}"
        )

    # bounded dashboard: 250 machines exist but the page is capped and the
    # response size stays bounded, with a next link for the remaining pages
    dashboard_response, _, dashboard_bytes, _ = large[2]
    data = dashboard_response.data
    assert data["machine_count"] == 250
    assert len(data["machines"]) == 100  # default page size, not 250
    assert data["machines_next"] is not None
    assert data["machines_previous"] is None
    assert dashboard_bytes < 100_000, dashboard_bytes

    # second page via the next link parameters
    response, queries, _, _ = _measure(
        WinupdDashboardView.as_view(),
        factory.get("/winupdate/dashboard/", {"limit": 100, "offset": 100}),
        admin,
    )
    assert response.status_code == 200
    assert len(response.data["machines"]) == 100
    assert response.data["machines_previous"] is not None
    assert response.data["machines_next"] is not None
    assert queries <= large[2][1] + 1


def test_dashboard_rejects_junk_pagination(admin):
    factory = APIRequestFactory()
    for params in ({"limit": "abc"}, {"offset": -1}, {"limit": 0}):
        request = factory.get("/winupdate/dashboard/", params)
        force_authenticate(request, user=admin)
        response = WinupdDashboardView.as_view()(request)
        assert response.status_code == 400, params


def test_get_endpoints_never_ingest(admin, db, monkeypatch):
    """Replaces the old vacuous scoped-sweep test: with real stale section
    data present, no GET endpoint may trigger ingestion at all."""
    from inventory.template.models import Template

    template = Template.objects.create(name="Windows", os="WIN")
    call_command("winupdate_setup", verbosity=0)
    stale_assets = []
    for index in range(50):
        asset = InventoryBase.objects.create(
            name=f"SC-STALE-{index:03d}",
            uuid=f"uuid-sc-stale-{index:03d}",
            osname="Microsoft Windows 11 Pro",
            template=template,
        )
        rows, _ = make_report([make_row(kb=f"KB{index:07d}")])
        store_report(asset, rows)
        stale_assets.append(asset)

    def forbidden(*args, **kwargs):
        raise AssertionError("GET endpoint triggered ingestion")

    monkeypatch.setattr(views, "ingest_asset", forbidden)
    monkeypatch.setattr(ingestion, "ingest_asset", forbidden)
    monkeypatch.setattr(ingestion, "ingest_if_stale", forbidden)

    factory = APIRequestFactory()
    calls = [
        (WinupdStateViewSet.as_view({"get": "list"}), "/winupdate/machines/", False),
        (WinupdItemViewSet.as_view({"get": "list"}), "/winupdate/items/", False),
        (WinupdDashboardView.as_view(), "/winupdate/dashboard/", False),
        (WinupdMachinesExportView.as_view(), "/winupdate/machines/export/", True),
        (WinupdItemsExportView.as_view(), "/winupdate/items/export/", True),
    ]
    for view, url, stream in calls:
        response, queries, _, _ = _measure(
            view, factory.get(url), admin, stream=stream
        )
        assert response.status_code == 200, url
        # constant query count: no per-asset sweep over the 50 stale assets
        assert queries <= 6, (url, queries)


def test_items_list_sql_filters_present_and_orders_deterministically(admin):
    _populate(5)
    factory = APIRequestFactory()
    _, _, _, sql = _measure(
        WinupdItemViewSet.as_view({"get": "list"}),
        factory.get("/winupdate/items/", {"limit": 10}),
        admin,
    )
    select = next(s for s in sql if "ORDER BY" in s)
    assert "present" in select
    # deterministic tiebreaker is always appended
    assert '"winupdate_winupditem"."id"' in select


def test_write_sql_statements_are_bounded(db):
    """A 5000-row report (with giant and multibyte description cells) must
    not produce one giant SQL statement: writes go out in byte-bounded
    batches counted in real UTF-8 bytes."""
    asset = InventoryBase.objects.create(name="SC-WRITE", uuid="uuid-sc-write")
    rows, _ = make_report(
        [
            make_row(
                kb=f"KB{i:07d}",
                # ASCII giant, multibyte giant (10000 bytes as 2500 emoji),
                # and normal rows
                description=(
                    "x" * 10000
                    if i % 1700 == 0
                    else ("😀" * 2500 if i % 1700 == 1 else "d")
                ),
            )
            for i in range(5000)
        ]
    )
    with CaptureQueriesContext(connection) as queries:
        state = ingest_asset(asset, rows=rows)
    assert state.history_count == 5000
    assert WinupdItem.objects.filter(asset=asset, present=True).count() == 5000

    writes = [
        q["sql"]
        for q in queries
        if q["sql"].lstrip().upper().startswith(("INSERT", "UPDATE", "DELETE"))
    ]
    assert writes
    max_bytes = max(len(sql.encode("utf-8")) for sql in writes)
    assert max_bytes < MAX_STATEMENT_BYTES, max_bytes
    assert len(writes) < 200, len(writes)

    # update path: every row changes -> bounded UPDATE statements as well
    rows2, _ = make_report(
        [
            make_row(
                kb=f"KB{i:07d}",
                status="Failed",
                description=(
                    "y" * 10000
                    if i % 1700 == 0
                    else ("😀" * 2500 if i % 1700 == 1 else "d")
                ),
            )
            for i in range(5000)
        ]
    )
    with CaptureQueriesContext(connection) as queries2:
        ingest_asset(asset, rows=rows2)
    writes2 = [
        q["sql"]
        for q in queries2
        if q["sql"].lstrip().upper().startswith(("INSERT", "UPDATE", "DELETE"))
    ]
    assert writes2
    max_bytes2 = max(len(sql.encode("utf-8")) for sql in writes2)
    assert max_bytes2 < MAX_STATEMENT_BYTES, max_bytes2
    assert WinupdItem.objects.filter(asset=asset, present=True).count() == 5000


def test_identical_report_reingest_writes_nothing(db):
    asset = InventoryBase.objects.create(name="SC-NOOP", uuid="uuid-sc-noop")
    rows, _ = make_report([make_row(kb=f"KB{i:07d}") for i in range(500)])
    ingest_asset(asset, rows=rows)
    with CaptureQueriesContext(connection) as queries:
        ingest_asset(asset, rows=rows)
    writes = [
        q["sql"]
        for q in queries
        if q["sql"].lstrip().upper().startswith(("INSERT", "UPDATE", "DELETE"))
    ]
    assert writes == []


def test_huge_pagination_offsets_are_rejected(admin):
    factory = APIRequestFactory()
    huge = str(10**18)
    calls = (
        (WinupdDashboardView.as_view(), "/winupdate/dashboard/"),
        (WinupdStateViewSet.as_view({"get": "list"}), "/winupdate/machines/"),
        (WinupdItemViewSet.as_view({"get": "list"}), "/winupdate/items/"),
    )
    for view, url in calls:
        request = factory.get(url, {"offset": huge})
        force_authenticate(request, user=admin)
        with CaptureQueriesContext(connection) as queries:
            response = view(request)
        assert response.status_code == 400, url
        assert len(queries) == 0, (url, [q["sql"] for q in queries])

    # A large but bounded offset still works (empty page).
    request = factory.get("/winupdate/machines/", {"offset": 1000})
    force_authenticate(request, user=admin)
    response = WinupdStateViewSet.as_view({"get": "list"})(request)
    assert response.status_code == 200
