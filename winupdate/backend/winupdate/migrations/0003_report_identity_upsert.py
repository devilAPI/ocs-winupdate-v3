"""Report identity + upsert/tombstone schema, with deterministic backfill.

Adds the shared collector/report contract columns:
- WinupdState.last_report_id / inventory_last_update (staleness + no-op
  detection for complete-report ingestion);
- WinupdItem.event_id / report_id / present (stable event identity,
  tombstones) with a unique (asset, event_id) constraint and supporting
  indexes, including (present, -date, kb, id) matching the default items
  list filter/order.

Existing rows are backfilled with EVENT_IDs computed with the contract
algorithm (base64(UTF-8) of SOURCE, KB, DATE, OPERATION, TITLE in that
order, '.'-joined; occurrence counted per asset starting at 1; lowercase hex
SHA256 of '<base>.<occurrence>'). The base is computed from the STORED field
values, which ingestion caps (kb 32, title 512, date 64, operation 32,
source 16 chars).

Identity-epoch note: the pre-contract collector emitted DATE as local
ToString('s') while current collectors emit UTC ISO, so backfilled IDs
generally cannot match the first post-upgrade report even for the same
logical event. Such rows keep report_id="" (legacy epoch) and are replaced
cleanly by the one-time identity-epoch boundary on the first valid report
applied per asset (see ingestion._upsert_events); the accompanying
first_seen reset is one-time and unavoidable.

The backfill uses keyset pages and bounded write flushes. Row payloads are
bounded; occurrence counting still requires O(distinct identities on the
largest asset), which is explicitly not a constant-memory guarantee.

LIVE-WRITER FENCE (coordination note for main/installer; no code change
here): while 0003 runs, winupdate ingestion writers must be stopped -
disable the winupdateIngest scheduler row and avoid agent inventory
contacts for winupdate assets - because the backfill rewrites event_id on
live rows and the unique (asset, event_id) constraint is added afterwards.
The installer's snapshot/rollback covers the scheduler row and the
extension tables; run `migrate` only with writers fenced.

Generated on the isolated rig testbed (Django 6.1.4 makemigrations) and
hand-extended with the streaming backfill; the RunPython sits before the
unique constraint so every existing row has a distinct (asset, event_id)
by construction when the constraint is added.
"""

import base64
import hashlib
from collections import defaultdict

from django.db import migrations, models

IDENTITY_FIELDS = ("source", "kb", "date", "operation", "title")
# Keyset page size and write-flush bound for the backfill.
MIGRATION_PAGE = 500
MIGRATION_FLUSH = 500


def backfill_event_ids(apps, schema_editor):
    """Assign contract EVENT_IDs to all pre-report rows, deterministically.

    Streams each asset's rows in keyset (id) pages and flushes bulk_update
    in bounded batches. Only row payloads are page-bounded; the occurrence
    map grows with distinct identities on the current asset. Identical rows
    are indistinguishable, so occurrence order within one
    asset does not matter for the resulting SET of IDs; rows are processed
    in id order to keep the assignment reproducible. Occurrence state is
    kept per asset (one asset's distinct bases at a time).
    """
    WinupdItem = apps.get_model("winupdate", "WinupdItem")
    last_asset_id = 0
    while True:
        asset_ids = list(
            WinupdItem.objects.filter(asset_id__gt=last_asset_id)
            .order_by("asset_id")
            .values_list("asset_id", flat=True)
            .distinct()[:2000]
        )
        if not asset_ids:
            break
        last_asset_id = asset_ids[-1]
        for asset_id in asset_ids:
            occurrences = defaultdict(int)
            last_id = 0
            pending = []
            while True:
                page = list(
                    WinupdItem.objects.filter(
                        asset_id=asset_id, id__gt=last_id
                    )
                    .order_by("id")
                    .only("id", "event_id", *IDENTITY_FIELDS)[:MIGRATION_PAGE]
                )
                if not page:
                    break
                last_id = page[-1].id
                for item in page:
                    base = ".".join(
                        base64.b64encode(
                            str(getattr(item, field) or "").encode("utf-8")
                        ).decode("ascii")
                        for field in IDENTITY_FIELDS
                    )
                    occurrences[base] += 1
                    item.event_id = hashlib.sha256(
                        f"{base}.{occurrences[base]}".encode("ascii")
                    ).hexdigest()
                    pending.append(item)
                if len(pending) >= MIGRATION_FLUSH:
                    WinupdItem.objects.bulk_update(
                        pending, ["event_id"], batch_size=MIGRATION_FLUSH
                    )
                    pending = []
            if pending:
                WinupdItem.objects.bulk_update(
                    pending, ["event_id"], batch_size=MIGRATION_FLUSH
                )


class Migration(migrations.Migration):

    dependencies = [
        ("inventory_base", "0002_view_all_assets"),
        ("winupdate", "0002_strip_non_http_support_urls"),
    ]

    operations = [
        migrations.AddField(
            model_name="winupditem",
            name="event_id",
            field=models.CharField(
                blank=True, default=None, max_length=64, null=True
            ),
        ),
        migrations.AddField(
            model_name="winupditem",
            name="present",
            field=models.BooleanField(default=True),
        ),
        migrations.AddField(
            model_name="winupditem",
            name="report_id",
            field=models.CharField(blank=True, default="", max_length=36),
        ),
        migrations.AddField(
            model_name="winupdstate",
            name="inventory_last_update",
            field=models.DateTimeField(blank=True, null=True),
        ),
        migrations.AddField(
            model_name="winupdstate",
            name="last_report_id",
            field=models.CharField(blank=True, default="", max_length=36),
        ),
        migrations.AddField(
            model_name="winupdstate",
            name="inventory_section_generation",
            field=models.BigIntegerField(blank=True, null=True),
        ),
        migrations.CreateModel(
            name="WinupdWorkerClaim",
            fields=[
                (
                    "key",
                    models.CharField(
                        max_length=64, primary_key=True, serialize=False
                    ),
                ),
                ("owner_token", models.UUIDField()),
                ("heartbeat", models.DateTimeField()),
            ],
            options={"ordering": ["key"]},
        ),
        migrations.AddIndex(
            model_name="winupditem",
            index=models.Index(
                fields=["asset", "present"], name="winupdate_w_asset_i_8430f2_idx"
            ),
        ),
        migrations.AddIndex(
            model_name="winupditem",
            index=models.Index(
                fields=["present", "last_seen"], name="winupdate_w_present_eb2c53_idx"
            ),
        ),
        migrations.AddIndex(
            model_name="winupditem",
            index=models.Index(
                fields=["present", "-date", "kb", "id"],
                name="winupdate_w_present_3ac3b4_idx",
            ),
        ),
        # Backfill BEFORE the unique constraint: every existing row gets a
        # distinct (asset, event_id) by construction.
        migrations.RunPython(backfill_event_ids, migrations.RunPython.noop),
        migrations.AddConstraint(
            model_name="winupditem",
            constraint=models.UniqueConstraint(
                fields=("asset", "event_id"), name="winupdate_item_asset_event_uniq"
            ),
        ),
    ]
