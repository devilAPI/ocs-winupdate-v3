"""Test helpers: build complete collector reports per the shared contract.

Not a test module (pytest only collects test_*.py). The event identity
algorithm here mirrors the shared collector/report contract reference
(tests/contract/event_identity.py in the repo root); the known-answer
vectors below are generated with that reference over its fixtures and pin
this helper to the contract.
"""

import base64
import hashlib
import uuid
from collections import defaultdict

IDENTITY_FIELDS = ("source", "kb", "date", "operation", "title")

# Known-answer vectors: tests/contract/event_identity.py run over
# tests/contract/event_fixtures.json (repo root, shared contract artifacts).
# Row 4 differs from rows 1-2 only by STATUS, which is not part of the
# identity, so it takes occurrence 3 of the same base.
CONTRACT_FIXTURES = [
    {
        "source": "history",
        "kb": "KB5031354",
        "date": "2026-12-23T13:03:39.000Z",
        "operation": "Installation",
        "title": "Cumulative 😀 update | test",
    },
    {
        "source": "history",
        "kb": "KB5031354",
        "date": "2026-12-23T13:03:39.000Z",
        "operation": "Installation",
        "title": "Cumulative 😀 update | test",
    },
    {
        "source": "hotfix",
        "kb": "",
        "date": "",
        "operation": "Installation",
        "title": "Hotfix without KB",
    },
    {
        "source": "history",
        "kb": "KB5031354",
        "date": "2026-12-23T13:03:39.000Z",
        "operation": "Installation",
        "title": "Cumulative 😀 update | test",
        "status": "Succeeded",
    },
]
CONTRACT_EVENT_IDS = [
    "879abef73adcf93d9c8f620d35f94815e8e3b444fa0ae1b03595f839892f589d",
    "d411388ce98b6b7e52d3c42bdda87a04190d21c2b39977f8bc2a93f5f38c9521",
    "38099ff73a56cfb459f097076c589e8e70eaca14fa297ff607b698e95dd462a0",
    "9560ba4a7c0803f6c9d93c90b62fc3e0aef8f5f204f33923b38751954b5d7c81",
]


def event_base(row):
    return ".".join(
        base64.b64encode(str(row.get(k) or "").encode("utf-8")).decode("ascii")
        for k in IDENTITY_FIELDS
    )


def event_id(base, occurrence):
    return hashlib.sha256(f"{base}.{occurrence}".encode("ascii")).hexdigest()


def assign_event_ids(rows):
    """Contract EVENT_IDs for rows, in row order (occurrence per base)."""
    occurrences = defaultdict(int)
    ids = []
    for row in rows:
        base = event_base(row)
        occurrences[base] += 1
        ids.append(event_id(base, occurrences[base]))
    return ids


def make_row(**overrides):
    """One classic 14-field collector row (lowercase payload keys)."""
    row = {
        "kb": "KB5031354",
        "title": "2023-10 Cumulative Update for Windows 11",
        "date": "2023-10-12T18:04:12",
        "operation": "Installation",
        "status": "Succeeded",
        "result_code": "2",
        "support_url": "https://support.microsoft.com/",
        "description": "Cumulative update",
        "source": "history",
        "last_search": "2023-12-23T10:00:00",
        "last_install": "2023-10-12T18:05:00",
        "pending_reboot": "False",
        "service_state": "Running",
        "error": "",
    }
    row.update(overrides)
    return row


def state_only_row(**overrides):
    """The collector's zero-event marker row (source=none)."""
    row = make_row(
        kb="",
        title="",
        date="",
        operation="",
        status="",
        result_code="",
        support_url="",
        description="",
        source="none",
    )
    row.update(overrides)
    return row


def make_report(rows, report_id=None, error=None):
    """Stamp REPORT_ID / REPORT_ROWS / EVENT_ID onto classic rows.

    Returns (rows, report_id). When `error` is not None it is stamped on
    every row, like the collector does once ERROR is final.
    """
    report_id = report_id or str(uuid.uuid4())
    stamped = [dict(row) for row in rows]
    if error is not None:
        for row in stamped:
            row["error"] = error
    ids = assign_event_ids(stamped)
    total = str(len(stamped))
    for row, eid in zip(stamped, ids):
        row["report_id"] = report_id
        row["report_rows"] = total
        row["event_id"] = eid
    return stamped, report_id


def store_report(asset, rows):
    """Replace the asset's stored WinUpd section rows with the given report.

    Mimics what the agent + core collection endpoint persist: one
    InventorySection per row, one InventoryField per template field.
    Requires winupdate_setup to have run and the asset to have a template.
    """
    from asset.inventory_field.models import InventoryField
    from asset.inventory_section.models import InventorySection
    from inventory.field.models import Field
    from inventory.section.models import Section

    from extensions.winupdate.ingestion import FIELD_KEYS, SECTION_NAME

    section = Section.objects.get(name=SECTION_NAME, template=asset.template)
    field_map = {f.name: f for f in Field.objects.filter(section=section)}
    key_to_name = {value: key for key, value in FIELD_KEYS.items()}
    InventorySection.objects.filter(
        base=asset, template_section=section
    ).delete()
    for row in rows:
        inv_section = InventorySection.objects.create(
            base=asset, template_section=section
        )
        fields = [
            InventoryField(
                inventory_section=inv_section,
                template_field=field_map[key_to_name[key]],
                value=value,
            )
            for key, value in row.items()
            if key in key_to_name
        ]
        InventoryField.objects.bulk_create(fields)
