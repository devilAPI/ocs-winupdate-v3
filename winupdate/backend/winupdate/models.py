"""Models for the winupdate extension.

The collector (see collector.ps1 / winupdate_setup.py) reports the machine's
Windows Update state as JSON rows through the v3 template-section system;
ingestion.py turns them into WinupdState + WinupdItem rows.

Report identity (shared collector/report contract):
- every collector execution emits one REPORT_ID (lowercase UUID) and
  REPORT_ROWS (total emitted row count) on every row;
- every row carries an EVENT_ID (64 lowercase hex SHA256) that is stable
  across reports for the same logical event.

WinupdItem rows are upserted by (asset, event_id): an event that disappears
from a complete report becomes a tombstone (present=False) and vanishes from
the current APIs/counts; a reappearing event reuses its row and keeps its
original first_seen. last_seen only changes when the event is present in an
applied report. report_id records the most recent report that wrote the row
(created, updated or tombstoned it).
"""

from deployment.package.models import Package as _CorePackage
from django.db import models

STATUS_SUCCEEDED = "Succeeded"
STATUS_FAILED = "Failed"


class WinupdState(models.Model):
    """Per-machine Windows Update state (last scan/install, service, reboot)."""

    asset = models.OneToOneField(
        "inventory_base.InventoryBase",
        on_delete=models.CASCADE,
        related_name="winupdate_state",
    )
    last_search = models.DateTimeField(null=True, blank=True)
    last_install = models.DateTimeField(null=True, blank=True)
    pending_reboot = models.BooleanField(default=False)
    service_state = models.CharField(max_length=64, blank=True, default="")
    history_count = models.IntegerField(default=0)
    succeeded_count = models.IntegerField(default=0)
    failed_count = models.IntegerField(default=0)
    last_scan = models.DateTimeField(null=True, blank=True)
    last_error = models.TextField(blank=True, default="")
    # ID of the last successfully applied complete report; identical reports
    # (same REPORT_ID re-read) are no-ops.
    last_report_id = models.CharField(max_length=36, blank=True, default="")
    # asset.last_update captured when the last report was applied; staleness
    # compares against it (plus last_error), not against ingestion wall time.
    inventory_last_update = models.DateTimeField(null=True, blank=True)
    # Max(InventorySection.id) observed with the applied report. Core advances
    # asset.last_update before replacing sections; comparing this generation
    # prevents an old report read during that window from being marked fresh.
    inventory_section_generation = models.BigIntegerField(null=True, blank=True)

    class Meta:
        ordering = ["-last_scan"]

    def __str__(self):
        return f"winupdate state of asset #{self.asset_id}"


class WinupdItem(models.Model):
    """One Windows Update history entry (or installed hotfix) per machine."""

    asset = models.ForeignKey(
        "inventory_base.InventoryBase",
        on_delete=models.CASCADE,
        related_name="winupdate_items",
    )
    kb = models.CharField(max_length=32, blank=True, default="")
    title = models.CharField(max_length=512, blank=True, default="")
    # ISO 8601 UTC string emitted by the current collector. Legacy local
    # values are replaced at the one-time identity-epoch boundary. The common
    # UTC format keeps lexicographic '-date' ordering chronological.
    date = models.CharField(max_length=64, blank=True, default="")
    operation = models.CharField(max_length=32, blank=True, default="")
    status = models.CharField(max_length=32, blank=True, default="")
    result_code = models.CharField(max_length=8, blank=True, default="")
    support_url = models.CharField(max_length=1024, blank=True, default="")
    description = models.TextField(blank=True, default="")
    source = models.CharField(max_length=16, blank=True, default="")
    first_seen = models.DateTimeField(auto_now_add=True)
    last_seen = models.DateTimeField(auto_now=True)
    # Stable event identity from the collector (64 lowercase hex SHA256).
    # NULL only for rows created outside report ingestion (e.g. legacy data
    # before the backfill migration ran); unique per asset when set.
    event_id = models.CharField(max_length=64, null=True, blank=True, default=None)
    # ID of the most recent report that wrote this row (created, updated or
    # tombstoned it). Empty marks a legacy-epoch row: backfilled by migration
    # 0003 from pre-report data, or written before report tracking existed.
    # The first valid report applied to an asset is the one-time identity-
    # epoch boundary that replaces such rows (see ingestion._upsert_events).
    report_id = models.CharField(max_length=36, blank=True, default="")
    # False = tombstone: the event was absent from the last complete report.
    # Tombstones are excluded from every current API and count.
    present = models.BooleanField(default=True)

    class Meta:
        ordering = ["-date", "kb"]
        indexes = [
            models.Index(fields=["asset", "status"]),
            models.Index(fields=["kb"]),
            models.Index(fields=["asset", "present"]),
            models.Index(fields=["present", "last_seen"]),
            # default items-list filter/order: present=True ORDER BY -date, kb, id
            models.Index(fields=["present", "-date", "kb", "id"]),
        ]
        constraints = [
            models.UniqueConstraint(
                fields=["asset", "event_id"],
                name="winupdate_item_asset_event_uniq",
            )
        ]

    def __str__(self):
        return f"{self.kb or self.title}@{self.asset_id}"


class WinupdWorkerClaim(models.Model):
    """Extension-owned reentrancy claim; never uses core Scheduler as a mutex."""

    key = models.CharField(max_length=64, primary_key=True)
    owner_token = models.UUIDField()
    heartbeat = models.DateTimeField()

    class Meta:
        ordering = ["key"]


KIND_SCAN = "scan"
KIND_INSTALL = "install"
ACTION_KINDS = ((KIND_SCAN, "Scan"), (KIND_INSTALL, "Install"))


class WinupdAction(models.Model):
    """One operator-issued on-demand Windows Update action.

    An action (scan or install) is delivered to the target machines through
    the core v3 deployment system: the extension creates one deployment
    Package per action (name prefix "WinUpd ", never colliding with any
    other extension's packages) with a STORE action for the runner script
    and an EXEC action, plus one core Result row per target asset. The
    agent downloads and executes the package on its next contact; the
    machine's own inventory then shows the new update history.

    The action row is the extension's audit trail: which kind, which
    targets, who issued it and when. Deleting an action row deletes only
    the package this extension created (ownership is re-verified by the
    "WinUpd " name prefix before any core row is touched).
    """

    kind = models.CharField(max_length=16, choices=ACTION_KINDS)
    # Target asset ids, bounded by deployment.MAX_ACTION_TARGETS. Stored as
    # a snapshot: the audit trail keeps the exact scope even if the machine
    # is later deleted or loses its state.
    asset_ids = models.JSONField(default=list, blank=True)
    package = models.ForeignKey(
        _CorePackage,
        on_delete=models.CASCADE,
        related_name="winupdate_actions",
        null=True,
        blank=True,
    )
    created_by = models.ForeignKey(
        "auth.User",
        on_delete=models.SET_NULL,
        related_name="winupdate_actions",
        null=True,
        blank=True,
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-created_at"]
        indexes = [models.Index(fields=["kind", "created_at"])]

    def __str__(self):
        return f"WinUpd {self.kind} #{self.pk}"
