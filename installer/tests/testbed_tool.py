#!/usr/bin/env python3
"""Seeding helper for the installer self-tests (installer/tests/).

Runs inside an isolated testbed's Django environment (the testbed env.sh is
sourced by the caller) and creates the "prior installation" state that the
upgrade-recovery scenario needs: one asset, one WinupdState row, one
WinupdItem row and the winupdateIngest scheduler row.

Usage: testbed_tool.py seed
"""

import datetime
import os
import sys

backend_dir = os.environ["WINUPDATE_TESTBED_DIR"]
sys.path.insert(0, backend_dir)
os.environ.setdefault("DJANGO_SETTINGS_MODULE", "ocsinventory_backend.settings")
os.chdir(backend_dir)

import django  # noqa: E402

django.setup()

from django.apps import apps  # noqa: E402
from django.utils import timezone  # noqa: E402


def seed():
    InventoryBase = apps.get_model("inventory_base", "InventoryBase")
    Scheduler = apps.get_model("scheduler", "Scheduler")
    WinupdState = apps.get_model("winupdate", "WinupdState")
    WinupdItem = apps.get_model("winupdate", "WinupdItem")

    asset = InventoryBase.objects.create(
        name="installer-test-asset",
        serial="SN-INSTALLER-TEST",
        osname="Microsoft Windows 11",
        uuid="uuid-installer-test",
        # skips the automation rule engine on save (same as core conftest)
        is_template_forced=True,
    )
    state = WinupdState.objects.create(
        asset=asset,
        last_search=timezone.make_aware(datetime.datetime(2026, 1, 2, 3, 4, 5)),
        last_install=timezone.make_aware(datetime.datetime(2026, 1, 2, 3, 6, 5)),
        pending_reboot=True,
        service_state="Running",
        history_count=7,
        succeeded_count=5,
        failed_count=2,
        last_scan=timezone.make_aware(datetime.datetime(2026, 1, 2, 3, 5, 0)),
        last_error="",
    )
    item = WinupdItem.objects.create(
        asset=asset,
        kb="KB5001234",
        title="Installer Test Update",
        date="2026-01-02T03:00:00",
        operation="Installation",
        status="Succeeded",
        result_code="0",
        support_url="https://example.com/kb5001234",
        description="seeded by the installer self-test",
        source="history",
    )
    # update_or_create: the current winupdate_setup already provisions this
    # row, so the seed marks it with a distinguishable prior description
    # instead of creating a duplicate name.
    scheduler, _ = Scheduler.objects.update_or_create(
        name="winupdateIngest",
        defaults={
            "description": "prior scheduler description",
            "active": True,
            "recurrence": "hourly",
            "is_protected": False,
        },
    )
    print(
        f"seeded asset={asset.pk} state={state.pk} item={item.pk} "
        f"scheduler={scheduler.pk}"
    )


if __name__ == "__main__":
    if len(sys.argv) != 2 or sys.argv[1] != "seed":
        print(__doc__)
        sys.exit(2)
    seed()
