"""Security regression tests: per-asset authorization (AssetScopeMixin),
URL scheme filtering, description cap, ingest endpoint hardening.

The old vacuous lazy-sweep test was removed: GET endpoints never ingest at
all now, which is asserted directly in test_scaling.test_get_endpoints_never_ingest.
"""

import pytest
from django.contrib.auth.models import Group, Permission, User
from django.core.cache import cache
from django.core.management import call_command
from rest_framework.test import APIRequestFactory, force_authenticate

from asset.inventory_base.models import InventoryBase
from extensions.winupdate.ingestion import ingest_asset
from extensions.winupdate.models import WinupdItem, WinupdState
from extensions.winupdate.tests.report_factory import make_report, make_row, store_report
from extensions.winupdate.views import (
    WinupdIngestView,
    WinupdItemViewSet,
    WinupdStateViewSet,
)


@pytest.fixture
def win_template(db):
    from inventory.template.models import Template

    template = Template.objects.create(name="Windows", os="WIN")
    call_command("winupdate_setup", verbosity=0)
    return template


@pytest.fixture
def assets(win_template):
    a1 = InventoryBase.objects.create(
        name="IN-001",
        uuid="uuid-in-001",
        osname="Microsoft Windows 11 Pro",
        template=win_template,
    )
    a2 = InventoryBase.objects.create(
        name="OUT-001",
        uuid="uuid-out-001",
        osname="Microsoft Windows 11 Pro",
        template=win_template,
    )
    return [a1, a2]


@pytest.fixture
def ingested(assets):
    """Both assets report a complete valid report (stored + ingested)."""
    for asset in assets:
        rows, _ = make_report(
            [
                make_row(kb="KB0000001"),
                make_row(kb="KB0000002", support_url="javascript:alert(1)"),
                make_row(
                    kb="KB0000003", support_url="https://go.microsoft.com/fwlink/?LinkId=1"
                ),
                make_row(kb="KB0000004", description="x" * 9999),
            ]
        )
        store_report(asset, rows)
        ingest_asset(asset)
    return assets


# ---- ingestion hardening -------------------------------------------------


def test_non_http_support_urls_are_dropped(ingested, assets):
    item = WinupdItem.objects.get(asset=assets[0], kb="KB0000002")
    assert item.support_url == ""  # javascript: URI never reaches the console


def test_http_support_urls_survive(ingested, assets):
    item = WinupdItem.objects.get(asset=assets[0], kb="KB0000003")
    assert item.support_url.startswith("https://")


def test_long_description_within_cap_is_stored(ingested, assets):
    item = WinupdItem.objects.get(asset=assets[0], kb="KB0000004")
    assert len(item.description) == 9999


def test_overlong_description_is_rejected_not_truncated(assets):
    """B4: values above their cap fail the whole report (fail closed)
    instead of being silently sliced into storage."""
    import pytest as _pytest

    from extensions.winupdate.ingestion import ReportError

    asset = assets[0]
    rows, _ = make_report([make_row(kb="KB0000005", description="x" * 20000)])
    with _pytest.raises(ReportError):
        ingest_asset(asset, rows=rows)
    assert not WinupdItem.objects.filter(asset=asset, kb="KB0000005").exists()


# ---- per-asset authorization ---------------------------------------------


@pytest.fixture
def scoped_user(assets, db):
    """A non-superuser who may only see assets[0] (via group asset scope)."""
    from asset.asset_group.models import AssetGroup
    from group.models import GroupAssetScope

    user = User.objects.create_user("scopeduser", password="pw")
    group = Group.objects.create(name="winupd-scope-test")
    user.groups.add(group)
    visible_group = AssetGroup.objects.create(name="winupd-visible", user=user)
    visible_group.assets.set([InventoryBase.objects.get(id=assets[0].id)])
    GroupAssetScope.objects.create(group=group).asset_groups.set([visible_group])
    for codename in ("view_winupdstate", "view_winupditem"):
        user.user_permissions.add(Permission.objects.get(codename=codename))
    return user


def _list_items(user, url="/winupdate/items/"):
    request = APIRequestFactory().get(url)
    force_authenticate(request, user=user)
    view = WinupdItemViewSet.as_view({"get": "list"})
    response = view(request)
    data = getattr(response, "data", None)
    results = data["results"] if isinstance(data, dict) else data
    return response, results


def test_scoped_user_sees_only_visible_machines(ingested, assets, scoped_user):
    response, results = _list_items(scoped_user)
    assert response.status_code == 200
    asset_ids = {r["asset"] for r in results}
    assert asset_ids == {assets[0].id}
    assert all(r["asset_name"] == "IN-001" for r in results)


def test_scoped_user_cannot_filter_into_hidden_machines(ingested, assets, scoped_user):
    response, results = _list_items(
        scoped_user, f"/winupdate/items/?asset={assets[1].id}"
    )
    assert response.status_code == 200
    assert results == []


def test_superuser_sees_all(ingested, assets):
    admin = User.objects.create_superuser("winupdadmin", "a@a.a", "pw")
    response, results = _list_items(admin)
    assert {r["asset"] for r in results} == {assets[0].id, assets[1].id}


def test_items_list_hides_tombstones(ingested, assets):
    """Events missing from the last complete report disappear from APIs."""
    asset = assets[0]
    rows, _ = make_report([make_row(kb="KB0000001")])
    store_report(asset, rows)
    ingest_asset(asset)

    admin = User.objects.create_superuser("tombadmin", "t@a.a", "pw")
    response, results = _list_items(admin, f"/winupdate/items/?asset={asset.id}")
    assert response.status_code == 200
    kbs = {r["kb"] for r in results}
    assert kbs == {"KB0000001"}
    # the tombstone still exists in the DB but is not served
    assert WinupdItem.objects.filter(asset=asset, present=False).count() == 3


# ---- ingest endpoint --------------------------------------------------------


@pytest.fixture
def scoped_user_with_add(assets, db):
    """Scoped user holding view + add permissions on the extension."""
    from asset.asset_group.models import AssetGroup
    from group.models import GroupAssetScope

    user = User.objects.create_user("scopedadder", password="pw")
    group = Group.objects.create(name="winupd-scope-add-test")
    user.groups.add(group)
    visible_group = AssetGroup.objects.create(name="winupd-visible-add", user=user)
    visible_group.assets.set([InventoryBase.objects.get(id=assets[0].id)])
    GroupAssetScope.objects.create(group=group).asset_groups.set([visible_group])
    for codename in (
        "view_winupdstate",
        "view_winupditem",
        "add_winupdstate",
        "add_winupditem",
        "change_winupdstate",
        "change_winupditem",
        "delete_winupditem",
    ):
        user.user_permissions.add(Permission.objects.get(codename=codename))
    return user


def _post_ingest(user, asset_id):
    request = APIRequestFactory().post("/winupdate/ingest/", {"asset": asset_id})
    force_authenticate(request, user=user)
    return WinupdIngestView.as_view()(request)


def test_ingest_endpoint_is_asset_scoped(ingested, assets, scoped_user_with_add):
    """A scoped user cannot force-ingest (or read state of) a hidden machine;
    the 404 is identical to a nonexistent machine - no existence oracle."""
    cache.clear()
    r_hidden = _post_ingest(scoped_user_with_add, assets[1].id)
    r_missing = _post_ingest(scoped_user_with_add, 999999)
    assert r_hidden.status_code == 404
    assert r_missing.status_code == 404
    assert r_hidden.data == r_missing.data
    # visible machine -> allowed (identical report re-read is a no-op)
    r_ok = _post_ingest(scoped_user_with_add, assets[0].id)
    assert r_ok.status_code == 200
    assert r_ok.data["asset"] == assets[0].id


def test_ingest_returns_409_for_invalid_report(assets, db):
    """Expected report errors return 409 and preserve the last good snapshot."""
    cache.clear()
    admin = User.objects.create_superuser("ingest409", "i@a.a", "pw")
    asset = assets[0]
    # legacy-format section data: no REPORT_ID/REPORT_ROWS/EVENT_ID
    store_report(asset, [make_row()])

    response = _post_ingest(admin, asset.id)
    assert response.status_code == 409
    assert response.data["code"] == "invalid_report"
    state = WinupdState.objects.get(asset=asset)
    assert state.last_error
    assert state.last_report_id == ""
    assert WinupdItem.objects.filter(asset=asset).count() == 0


def test_ingest_returns_409_for_error_report(ingested, assets, db):
    """A collector ERROR report preserves the previous snapshot."""
    cache.clear()
    admin = User.objects.create_superuser("ingest409b", "j@a.a", "pw")
    asset = assets[0]
    before = WinupdItem.objects.get(asset=asset, kb="KB0000001")
    rows, _ = make_report([make_row(kb="KB0000001")], error="history bound reached")
    store_report(asset, rows)

    response = _post_ingest(admin, asset.id)
    assert response.status_code == 409
    after = WinupdItem.objects.get(asset=asset, kb="KB0000001")
    assert after.present is True
    assert after.last_seen == before.last_seen  # snapshot untouched
    state = WinupdState.objects.get(asset=asset)
    assert "history bound" in state.last_error


# ---- misc endpoint hardening -------------------------------------------------


def _load_migration_0002():
    import importlib.util
    from pathlib import Path

    path = (
        Path(__file__).resolve().parents[1]
        / "migrations"
        / "0002_strip_non_http_support_urls.py"
    )
    spec = importlib.util.spec_from_file_location("winupdate_m0002", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_migration_strips_stored_non_http_urls(db):
    """0002 blankens pre-upgrade javascript:/data: URLs even if the machine
    never reports again; http(s) URLs survive."""
    from django.apps import apps as global_apps

    asset = InventoryBase.objects.create(name="OLD-001", uuid="uuid-old-001")
    WinupdItem.objects.create(asset=asset, kb="KB0000009", support_url="javascript:alert(1)")
    WinupdItem.objects.create(asset=asset, kb="KB0000010", support_url="https://good.example/x")
    WinupdItem.objects.create(asset=asset, kb="KB0000011", support_url="data:text/html,x")

    migration = _load_migration_0002()
    migration.strip_non_http_support_urls(global_apps, None)

    assert WinupdItem.objects.get(asset=asset, kb="KB0000009").support_url == ""
    assert (
        WinupdItem.objects.get(asset=asset, kb="KB0000010").support_url
        == "https://good.example/x"
    )
    assert WinupdItem.objects.get(asset=asset, kb="KB0000011").support_url == ""


def test_malformed_asset_param_is_a_400(ingested, assets):
    """?asset=<non-numeric> is rejected instead of ignored or raising 500."""
    admin = User.objects.create_superuser("malformedadmin", "m@a.a", "pw")
    factory = APIRequestFactory()

    def _get(url):
        request = factory.get(url)
        force_authenticate(request, user=admin)
        if "/items/" in url:
            return WinupdItemViewSet.as_view({"get": "list"})(request)
        return WinupdStateViewSet.as_view({"get": "list"})(request)

    for url in ("/winupdate/items/?asset=abc", "/winupdate/machines/?asset=abc"):
        response = _get(url)
        assert response.status_code == 400, url
    response = _get(f"/winupdate/items/?asset={assets[0].id}")
    assert response.status_code == 200


def test_asset_name_ordering_is_valid(ingested):
    admin = User.objects.create_superuser("orderingadmin", "o@a.a", "pw")
    factory = APIRequestFactory()
    for view in (WinupdItemViewSet, WinupdStateViewSet):
        for ordering in ("asset_name", "-asset_name"):
            request = factory.get(f"/winupdate/?ordering={ordering}")
            force_authenticate(request, user=admin)
            response = view.as_view({"get": "list"})(request)
            assert response.status_code == 200


def test_machines_state_columns_are_orderable(ingested, assets):
    """pending_reboot/service_state/history_count/failed_count order the list."""
    admin = User.objects.create_superuser("stateordering", "s@a.a", "pw")
    factory = APIRequestFactory()
    WinupdState.objects.filter(asset=assets[0]).update(
        pending_reboot=True, service_state="Stopped", history_count=9, failed_count=7
    )
    WinupdState.objects.filter(asset=assets[1]).update(
        pending_reboot=False, service_state="Running", history_count=1, failed_count=0
    )

    def _names(ordering):
        request = factory.get("/winupdate/machines/", {"ordering": ordering})
        force_authenticate(request, user=admin)
        response = WinupdStateViewSet.as_view({"get": "list"})(request)
        assert response.status_code == 200, ordering
        return [r["asset_name"] for r in response.data["results"]]

    # False sorts before True; "Running" before "Stopped"; counts ascending
    assert _names("pending_reboot") == ["OUT-001", "IN-001"]
    assert _names("-pending_reboot") == ["IN-001", "OUT-001"]
    assert _names("service_state") == ["OUT-001", "IN-001"]
    assert _names("-service_state") == ["IN-001", "OUT-001"]
    assert _names("history_count") == ["OUT-001", "IN-001"]
    assert _names("-history_count") == ["IN-001", "OUT-001"]
    assert _names("failed_count") == ["OUT-001", "IN-001"]
    assert _names("-failed_count") == ["IN-001", "OUT-001"]


def test_invalid_ordering_falls_back_to_deterministic_default(ingested):
    admin = User.objects.create_superuser("orderingadmin2", "p@a.a", "pw")
    factory = APIRequestFactory()
    request = factory.get("/winupdate/items/", {"ordering": "'; DROP TABLE--"})
    force_authenticate(request, user=admin)
    response = WinupdItemViewSet.as_view({"get": "list"})(request)
    assert response.status_code == 200
    results = response.data["results"]
    # default ordering -date, kb, id applied (all dates equal here -> kb order)
    kbs = [r["kb"] for r in results]
    assert kbs == sorted(kbs)


def test_dashboard_requires_item_permission(ingested):
    from extensions.winupdate.views import WinupdDashboardView

    user = User.objects.create_user("stateonly", password="pw")
    user.user_permissions.add(Permission.objects.get(codename="view_winupdstate"))
    request = APIRequestFactory().get("/winupdate/dashboard/")
    force_authenticate(request, user=user)
    response = WinupdDashboardView.as_view()(request)
    assert response.status_code == 403


def test_dashboard_counts_present_items_only(ingested, assets):
    from extensions.winupdate.views import WinupdDashboardView

    asset = assets[0]
    WinupdItem.objects.filter(asset=asset, kb="KB0000002").update(present=False)
    admin = User.objects.create_superuser("dashadmin", "d@a.a", "pw")
    request = APIRequestFactory().get("/winupdate/dashboard/")
    force_authenticate(request, user=admin)
    response = WinupdDashboardView.as_view()(request)
    assert response.status_code == 200
    assert response.data["machine_count"] == 2
    total = sum(response.data["status_counts"].values())
    assert total == WinupdItem.objects.filter(present=True).count()
    # the update notice needs the installed version in every response
    assert "installed_version" in response.data


def test_dashboard_top_missing_updates(ingested, assets):
    """Top-10 missing updates: failed KBs ranked by distinct machines,
    capped at 10, empty KBs excluded, non-failed rows ignored."""
    from extensions.winupdate.views import WinupdDashboardView

    a, b = assets[0], assets[1]
    # KB1111111 failed on both machines -> rank 1 with machines=2
    WinupdItem.objects.create(
        asset=a, kb="KB1111111", title="Update A", status="Failed", date="2026-01-01"
    )
    WinupdItem.objects.create(
        asset=b, kb="KB1111111", title="Update A", status="Failed", date="2026-01-02"
    )
    # KB2222222 failed once -> rank 2
    WinupdItem.objects.create(
        asset=b, kb="KB2222222", title="Update B", status="Failed", date="2026-01-03"
    )
    # succeeded rows and empty-KB failures must not appear
    WinupdItem.objects.create(
        asset=b, kb="KB3333333", title="Update C", status="Succeeded", date="2026-01-04"
    )
    WinupdItem.objects.create(
        asset=b, kb="", title="No KB", status="Failed", date="2026-01-05"
    )
    admin = User.objects.create_superuser("topadmin", "t@a.a", "pw")
    request = APIRequestFactory().get("/winupdate/dashboard/")
    force_authenticate(request, user=admin)
    response = WinupdDashboardView.as_view()(request)
    assert response.status_code == 200
    top = response.data["top_missing"]
    kbs = [row["kb"] for row in top]
    assert kbs[0] == "KB1111111", "most-affected KB first"
    by_kb = {row["kb"]: row for row in top}
    assert by_kb["KB1111111"]["machines"] == 2
    assert "KB2222222" in by_kb
    assert by_kb["KB2222222"]["machines"] == 1
    assert "KB3333333" not in by_kb, "succeeded updates are not missing"
    assert all(row["kb"] for row in top), "empty KBs excluded"
    assert len(top) <= 10
    # deterministic ordering: machines desc, then kb asc
    ranks = [(row["machines"], row["kb"]) for row in top]
    assert ranks == sorted(ranks, key=lambda r: (-r[0], r[1]))


def test_malformed_ingest_post_is_a_400(ingested):
    cache.clear()
    admin = User.objects.create_superuser("postvalidation", "v@a.a", "pw")
    factory = APIRequestFactory()
    payloads = ({"asset": "abc"}, {"asset": -1}, {}, {"asset": []}, ["bad"])
    for payload in payloads:
        request = factory.post("/winupdate/ingest/", payload, format="json")
        force_authenticate(request, user=admin)
        response = WinupdIngestView.as_view()(request)
        assert response.status_code == 400, payload
