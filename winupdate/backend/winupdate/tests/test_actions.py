"""Tests for the on-demand scan/install actions.

Covers: package/action/result creation inside the WinUpd namespace,
validation bounds, ownership-verified deletion, result aggregation,
API permissions and per-asset scope enforcement.
"""

import pytest
from django.contrib.auth.models import Permission, User
from rest_framework.test import APIRequestFactory, force_authenticate

from asset.inventory_base.models import InventoryBase
from deployment.package.models import Package
from deployment.result.models import Result
from extensions.winupdate import deployment
from extensions.winupdate.deployment import (
    PACKAGE_NAME_PREFIX,
    create_action,
    delete_action,
    result_summary,
)
from extensions.winupdate.models import WinupdAction
from extensions.winupdate.views import WinupdActionViewSet

MAX_TARGETS = deployment.MAX_ACTION_TARGETS


@pytest.fixture
def admin(db):
    return User.objects.create_superuser("actionadmin", "a@a.a", "pw")


@pytest.fixture
def user(db):
    u = User.objects.create_user("actionuser", "u@a.a", "pw")
    for codename in ("view_winupdaction", "add_winupdaction", "delete_winupdaction"):
        u.user_permissions.add(Permission.objects.get(codename=codename))
    return u


@pytest.fixture
def assets(db):
    return [
        InventoryBase.objects.create(name=f"ACT-{i:03}", uuid=f"uuid-act-{i}")
        for i in range(1, 4)
    ]


def _request(method, url, user, data=None):
    factory = APIRequestFactory()
    request = getattr(factory, method)(url, data, format="json")
    force_authenticate(request, user=user)
    return request


def _post(user, payload):
    return WinupdActionViewSet.as_view({"post": "create"})(
        _request("post", "/winupdate/actions/", user, payload)
    )


def _list(user):
    return WinupdActionViewSet.as_view({"get": "list"})(
        _request("get", "/winupdate/actions/", user)
    )


def _delete(user, pk):
    return WinupdActionViewSet.as_view({"delete": "destroy"})(
        _request("delete", f"/winupdate/actions/{pk}/", user), pk=pk
    )


# --- service layer ---


class TestCreateAction:
    def test_scan_creates_namespaced_package(self, admin, assets):
        action = create_action("scan", [assets[0].id, assets[1].id], user=admin)
        assert action.kind == "scan"
        assert action.asset_ids == sorted([assets[0].id, assets[1].id])
        package = Package.objects.get(pk=action.package_id)
        assert package.name.startswith(PACKAGE_NAME_PREFIX)
        assert package.target_os == "WIN"
        kinds = {}
        for a in package.actions_list.all().order_by("priority"):
            kinds[a.action_type] = a
        assert set(kinds) == {"STORE", "EXEC"}
        assert kinds["STORE"].command == deployment.WINUPD_STAGE_DIR
        assert kinds["EXEC"].command.endswith("-Mode scan")
        assert kinds["EXEC"].command.startswith("powershell")
        assert len(kinds["EXEC"].command) <= deployment.COMMAND_BUDGET
        assert kinds["STORE"].file.name  # script stored via FileManager
        results = Result.objects.filter(package=package)
        assert results.count() == 2
        assert set(results.values_list("status", flat=True)) == {1}
        assert set(results.values_list("asset_id", flat=True)) == {
            assets[0].id,
            assets[1].id,
        }

    def test_install_mode_in_exec_command(self, admin, assets):
        action = create_action("install", [assets[0].id], user=admin)
        command = Package.objects.get(pk=action.package_id).actions_list.get(
            action_type="EXEC"
        ).command
        assert command.endswith("-Mode install")

    def test_dedupes_and_sorts_targets(self, admin, assets):
        action = create_action(
            "scan", [assets[2].id, assets[0].id, assets[2].id], user=admin
        )
        assert action.asset_ids == [assets[0].id, assets[2].id]

    def test_invalid_kind(self, admin, assets):
        from rest_framework.exceptions import ValidationError

        with pytest.raises(ValidationError):
            create_action("reboot", [assets[0].id], user=admin)

    def test_empty_targets(self, admin):
        from rest_framework.exceptions import ValidationError

        with pytest.raises(ValidationError):
            create_action("scan", [], user=admin)

    def test_too_many_targets(self, admin, assets):
        from rest_framework.exceptions import ValidationError

        with pytest.raises(ValidationError):
            create_action("scan", [assets[0].id] * (MAX_TARGETS + 1), user=admin)

    def test_unknown_asset(self, admin):
        from rest_framework.exceptions import ValidationError

        with pytest.raises(ValidationError):
            create_action("scan", [999999], user=admin)

    def test_non_integer_target(self, admin):
        from rest_framework.exceptions import ValidationError

        with pytest.raises(ValidationError):
            create_action("scan", ["abc"], user=admin)

    def test_failure_leaves_no_orphan_core_rows(self, admin, assets):
        from rest_framework.exceptions import ValidationError

        before_packages = Package.objects.count()
        before_results = Result.objects.count()
        with pytest.raises(ValidationError):
            create_action("scan", [assets[0].id, 999999], user=admin)
        assert Package.objects.count() == before_packages
        assert Result.objects.count() == before_results
        assert WinupdAction.objects.count() == 0


class TestDeleteAction:
    def test_delete_removes_package_results_and_action(self, admin, assets):
        action = create_action("scan", [a.id for a in assets], user=admin)
        package_id = action.package_id
        assert Package.objects.filter(pk=package_id).exists()
        assert Result.objects.filter(package_id=package_id).count() == 3
        delete_action(action)
        assert not Package.objects.filter(pk=package_id).exists()
        assert not Result.objects.filter(package_id=package_id).exists()
        assert not WinupdAction.objects.exists()

    def test_delete_refuses_foreign_package(self, admin, assets):
        action = create_action("scan", [assets[0].id], user=admin)
        package = Package.objects.get(pk=action.package_id)
        package.name = "SomeOther extension package"
        package.save(update_fields=["name"])
        with pytest.raises(ValueError):
            delete_action(action)
        # nothing was deleted on refusal
        assert Package.objects.filter(pk=package.pk).exists()
        assert WinupdAction.objects.filter(pk=action.pk).exists()

    def test_delete_survives_missing_package(self, admin, assets):
        action = create_action("scan", [assets[0].id], user=admin)
        Package.objects.get(pk=action.package_id).delete()
        delete_action(action)  # cascade already removed the action row's pkg
        assert not WinupdAction.objects.exists()


class TestResultSummary:
    def test_status_bucketing(self, admin, assets):
        action = create_action("scan", [a.id for a in assets], user=admin)
        rows = Result.objects.filter(package_id=action.package_id)
        rows.filter(asset_id=assets[0].id).update(status=0)
        rows.filter(asset_id=assets[1].id).update(status=3)
        # assets[2] stays status 1 (pending)
        summary = result_summary(action)
        assert summary == {
            "success": 1,
            "pending": 1,
            "error": 1,
            "total": 3,
        }

    def test_no_package(self, admin, assets):
        action = WinupdAction.objects.create(kind="scan", asset_ids=[1])
        assert result_summary(action)["total"] == 0


# --- API layer ---


@pytest.fixture(autouse=True)
def _clear_throttle_cache():
    # the action endpoint is throttled (10/min); the API tests would
    # otherwise trip the shared throttle cache and fail with 429
    from django.core.cache import cache

    cache.clear()
    yield
    cache.clear()


class TestActionAPI:
    def test_create_and_list(self, user, assets):
        response = _post(user, {"kind": "scan", "asset_ids": [assets[0].id]})
        assert response.status_code == 201
        data = response.data
        assert data["kind"] == "scan"
        assert data["result_summary"]["pending"] == 1
        assert data["created_by_name"] == "actionuser"
        listing = _list(user)
        assert listing.status_code == 200
        rows = listing.data["results"]
        assert len(rows) == 1
        assert rows[0]["result_summary"]["total"] == 1

    def test_create_requires_add_permission(self, db, assets):
        reader = User.objects.create_user("readonly", "r@a.a", "pw")
        reader.user_permissions.add(
            Permission.objects.get(codename="view_winupdaction")
        )
        response = _post(reader, {"kind": "scan", "asset_ids": [assets[0].id]})
        assert response.status_code == 403
        assert WinupdAction.objects.count() == 0

    def test_list_requires_view_permission(self, db):
        nobody = User.objects.create_user("nop", "n@a.a", "pw")
        response = _list(nobody)
        assert response.status_code == 403

    def test_validation_errors_surface_as_400(self, user, assets):
        for payload in (
            {"kind": "reboot", "asset_ids": [assets[0].id]},
            {"kind": "scan", "asset_ids": []},
            {"kind": "scan", "asset_ids": ["x"]},
            {"kind": "scan", "asset_ids": [999999]},
            {"kind": "scan"},
        ):
            response = _post(user, payload)
            assert response.status_code == 400, payload

    def test_delete_via_api(self, user, assets):
        action = _post(user, {"kind": "install", "asset_ids": [assets[0].id]}).data
        response = _delete(user, action["id"])
        assert response.status_code == 204
        assert not WinupdAction.objects.exists()
        assert not Package.objects.filter(pk=action["package"]).exists()

    def test_delete_requires_delete_permission(self, db, assets):
        creator = User.objects.create_user("creator", "c@a.a", "pw")
        for codename in ("view_winupdaction", "add_winupdaction"):
            creator.user_permissions.add(
                Permission.objects.get(codename=codename)
            )
        action = _post(creator, {"kind": "scan", "asset_ids": [assets[0].id]}).data
        response = _delete(creator, action["id"])
        assert response.status_code == 403
        assert WinupdAction.objects.filter(pk=action["id"]).exists()

    def test_patch_and_put_are_not_routed(self, admin, assets):
        # admin holds every permission, so the 405 can only come from the
        # method not being routed (a permission-denied would be 403)
        action = _post(admin, {"kind": "scan", "asset_ids": [assets[0].id]}).data
        request = APIRequestFactory().patch(
            f"/winupdate/actions/{action['id']}/", {"kind": "install"}, format="json"
        )
        force_authenticate(request, user=admin)
        response = WinupdActionViewSet.as_view({"patch": "partial_update"})(
            request, pk=action["id"]
        )
        assert response.status_code == 405
