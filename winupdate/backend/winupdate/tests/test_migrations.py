"""Tests for migration 0003 (report identity schema + deterministic backfill).

0003 is loaded by file path because Python module names cannot start with a
digit. The backfill is pinned to the shared contract reference through the
known-answer vectors in tests/report_factory.py.
"""

import importlib.util
from pathlib import Path

import pytest

from asset.inventory_base.models import InventoryBase
from extensions.winupdate.models import WinupdItem
from extensions.winupdate.tests.report_factory import assign_event_ids

MIGRATION_PATH = (
    Path(__file__).resolve().parents[1]
    / "migrations"
    / "0003_report_identity_upsert.py"
)


def _load_migration_0003():
    spec = importlib.util.spec_from_file_location("winupdate_m0003", MIGRATION_PATH)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_migration_orders_backfill_before_unique_constraint():
    migration = _load_migration_0003()
    kinds = [type(op).__name__ for op in migration.Migration.operations]
    assert "RunPython" in kinds
    assert "AddConstraint" in kinds
    assert kinds.index("RunPython") < kinds.index("AddConstraint")


def test_backfill_assigns_contract_event_ids_deterministically(db):
    from django.apps import apps as global_apps

    asset = InventoryBase.objects.create(name="MIG-001", uuid="uuid-mig-001")
    classic = [
        {
            "source": "history",
            "kb": "KB5031354",
            "date": "2023-10-12T18:04:12",
            "operation": "Installation",
            "title": "Cumulative update",
        },
        # identical twin: occurrence counting must give a distinct ID
        {
            "source": "history",
            "kb": "KB5031354",
            "date": "2023-10-12T18:04:12",
            "operation": "Installation",
            "title": "Cumulative update",
        },
        {
            "source": "history",
            "kb": "KB5005463",
            "date": "2023-09-12T10:00:00",
            "operation": "Installation",
            "title": "Other update",
        },
    ]
    for row in classic:
        WinupdItem.objects.create(asset=asset, **row)

    migration = _load_migration_0003()
    migration.backfill_event_ids(global_apps, None)

    items = list(WinupdItem.objects.filter(asset=asset).order_by("id"))
    expected = assign_event_ids(classic)
    assert [item.event_id for item in items] == expected
    assert len({item.event_id for item in items}) == 3  # distinct despite the twin
    # legacy-epoch marker: backfilled rows keep report_id=""
    assert all(item.report_id == "" for item in items)
    assert all(item.present for item in items)

    # deterministic: nulling and re-running yields the same IDs
    WinupdItem.objects.filter(asset=asset).update(event_id=None)
    migration.backfill_event_ids(global_apps, None)
    again = list(WinupdItem.objects.filter(asset=asset).order_by("id"))
    assert [item.event_id for item in again] == expected


def test_backfill_is_scoped_per_asset(db):
    """Occurrence counting restarts per asset: the same event on two machines
    gets the same EVENT_ID (identity is per asset + event)."""
    from django.apps import apps as global_apps

    a1 = InventoryBase.objects.create(name="MIG-A", uuid="uuid-mig-a")
    a2 = InventoryBase.objects.create(name="MIG-B", uuid="uuid-mig-b")
    row = {
        "source": "history",
        "kb": "KB5031354",
        "date": "2023-10-12T18:04:12",
        "operation": "Installation",
        "title": "Cumulative update",
    }
    WinupdItem.objects.create(asset=a1, **row)
    WinupdItem.objects.create(asset=a2, **row)

    migration = _load_migration_0003()
    migration.backfill_event_ids(global_apps, None)

    id1 = WinupdItem.objects.get(asset=a1).event_id
    id2 = WinupdItem.objects.get(asset=a2).event_id
    assert id1 == id2 == assign_event_ids([row])[0]


def test_schema_has_unique_constraint_and_indexes(db):
    constraint_names = {
        constraint.name for constraint in WinupdItem._meta.constraints
    }
    assert "winupdate_item_asset_event_uniq" in constraint_names
    index_fields = {tuple(index.fields) for index in WinupdItem._meta.indexes}
    assert ("asset", "present") in index_fields
    assert ("present", "last_seen") in index_fields
    # S3: matches the default items-list filter/order (present, -date, kb, id)
    assert ("present", "-date", "kb", "id") in index_fields
    state_fields = {field.name for field in WinupdItem._meta.get_fields()}
    assert {"event_id", "report_id", "present"} <= state_fields


def test_backfill_streams_large_tables_with_bounded_flushes(db):
    """S2: the backfill handles many rows across assets (keyset pages +
    bounded write flushes) and stays deterministic and correct."""
    from django.apps import apps as global_apps

    assets = [
        InventoryBase.objects.create(name=f"MIG-S{i}", uuid=f"uuid-mig-s{i}")
        for i in range(3)
    ]
    classic = []
    for asset in assets:
        for index in range(200):
            row = {
                "source": "history",
                "kb": f"KB{index:07d}",
                "date": "2023-10-12T18:04:12",
                "operation": "Installation",
                "title": f"Update {index}",
            }
            classic.append((asset, row))
            WinupdItem.objects.create(asset=asset, **row)
        # an identical twin per asset (occurrence counting)
        twin = dict(classic[-1][1])
        classic.append((asset, twin))
        WinupdItem.objects.create(asset=asset, **twin)

    migration = _load_migration_0003()
    assert migration.MIGRATION_PAGE > 0 and migration.MIGRATION_FLUSH > 0
    migration.backfill_event_ids(global_apps, None)

    for asset in assets:
        rows = [row for a, row in classic if a is asset]
        expected = assign_event_ids(rows)
        items = list(WinupdItem.objects.filter(asset=asset).order_by("id"))
        assert [item.event_id for item in items] == expected
        assert len({item.event_id for item in items}) == len(items)


def test_unique_constraint_rejects_duplicate_asset_event(db):
    from django.db import IntegrityError, transaction

    asset = InventoryBase.objects.create(name="MIG-U", uuid="uuid-mig-u")
    WinupdItem.objects.create(asset=asset, kb="KB1", event_id="a" * 64)
    with pytest.raises(IntegrityError):
        with transaction.atomic():
            WinupdItem.objects.create(asset=asset, kb="KB2", event_id="a" * 64)
    # a different asset may reuse the same event id
    other = InventoryBase.objects.create(name="MIG-U2", uuid="uuid-mig-u2")
    WinupdItem.objects.create(asset=other, kb="KB1", event_id="a" * 64)
