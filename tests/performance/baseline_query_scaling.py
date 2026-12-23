"""Baseline query-scaling benchmark for the legacy c99ef43 implementation.

This file is intentionally NOT named test_*.py: current releases must not run
these legacy assertions during normal test discovery. To reproduce the baseline,
check out c99ef43 in an isolated OCS test environment and invoke this file
explicitly with ``pytest -s tests/performance/baseline_query_scaling.py``.
Each parameter set uses fresh WinUpd section rows and fresh state rows, so the
measured sweep is a no-op rather than a delete/reinsert ingestion. Never run it
against a shared database.
"""

import json
import time
from datetime import timedelta

import pytest
from django.contrib.auth.models import User
from django.core.management import call_command
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from rest_framework.test import APIRequestFactory, force_authenticate

from asset.inventory_base.models import InventoryBase
from asset.inventory_section.models import InventorySection
from inventory.section.models import Section
from inventory.template.models import Template

from extensions.winupdate.models import WinupdItem, WinupdState
from extensions.winupdate.views import WinupdDashboardView, WinupdStateViewSet


def _item_fields():
    return {field.name for field in WinupdItem._meta.get_fields()}


def _state_fields():
    return {field.name for field in WinupdState._meta.get_fields()}


def _populate(n):
    call_command("winupdate_setup", verbosity=0)
    template = Template.objects.filter(os="WIN").first()
    section = Section.objects.get(name="WinUpd WIN", template=template)
    now = timezone.now()
    assets = [
        InventoryBase(
            name=f"PERF-{index:05d}",
            uuid=f"perf-uuid-{index:05d}",
            osname="Microsoft Windows 11 Pro",
            template=template,
        )
        for index in range(n)
    ]
    InventoryBase.objects.bulk_create(assets, batch_size=500)
    InventorySection.objects.bulk_create(
        [InventorySection(base=asset, template_section=section) for asset in assets],
        batch_size=500,
    )

    state_fields = _state_fields()
    states = []
    for asset in assets:
        values = {
            "asset": asset,
            "last_scan": now + timedelta(hours=1),
            "history_count": 25,
        }
        if "inventory_last_update" in state_fields:
            values["inventory_last_update"] = asset.last_update
        if "last_report_id" in state_fields:
            values["last_report_id"] = "00000000-0000-0000-0000-000000000000"
        states.append(WinupdState(**values))
    WinupdState.objects.bulk_create(states, batch_size=500)

    item_fields = _item_fields()
    items = []
    for asset in assets:
        for index in range(25):
            values = {
                "asset": asset,
                "kb": f"KB{index:07d}",
                "title": f"Performance update {index}",
                "date": "2026-12-23T13:03:39.000Z",
                "operation": "Installation",
                "status": "Failed" if index == 0 else "Succeeded",
                "result_code": "1" if index == 0 else "2",
                "source": "history",
                "description": "x" * 200,
            }
            if "present" in item_fields:
                values["present"] = True
            if "event_id" in item_fields:
                values["event_id"] = f"{asset.id:016x}{index:048x}"
            if "report_id" in item_fields:
                values["report_id"] = "00000000-0000-0000-0000-000000000000"
            items.append(WinupdItem(**values))
    WinupdItem.objects.bulk_create(items, batch_size=500)
    return assets


def _measure(view, request):
    force_authenticate(request, user=User.objects.filter(is_superuser=True).first())
    started = time.perf_counter()
    with CaptureQueriesContext(connection) as queries:
        response = view(request)
        response.render()
    elapsed = time.perf_counter() - started
    return {
        "status": response.status_code,
        "queries": len(queries),
        "elapsed_ms": round(elapsed * 1000, 2),
        "response_bytes": len(response.content),
    }


@pytest.mark.parametrize("n", [10, 100, 500])
def test_query_scaling(db, n):
    _populate(n)
    User.objects.create_superuser("perf-admin", "perf@example.invalid", "pw")
    factory = APIRequestFactory()

    machines = _measure(
        WinupdStateViewSet.as_view({"get": "list"}),
        factory.get("/winupdate/machines/", {"limit": 100}),
    )
    dashboard = _measure(
        WinupdDashboardView.as_view(), factory.get("/winupdate/dashboard/")
    )
    result = {"assets": n, "items": n * 25, "machines": machines, "dashboard": dashboard}
    print("PERF_RESULT " + json.dumps(result, sort_keys=True))


def test_no_sweep_ceiling(db, monkeypatch):
    from extensions.winupdate import views

    _populate(500)
    User.objects.create_superuser("perf-admin", "perf@example.invalid", "pw")
    monkeypatch.setattr(
        views, "_visible_assets_with_section", lambda request: InventoryBase.objects.none()
    )
    factory = APIRequestFactory()
    machines = _measure(
        WinupdStateViewSet.as_view({"get": "list"}),
        factory.get("/winupdate/machines/", {"limit": 100}),
    )
    dashboard = _measure(
        WinupdDashboardView.as_view(), factory.get("/winupdate/dashboard/")
    )
    print(
        "PERF_NO_SWEEP "
        + json.dumps({"assets": 500, "machines": machines, "dashboard": dashboard}, sort_keys=True)
    )
