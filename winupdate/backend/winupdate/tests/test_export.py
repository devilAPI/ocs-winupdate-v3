"""Tests for the scoped streaming CSV export endpoints.

Covers: streaming + unpaginated complete exports, same filters as the list
endpoints, deterministic ordering, asset-scope enforcement, permissions,
tombstone exclusion and spreadsheet formula-injection mitigation.
"""

import csv
import io

import pytest
from django.contrib.auth.models import Group, Permission, User
from django.http import StreamingHttpResponse
from rest_framework.test import APIRequestFactory, force_authenticate

from asset.inventory_base.models import InventoryBase
from extensions.winupdate.ingestion import ingest_asset
from extensions.winupdate.models import WinupdItem, WinupdState
from extensions.winupdate.tests.report_factory import make_report, make_row
from extensions.winupdate.views import (
    WinupdItemsExportView,
    WinupdItemViewSet,
    WinupdMachinesExportView,
)


@pytest.fixture
def admin(db):
    return User.objects.create_superuser("exportadmin", "e@a.a", "pw")


@pytest.fixture
def assets(db):
    a1 = InventoryBase.objects.create(name="EXP-001", uuid="uuid-exp-001")
    a2 = InventoryBase.objects.create(name="EXP-002", uuid="uuid-exp-002")
    return [a1, a2]


@pytest.fixture
def ingested(assets):
    rows1, _ = make_report(
        [
            make_row(kb="KB0000001", status="Succeeded"),
            make_row(kb="KB0000002", status="Failed", result_code="4"),
            make_row(kb="KB0000003", title="Special =1+1 update", status="Failed"),
        ]
    )
    rows2, _ = make_report([make_row(kb="KB0000009", status="Succeeded")])
    ingest_asset(assets[0], rows=rows1)
    ingest_asset(assets[1], rows=rows2)
    return assets


def _get(view_class, user, url, params=None):
    request = APIRequestFactory().get(url, params or {})
    force_authenticate(request, user=user)
    return view_class.as_view()(request)


def _csv_text(response):
    assert isinstance(response, StreamingHttpResponse)
    return b"".join(response.streaming_content).decode("utf-8")


def _csv_rows(text):
    return list(csv.reader(io.StringIO(text)))


# ---- machines export -----------------------------------------------------------


def test_machines_export_streams_complete_unpaginated_csv(admin, db):
    """150 machines (> the 100-row list page) all appear: no pagination."""
    bulk = [
        InventoryBase(name=f"EXP-B{i:04d}", uuid=f"uuid-exp-b{i:04d}")
        for i in range(150)
    ]
    InventoryBase.objects.bulk_create(bulk)
    WinupdState.objects.bulk_create(
        [
            WinupdState(asset=asset, history_count=1, service_state="Running")
            for asset in InventoryBase.objects.filter(name__startswith="EXP-B")
        ]
    )
    response = _get(WinupdMachinesExportView, admin, "/winupdate/machines/export/")
    assert response.status_code == 200
    assert response["Content-Type"] == "text/csv; charset=utf-8"
    assert "winupdate-machines-export.csv" in response["Content-Disposition"]
    rows = _csv_rows(_csv_text(response))
    assert rows[0][:3] == ["asset", "asset_name", "last_search"]
    assert len(rows) == 1 + 150  # header + every machine, unpaginated


def test_machines_export_respects_search_and_ordering(admin, ingested):
    response = _get(
        WinupdMachinesExportView,
        admin,
        "/winupdate/machines/export/",
        {"search": "EXP-001", "ordering": "asset_name"},
    )
    rows = _csv_rows(_csv_text(response))
    assert len(rows) == 2
    assert rows[1][1] == "EXP-001"


# ---- items export ----------------------------------------------------------------


def test_items_export_matches_list_filters(admin, ingested):
    """Same filters as the items list endpoint, same deterministic order."""
    assets = ingested
    param_sets = [
        {},
        {"status": "Failed"},
        {"kb": "KB0000002"},
        {"search": "special"},
        {"asset": str(assets[0].id)},
        {"ordering": "kb"},
        {"ordering": "-date", "status": "Failed"},
    ]
    for params in param_sets:
        export = _get(WinupdItemsExportView, admin, "/winupdate/items/export/", params)
        assert export.status_code == 200, params
        exported = [row[:3] for row in _csv_rows(_csv_text(export))[1:]]

        request = APIRequestFactory().get("/winupdate/items/", params)
        force_authenticate(request, user=admin)
        listing = WinupdItemViewSet.as_view({"get": "list"})(request)
        assert listing.status_code == 200, params
        listed = [
            [str(r["asset"]), r["asset_name"], r["kb"]] for r in listing.data["results"]
        ]
        assert exported == listed, params


def test_items_export_is_deterministic(admin, ingested):
    first = _csv_text(_get(WinupdItemsExportView, admin, "/winupdate/items/export/"))
    second = _csv_text(_get(WinupdItemsExportView, admin, "/winupdate/items/export/"))
    assert first == second
    # default ordering: -date, kb, id -> kb ascending within one date
    rows = _csv_rows(first)[1:]
    kbs = [row[2] for row in rows]
    assert kbs == sorted(kbs)


def test_items_export_excludes_tombstones(admin, ingested):
    asset = ingested[0]
    WinupdItem.objects.filter(asset=asset, kb="KB0000002").update(present=False)
    response = _get(WinupdItemsExportView, admin, "/winupdate/items/export/")
    kbs = [row[2] for row in _csv_rows(_csv_text(response))[1:]]
    assert "KB0000002" not in kbs
    assert "KB0000001" in kbs


def test_export_malformed_asset_param_is_400(admin, ingested):
    for view, url in (
        (WinupdItemsExportView, "/winupdate/items/export/"),
        (WinupdMachinesExportView, "/winupdate/machines/export/"),
    ):
        response = _get(view, admin, url, {"asset": "abc"})
        assert response.status_code == 400


# ---- scope and permissions --------------------------------------------------------


@pytest.fixture
def scoped_user(ingested, db):
    """Non-superuser who may only see ingested[0]."""
    from asset.asset_group.models import AssetGroup
    from group.models import GroupAssetScope

    user = User.objects.create_user("exports scoped", password="pw")
    group = Group.objects.create(name="winupd-export-scope")
    user.groups.add(group)
    visible_group = AssetGroup.objects.create(name="winupd-exp-visible", user=user)
    visible_group.assets.set([InventoryBase.objects.get(id=ingested[0].id)])
    GroupAssetScope.objects.create(group=group).asset_groups.set([visible_group])
    for codename in ("view_winupdstate", "view_winupditem"):
        user.user_permissions.add(Permission.objects.get(codename=codename))
    return user


def test_items_export_is_asset_scoped(scoped_user, ingested):
    response = _get(WinupdItemsExportView, scoped_user, "/winupdate/items/export/")
    assert response.status_code == 200
    rows = _csv_rows(_csv_text(response))[1:]
    assert rows
    assert {row[1] for row in rows} == {"EXP-001"}


def test_machines_export_is_asset_scoped(scoped_user, ingested):
    response = _get(WinupdMachinesExportView, scoped_user, "/winupdate/machines/export/")
    assert response.status_code == 200
    rows = _csv_rows(_csv_text(response))[1:]
    assert {row[1] for row in rows} == {"EXP-001"}


def test_export_requires_view_permission(db, ingested):
    user = User.objects.create_user("export nobody", password="pw")
    for view, url in (
        (WinupdItemsExportView, "/winupdate/items/export/"),
        (WinupdMachinesExportView, "/winupdate/machines/export/"),
    ):
        response = _get(view, user, url)
        assert response.status_code == 403


def test_export_scope_filter_cannot_reach_hidden_assets(scoped_user, ingested):
    response = _get(
        WinupdItemsExportView,
        scoped_user,
        "/winupdate/items/export/",
        {"asset": str(ingested[1].id)},
    )
    assert response.status_code == 200
    rows = _csv_rows(_csv_text(response))
    assert len(rows) == 1  # header only: no data row for the hidden machine


# ---- CSV formula injection ---------------------------------------------------------


def test_csv_formula_injection_is_mitigated(admin, ingested):
    asset = ingested[0]
    rows, _ = make_report(
        [
            make_row(kb="=HYPERLINK(...)", title="=1+1", description="-2+3"),
            make_row(kb="KB7000001", title="+cmd", source="@sum", operation="-x"),
            make_row(kb="KB7000002", title="normal title"),
        ]
    )
    ingest_asset(asset, rows=rows)
    response = _get(
        WinupdItemsExportView, admin, "/winupdate/items/export/", {"asset": str(asset.id)}
    )
    parsed = _csv_rows(_csv_text(response))
    header = parsed[0]
    kb_idx = header.index("kb")
    title_idx = header.index("title")
    desc_idx = header.index("description")
    source_idx = header.index("source")
    operation_idx = header.index("operation")
    by_kb = {row[kb_idx]: row for row in parsed[1:]}

    assert by_kb["'=HYPERLINK(...)"][title_idx] == "'=1+1"
    # a bare leading '-' is NOT a formula trigger: stays untouched
    assert by_kb["'=HYPERLINK(...)"][desc_idx] == "-2+3"
    assert by_kb["KB7000001"][title_idx] == "'+cmd"
    assert by_kb["KB7000001"][source_idx] == "'@sum"
    assert by_kb["KB7000001"][operation_idx] == "-x"
    # untouched cells stay untouched
    assert by_kb["KB7000002"][title_idx] == "normal title"
    assert by_kb["KB7000002"][kb_idx] == "KB7000002"


def test_csv_cell_helper_directly():
    from extensions.winupdate.views import _csv_cell

    assert _csv_cell("=1+1") == "'=1+1"
    assert _csv_cell("+cmd") == "'+cmd"
    # a bare leading '-' is legitimate data, not a formula trigger
    assert _csv_cell("-2") == "-2"
    assert _csv_cell("-build01") == "-build01"
    assert _csv_cell("@sum") == "'@sum"
    assert _csv_cell("\t=1+1") == "'\t=1+1"
    assert _csv_cell("\rcmd") == "'\rcmd"
    assert _csv_cell("\ncmd") == "'\ncmd"
    assert _csv_cell("plain") == "plain"
    assert _csv_cell("") == ""
    assert _csv_cell(None) == ""
    assert _csv_cell(42) == "42"


def test_csv_leading_tab_cr_lf_mitigated_end_to_end(admin, ingested):
    """S6: cells with leading tab/CR/LF are protected like formula prefixes."""
    asset = ingested[0]
    rows, _ = make_report(
        [
            make_row(kb="KB8000001", title="\t=1+1"),
            make_row(kb="KB8000002", title="\r@sum"),
            make_row(kb="KB8000003", title="\n-cmd"),
        ]
    )
    ingest_asset(asset, rows=rows)
    response = _get(
        WinupdItemsExportView, admin, "/winupdate/items/export/", {"asset": str(asset.id)}
    )
    parsed = _csv_rows(_csv_text(response))
    header = parsed[0]
    kb_idx = header.index("kb")
    title_idx = header.index("title")
    by_kb = {row[kb_idx]: row for row in parsed[1:]}
    assert by_kb["KB8000001"][title_idx] == "'\t=1+1"
    assert by_kb["KB8000002"][title_idx] == "'\r@sum"
    assert by_kb["KB8000003"][title_idx] == "'\n-cmd"


def test_quoted_search_terms_match_list_semantics(admin, ingested):
    """S6: quoted phrases stay one term (DRF smart_split semantics), shared
    by the list endpoint and the export."""
    asset = ingested[0]
    rows, _ = make_report(
        [
            make_row(kb="KB9000001", description="alpha beta"),
            make_row(kb="KB9000002", description="beta alpha"),
        ]
    )
    ingest_asset(asset, rows=rows)

    def exported_kbs(params):
        response = _get(WinupdItemsExportView, admin, "/winupdate/items/export/", params)
        assert response.status_code == 200
        parsed = _csv_rows(_csv_text(response))
        kb_idx = parsed[0].index("kb")
        return [row[kb_idx] for row in parsed[1:] if row[kb_idx].startswith("KB9")]

    def listed_kbs(params):
        request = APIRequestFactory().get("/winupdate/items/", params)
        force_authenticate(request, user=admin)
        response = WinupdItemViewSet.as_view({"get": "list"})(request)
        assert response.status_code == 200
        return [
            r["kb"] for r in response.data["results"] if r["kb"].startswith("KB9")
        ]

    # unquoted: two ANDed terms -> both rows contain alpha and beta
    assert exported_kbs({"search": "alpha beta", "asset": str(asset.id)}) == [
        "KB9000001",
        "KB9000002",
    ]
    # quoted: one phrase term -> only the row with the contiguous phrase
    assert exported_kbs({"search": '"alpha beta"', "asset": str(asset.id)}) == [
        "KB9000001"
    ]
    # comma-separated terms split like DRF
    assert exported_kbs({"search": "alpha,beta", "asset": str(asset.id)}) == [
        "KB9000001",
        "KB9000002",
    ]
    # list and export agree on every variant
    for params in (
        {"search": "alpha beta"},
        {"search": '"alpha beta"'},
        {"search": "alpha,beta"},
    ):
        params = {**params, "asset": str(asset.id)}
        assert exported_kbs(params) == listed_kbs(params), params


def test_export_throttle_limits_repeated_exports(admin, ingested, monkeypatch):
    """Exports are throttled per user (unpaginated full result sets)."""
    from django.core.cache import cache

    from extensions.winupdate.views import WinupdateExportThrottle

    cache.clear()
    monkeypatch.setattr(WinupdateExportThrottle, "rate", "2/min")
    statuses = [
        _get(WinupdItemsExportView, admin, "/winupdate/items/export/").status_code
        for _ in range(3)
    ]
    assert statuses[:2] == [200, 200]
    assert statuses[2] == 429


def test_export_paths_registered_before_router_include():
    """The router detail route (machines/<pk>) would swallow machines/export/
    if the explicit paths were registered after the router include."""
    from django.urls import URLResolver

    from extensions.winupdate import urls

    patterns = urls.urlpatterns
    names = [getattr(p, "name", None) for p in patterns]
    assert "winupdate-machines-export" in names
    assert "winupdate-items-export" in names
    include_index = next(
        i for i, p in enumerate(patterns) if isinstance(p, URLResolver)
    )
    assert names.index("winupdate-machines-export") < include_index
    assert names.index("winupdate-items-export") < include_index
    # the router include is last, after every explicit path
    assert include_index == len(patterns) - 1
