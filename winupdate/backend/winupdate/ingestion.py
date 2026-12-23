"""Ingestion of the agent's WinUpd template section into winupdate tables.

The Dart agent runs the template section 'WinUpd WIN' (PowerShell, JSON
output - see collector.ps1) and PUTs the rows as `template_inventory` data;
the server creates one asset.InventorySection row per update with one
InventoryField per template field. This module turns those rows into
WinupdState + WinupdItem entries.

Shared collector/report contract (17 fields per row: the classic 14 plus
REPORT_ID / REPORT_ROWS / EVENT_ID):
- REPORT_ID: lowercase UUID, identical on every row of one collector
  execution; REPORT_ROWS: canonical decimal string with the total emitted
  row count (including a state-only row); EVENT_ID: 64 lowercase hex
  SHA256, stable across reports for the same logical event.
- A report is applied only when it is complete and valid: every row carries
  all required fields within their caps, one single canonical REPORT_ID,
  REPORT_ROWS equal to the actual row count and unique canonical EVENT_IDs.
  Validation fails closed: overlong values, duplicate fields, whitespace-
  padded identity values, zero-field sections and oversized reports are
  REJECTED (ReportError) - nothing is silently sliced or truncated.
  Missing/legacy/partial/mismatched/error/oversized reports preserve the
  last good snapshot, set state.last_error and stay retryable.
- Successful reports upsert items by (asset, event_id): events missing from
  a complete report become tombstones (present=False) and disappear from the
  current APIs/counts; reappearing events reuse their row and keep
  first_seen. On every NEW report ID, present rows advance last_seen and
  report_id - unchanged rows via bounded metadata-only updates (content
  columns are not rewritten), changed rows via full updates. last_seen thus
  always means "last report where the event was present", which keeps
  tombstone retention correct. Re-reading the SAME report ID with an
  unchanged asset.last_update is a zero-write no-op; with a newer
  asset.last_update only state.inventory_last_update is advanced so
  staleness clears.
- One-time identity-epoch upgrade boundary: the first valid report ever
  applied to an asset replaces legacy-epoch rows (report_id="", i.e.
  backfilled pre-report rows whose EVENT_IDs were computed from the old
  collector's local date format) cleanly - unmatched ones are deleted instead
  of tombstoned, matched ones keep first_seen and leave the legacy epoch.
  The old local ToString('s') DATE vs the current UTC ISO DATE changes the
  identity base, so a one-time first_seen reset for identity-changed events
  is unavoidable and documented; no fuzzy matching is attempted. The boundary
  fires exactly once per asset; all later reports use stable IDs.
- Staleness compares asset.last_update against state.inventory_last_update
  (captured at the last successful application) plus state.last_error plus
  section presence - never ingestion wall time alone. An asset that has a
  WinupdState but no stored section is stale even when last_update is
  unchanged, so ingestion reaches missing-report handling (records
  last_error, preserves items) instead of silently keeping stale data. The
  InventoryBase row is locked and staleness rechecked under the lock.

Ingestion never runs inside GET endpoints: it belongs to the hourly
winupdateIngest automation worker (worker.py) and the manual, scoped,
throttled ingest endpoint.

Size bounds (fail closed, byte-based): the report is read with ONE SELECT
statement (InventorySection LEFT JOIN fields, so zero-field sections become
empty rows that validation rejects), streamed, and bailed out beyond
MAX_REPORT_ROWS sections; single values above MAX_VALUE_BYTES and rows above
MAX_ROW_BYTES (real UTF-8 byte counts) are rejected; every write goes out in
byte-bounded batches (BATCH_BUDGET, half of MAX_STATEMENT_BYTES for CASE/WHEN
overhead margin) so no single SQL statement grows with the report size.
Validation necessarily holds the complete (bounded) report in memory - that
O(report) floor is bounded by the constants below, not eliminated by the
batched writes. One SELECT is executed on every backend, but wire buffering
differs (server-side cursors on PostgreSQL vs client-side fetches elsewhere);
PostgreSQL wire/plan behavior is verified during rig integration, not claimed
here.
"""

import base64
import hashlib
import logging
import re
import uuid
from datetime import timedelta
from typing import NamedTuple

from asset.inventory_base.models import InventoryBase
from asset.inventory_section.models import InventorySection
from django.db import transaction
from django.db.models import Max
from django.utils import timezone
from inventory.section.models import Section

from .models import STATUS_FAILED, STATUS_SUCCEEDED, WinupdItem, WinupdState

logger = logging.getLogger("extensions.winupdate")

SECTION_NAME = "WinUpd WIN"

# template field name -> payload key (identical here; kept explicit for clarity)
FIELD_KEYS = {
    "KB": "kb",
    "TITLE": "title",
    "DATE": "date",
    "OPERATION": "operation",
    "STATUS": "status",
    "RESULT_CODE": "result_code",
    "SUPPORT_URL": "support_url",
    "DESCRIPTION": "description",
    "SOURCE": "source",
    "LAST_SEARCH": "last_search",
    "LAST_INSTALL": "last_install",
    "PENDING_REBOOT": "pending_reboot",
    "SERVICE_STATE": "service_state",
    "ERROR": "error",
    "REPORT_ID": "report_id",
    "REPORT_ROWS": "report_rows",
    "EVENT_ID": "event_id",
}

# Every row of a complete report carries all 17 fields.
REQUIRED_ROW_FIELDS = tuple(FIELD_KEYS.values())

# Identity fields in contract order (SOURCE, KB, DATE, OPERATION, TITLE).
# STATUS/RESULT_CODE/DESCRIPTION may change without changing identity.
EVENT_IDENTITY_FIELDS = ("source", "kb", "date", "operation", "title")

# Field caps in CHARACTERS, matching the model max_length columns. Values
# above their cap are rejected (never sliced).
FIELD_CAPS = {
    "kb": 32,
    "title": 512,
    "date": 64,
    "operation": 32,
    "status": 32,
    "result_code": 8,
    "support_url": 1024,
    "description": 10000,
    "source": 16,
    "service_state": 64,
    "last_search": 64,
    "last_install": 64,
    "pending_reboot": 8,
}

# --- report size bounds (UTF-8 bytes unless noted) ---------------------------
# The collector bounds history collection at 10000 entries (MaxEntries) and
# appends a hotfix supplement plus at most one state-only row; 12000 leaves
# headroom for that supplement while still rejecting corrupt/huge reports.
MAX_REPORT_ROWS = 12000
# Hard per-row budget: real UTF-8 bytes summed over all field values. The
# largest cap-compliant all-multibyte row is ~48 KB, so 64 KB rejects only
# corrupt rows.
MAX_ROW_BYTES = 65536
# Hard per-value budget at read time (UTF-8 bytes). 64 KB covers 4x the
# largest character cap (description=10000 chars), so only corrupt values
# are rejected here.
MAX_VALUE_BYTES = 65536
# Canonical REPORT_ROWS: digits only, no leading zeros, bounded digits so
# int() can never raise on a huge-digit string (Python caps int<->str).
REPORT_ROWS_MAX_DIGITS = 5
# Write batches aim at half of MAX_STATEMENT_BYTES: bulk_update's CASE/WHEN
# SQL is wider than the raw value bytes (measured ~1.25x on the rig), so the
# safety factor keeps every emitted statement below MAX_STATEMENT_BYTES.
MAX_STATEMENT_BYTES = 65536
BATCH_BUDGET = MAX_STATEMENT_BYTES // 2
# Retention: tombstones not seen present for this long may be deleted.
TOMBSTONE_RETENTION_DAYS = 30

EVENT_ID_RE = re.compile(r"^[0-9a-f]{64}$")
REPORT_ROWS_RE = re.compile(r"^[0-9]+$")


class ReportError(Exception):
    """The stored WinUpd section is not a complete, valid collector report.

    Raised for missing/legacy/partial/mismatched/duplicate/error/oversized
    reports. The last good snapshot is preserved, state.last_error records
    the reason and the asset stays stale so the report remains retryable.
    """


class Report(NamedTuple):
    report_id: str
    rows: list


def event_base(row):
    """Contract event base: '.'-joined base64(UTF-8) of the identity fields.

    Mirrors the Python reference in the shared collector/report contract;
    used by the deterministic backfill migration and by tests.
    """
    return ".".join(
        base64.b64encode(str(row.get(k) or "").encode("utf-8")).decode("ascii")
        for k in EVENT_IDENTITY_FIELDS
    )


def event_id(base, occurrence):
    """Contract event id: lowercase hex SHA256 of '<base>.<occurrence>'."""
    return hashlib.sha256(f"{base}.{occurrence}".encode("ascii")).hexdigest()


def _asset_pk(asset):
    return asset.pk if isinstance(asset, InventoryBase) else asset


def _utf8_len(value):
    """Real UTF-8 byte count - all byte budgets use this, not char counts."""
    if value is None:
        return 0
    return len(str(value).encode("utf-8"))


def _as_bool(value):
    return str(value).strip().lower() in ("true", "1", "yes")


def _clean_url(value):
    """Only http(s) URLs survive: agent-supplied URLs end up as clickable
    hrefs in the console, so a javascript: URI would be stored XSS."""
    url = str(value or "").strip()
    if url.startswith("https://") or url.startswith("http://"):
        return url
    return ""


def _as_dt(value):
    """Parse the collector's ISO-ish datetime strings; None when invalid."""
    if not value:
        return None
    from datetime import datetime

    try:
        dt = datetime.fromisoformat(str(value).strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    if timezone.is_naive(dt):
        dt = timezone.make_aware(dt)
    return dt


def _is_report_id(value):
    """Canonical lowercase hyphenated UUID only (collector: str(uuid4))."""
    try:
        parsed = uuid.UUID(value)
    except (ValueError, AttributeError, TypeError):
        return False
    return str(parsed) == value


def _canonical_identity_value(row, key, index):
    """Strict canonical string for an identity field: real str, no padding.

    Fail closed: whitespace-padded or non-string identity values are rejected
    instead of being silently stripped (a padded EVENT_ID would otherwise
    validate stripped but upsert under its raw value).
    """
    raw = row.get(key)
    if not isinstance(raw, str) or raw != raw.strip():
        raise ReportError(
            f"row {index} has a non-canonical {key.upper()} "
            "(padding or wrong type)"
        )
    return raw


def get_section_generation(asset):
    """Return (has_section, max_section_id) with one bounded aggregate."""
    generation = InventorySection.objects.filter(
        base_id=_asset_pk(asset), template_section__name=SECTION_NAME
    ).aggregate(value=Max("id"))["value"]
    return generation is not None, generation


def get_section_rows(asset):
    """Read the stored WinUpd report rows for an asset with ONE SELECT.

    Reads from InventorySection with a LEFT JOIN to its fields, so a section
    with zero field rows still yields one (empty) row which validation then
    rejects as incomplete - corrupt sections are never silently dropped.
    Fails closed: overlong values, duplicate known fields and oversized row
    counts raise ReportError; nothing is sliced or truncated. One SELECT
    statement is executed on every backend; wire buffering differs per
    backend (see module docstring).
    """
    asset_pk = _asset_pk(asset)
    rows = {}
    order = []
    section_count = 0
    last_section_id = None
    qs = (
        InventorySection.objects.filter(
            base_id=asset_pk, template_section__name=SECTION_NAME
        )
        .order_by("id", "fields__id")
        .values_list("id", "fields__template_field__name", "fields__value")
        .iterator(chunk_size=2000)
    )
    for section_id, field_name, value in qs:
        if section_id != last_section_id:
            last_section_id = section_id
            section_count += 1
            if section_count > MAX_REPORT_ROWS:
                raise ReportError(
                    f"report has more than {MAX_REPORT_ROWS} rows "
                    "(corrupt or oversized report)"
                )
            rows[section_id] = {}
            order.append(section_id)
        if field_name is None:
            continue  # LEFT JOIN NULL row: section with zero field rows
        key = FIELD_KEYS.get(field_name)
        if key is None:
            continue  # unknown template field (custom fields are ignored)
        row = rows[section_id]
        if key in row:
            raise ReportError(
                f"duplicate field {field_name} within one report row"
            )
        text = "" if value is None else str(value)
        if _utf8_len(text) > MAX_VALUE_BYTES:
            raise ReportError(
                f"field {field_name} exceeds {MAX_VALUE_BYTES} bytes "
                "(corrupt report)"
            )
        row[key] = text
    return [rows[section_id] for section_id in order]


def validate_report(rows):
    """Validate one complete collector report. Fails closed (see module
    docstring): returns a Report or raises ReportError."""
    if not rows:
        raise ReportError("no WinUpd report rows stored for this asset")
    if len(rows) > MAX_REPORT_ROWS:
        raise ReportError(
            f"report has {len(rows)} rows, above the maximum of {MAX_REPORT_ROWS}"
        )
    report_id = None
    report_rows = None
    event_ids = set()
    error_text = ""
    for index, row in enumerate(rows, start=1):
        if not isinstance(row, dict):
            raise ReportError(f"row {index} is not an object")
        missing = [key for key in REQUIRED_ROW_FIELDS if key not in row]
        if missing:
            raise ReportError(
                f"row {index} misses required field(s) {', '.join(missing)} "
                "(legacy, partial or zero-field report)"
            )
        # Fail closed on overlong values: reject, never slice.
        for key, cap in FIELD_CAPS.items():
            value = row.get(key)
            if value is not None and len(str(value)) > cap:
                raise ReportError(
                    f"row {index} field {key.upper()} exceeds {cap} characters"
                )
        row_bytes = sum(_utf8_len(value) for value in row.values())
        if row_bytes > MAX_ROW_BYTES:
            raise ReportError(
                f"row {index} is {row_bytes} bytes, above the maximum of "
                f"{MAX_ROW_BYTES} (corrupt report)"
            )
        rid = _canonical_identity_value(row, "report_id", index)
        if not _is_report_id(rid):
            raise ReportError(f"row {index} has no valid REPORT_ID (legacy report)")
        if report_id is None:
            report_id = rid
        elif rid != report_id:
            raise ReportError("rows carry different REPORT_ID values (mixed report)")
        rr = _canonical_identity_value(row, "report_rows", index)
        if (
            not REPORT_ROWS_RE.match(rr)
            or len(rr) > REPORT_ROWS_MAX_DIGITS
            or (len(rr) > 1 and rr.startswith("0"))
        ):
            raise ReportError(
                f"row {index} has a non-canonical REPORT_ROWS (bounded decimal "
                "string without leading zeros expected)"
            )
        if report_rows is None:
            report_rows = rr
        elif rr != report_rows:
            raise ReportError("rows carry different REPORT_ROWS values (mixed report)")
        eid = _canonical_identity_value(row, "event_id", index)
        if not EVENT_ID_RE.match(eid):
            raise ReportError(f"row {index} has no valid EVENT_ID (legacy report)")
        if eid in event_ids:
            raise ReportError(f"duplicate EVENT_ID {eid} within one report")
        event_ids.add(eid)
        row_error = str(row.get("error") or "").strip()
        if row_error and not error_text:
            error_text = row_error
    # report_rows is bounded to REPORT_ROWS_MAX_DIGITS digits above, so this
    # int() can never raise on a huge-digit string.
    if int(report_rows) != len(rows):
        raise ReportError(
            f"REPORT_ROWS declares {report_rows} row(s) but {len(rows)} were "
            "stored (partial report)"
        )
    if error_text:
        raise ReportError(f"collector reported an error: {error_text}"[:2000])
    return Report(report_id=report_id, rows=list(rows))


def is_stale(
    state, asset, has_section=True, section_generation=None
):
    """Return whether the stored report needs ingestion.

    Section generation is compared whenever supplied. Core advances
    asset.last_update BEFORE replacing sections, so a timestamp alone can
    mark an old report fresh; a delete/recreate advances section IDs and
    keeps the replacement stale until it is read. NULL legacy generations
    are stale on the first generation-aware pass.
    """
    if state is None or state.last_error or not has_section:
        return True
    if section_generation is not None:
        if state.inventory_section_generation is None:
            return True
        if state.inventory_section_generation != section_generation:
            return True
    if state.inventory_last_update is None:
        return True
    last_update = getattr(asset, "last_update", None)
    if not last_update:
        return False
    return last_update > state.inventory_last_update


# payload key -> (model field, cleaner); caps live in FIELD_CAPS and are
# enforced by validate_report (fail closed, no slicing here).
ITEM_FIELD_SPECS = (
    ("kb", "kb", None),
    ("title", "title", None),
    ("date", "date", None),
    ("operation", "operation", None),
    ("status", "status", None),
    ("result_code", "result_code", None),
    ("support_url", "support_url", _clean_url),
    ("description", "description", None),
    ("source", "source", None),
)
ITEM_WRITE_FIELDS = [field for _, field, _ in ITEM_FIELD_SPECS]
ITEM_UPDATE_FIELDS = ITEM_WRITE_FIELDS + ["present", "report_id", "last_seen"]
ITEM_METADATA_FIELDS = ["report_id", "last_seen"]


def _row_values(row):
    """Field values for a validated row (caps already enforced)."""
    values = {}
    for key, field, cleaner in ITEM_FIELD_SPECS:
        value = row.get(key)
        value = "" if value is None else str(value)
        if cleaner is not None:
            value = cleaner(value)
        values[field] = value
    return values


def _chunks_by_budget(items, budget, cost):
    """Yield lists of items whose summed cost stays within budget."""
    batch = []
    size = 0
    for item in items:
        item_cost = cost(item)
        if batch and size + item_cost > budget:
            yield batch
            batch = []
            size = 0
        batch.append(item)
        size += item_cost
    if batch:
        yield batch


def _flush_tombstones(tombstone_ids, report_id):
    # id lists only: a fixed per-id cost keeps each UPDATE statement tiny.
    for chunk in _chunks_by_budget(tombstone_ids, BATCH_BUDGET, lambda _id: 24):
        WinupdItem.objects.filter(id__in=chunk).update(
            present=False, report_id=report_id
        )


def _flush_updates(items):
    """Full row updates (content + metadata) for changed rows."""

    def cost(item):
        # bulk_update emits one CASE/WHEN per field per row: UTF-8 value
        # bytes plus per-WHEN overhead, summed over the written fields.
        return (
            sum(
                _utf8_len(getattr(item, field)) + 32 for field in ITEM_UPDATE_FIELDS
            )
            + 64
        )

    for batch in _chunks_by_budget(items, BATCH_BUDGET, cost):
        WinupdItem.objects.bulk_update(batch, ITEM_UPDATE_FIELDS, batch_size=len(batch))


def _flush_metadata(items):
    """Metadata-only updates (report_id, last_seen) for unchanged present
    rows on a new report ID: content columns are never rewritten."""

    def cost(item):
        return _utf8_len(item.report_id) + 96  # last_seen + WHEN overhead

    for batch in _chunks_by_budget(items, BATCH_BUDGET, cost):
        WinupdItem.objects.bulk_update(
            batch, ITEM_METADATA_FIELDS, batch_size=len(batch)
        )


def _flush_creates(items):
    def cost(item):
        return (
            sum(
                _utf8_len(getattr(item, field))
                for field in ITEM_WRITE_FIELDS + ["event_id", "report_id"]
            )
            + 128
        )

    for batch in _chunks_by_budget(items, BATCH_BUDGET, cost):
        WinupdItem.objects.bulk_create(batch, batch_size=len(batch))


def _upsert_events(asset, report, events, now, identity_epoch_boundary=False):
    """Upsert by (asset, event_id) using bounded keyset read/write pages."""
    by_event_id = {row["event_id"]: row for row in events}
    last_id = 0
    legacy_deleted = 0
    while True:
        page = list(
            WinupdItem.objects.filter(asset=asset, id__gt=last_id)
            .order_by("id")
            .only(
                "id", "event_id", "present", "report_id", "last_seen",
                *ITEM_WRITE_FIELDS,
            )[:500]
        )
        if not page:
            break
        last_id = page[-1].id
        to_update, to_touch, tombstone_ids, legacy_delete_ids = [], [], [], []
        for item in page:
            row = by_event_id.pop(item.event_id, None)
            if row is None:
                if identity_epoch_boundary and not item.report_id:
                    legacy_delete_ids.append(item.id)
                elif item.present:
                    tombstone_ids.append(item.id)
                continue
            values = _row_values(row)
            if item.present and all(
                getattr(item, field) == value for field, value in values.items()
            ):
                item.report_id = report.report_id
                item.last_seen = now
                to_touch.append(item)
                continue
            for field, value in values.items():
                setattr(item, field, value)
            item.present = True
            item.report_id = report.report_id
            item.last_seen = now
            to_update.append(item)
        for chunk in _chunks_by_budget(
            legacy_delete_ids, BATCH_BUDGET, lambda _id: 24
        ):
            WinupdItem.objects.filter(id__in=chunk).delete()
        legacy_deleted += len(legacy_delete_ids)
        _flush_tombstones(tombstone_ids, report.report_id)
        _flush_updates(to_update)
        _flush_metadata(to_touch)
    if legacy_deleted:
        logger.info(
            "winupdate: identity-epoch boundary for asset %s: replaced %s "
            "legacy-identity row(s) with report %s",
            asset.pk, legacy_deleted, report.report_id,
        )
    # Only events absent from every existing page remain here. The report
    # itself is bounded by MAX_REPORT_ROWS, so this create list is bounded.
    to_create = [
        WinupdItem(
            asset=asset,
            event_id=event_id_value,
            report_id=report.report_id,
            present=True,
            first_seen=now,
            last_seen=now,
            **_row_values(row),
        )
        for event_id_value, row in by_event_id.items()
    ]
    _flush_creates(to_create)

def _apply_report(asset, state, report, section_generation=None):
    """Apply a validated report: machine state + event upsert/tombstones."""
    if (
        state.last_report_id
        and state.last_report_id == report.report_id
        and not state.last_error
    ):
        last_update = asset.last_update
        inventory_changed = (
            last_update is not None
            and state.inventory_last_update != last_update
        )
        generation_changed = (
            section_generation is not None
            and state.inventory_section_generation != section_generation
        )
        if not inventory_changed and not generation_changed:
            return state
        # Same logical report after core bookkeeping/reinsertion: advance only
        # state markers. A later section generation still remains detectable.
        state.inventory_last_update = last_update
        update_fields = ["inventory_last_update"]
        if section_generation is not None:
            state.inventory_section_generation = section_generation
            update_fields.append("inventory_section_generation")
        state.save(update_fields=update_fields)
        return state
    # One-time identity-epoch boundary: no report has ever been successfully
    # applied to this asset, so any existing rows are legacy-epoch (see
    # _upsert_events). Captured BEFORE last_report_id is overwritten.
    identity_epoch_boundary = not state.last_report_id
    now = timezone.now()
    first = report.rows[0]
    state.last_search = _as_dt(first.get("last_search"))
    state.last_install = _as_dt(first.get("last_install"))
    state.pending_reboot = _as_bool(first.get("pending_reboot"))
    state.service_state = str(first.get("service_state") or "")
    state.last_error = ""
    state.last_scan = now
    state.last_report_id = report.report_id
    state.inventory_last_update = asset.last_update
    state.inventory_section_generation = section_generation

    # source=none rows are machine-state markers, not update-history events
    events = [row for row in report.rows if str(row.get("source") or "") != "none"]
    _upsert_events(
        asset, report, events, now, identity_epoch_boundary=identity_epoch_boundary
    )

    state.history_count = len(events)
    state.succeeded_count = sum(
        1 for row in events if row.get("status") == STATUS_SUCCEEDED
    )
    state.failed_count = sum(1 for row in events if row.get("status") == STATUS_FAILED)
    state.save()
    return state


def ingest_asset(asset, rows=None, only_if_stale=False):
    """Validate and apply the stored WinUpd report for one asset.

    The InventoryBase row is locked; the report rows are read under the same
    lock and staleness is rechecked with the section presence just observed
    (closing the fast-check/lock gap, and letting state-but-no-section assets
    reach missing-report handling). Invalid reports preserve the last good
    snapshot, record state.last_error and raise ReportError once the error
    state has committed, so the asset remains retryable. Returns the
    WinupdState. `rows` may be passed directly (as read by
    get_section_rows); when None it is read from the stored section.
    """
    asset_pk = _asset_pk(asset)
    report_error = None
    with transaction.atomic():
        locked_asset = InventoryBase.objects.select_for_update().get(pk=asset_pk)
        state = (
            WinupdState.objects.select_for_update().filter(asset_id=asset_pk).first()
        )
        section_generation = None
        if rows is None:
            has_section, section_generation = get_section_generation(locked_asset)
        else:
            has_section = bool(rows)
        # Fresh no-op: return after the aggregate, before fetching any fields.
        if only_if_stale and not is_stale(
            state,
            locked_asset,
            has_section=has_section,
            section_generation=section_generation,
        ):
            return state
        if rows is None:
            rows = get_section_rows(locked_asset)
        if state is None:
            state = WinupdState(asset=locked_asset)
        try:
            report = validate_report(rows)
        except ReportError as exc:
            # Preserve the last good snapshot; only the error marker is
            # written. It commits when the atomic block exits cleanly and
            # the error is re-raised afterwards (outside the transaction).
            # The 2000-char cap applies to our own diagnostic message.
            state.last_error = str(exc)[:2000]
            state.last_scan = timezone.now()
            state.save()
            report_error = exc
        else:
            state = _apply_report(
                locked_asset, state, report, section_generation=section_generation
            )
    if report_error is not None:
        raise report_error
    return state


def ingest_if_stale(asset):
    """Ingest one asset only when stale (rechecked under the row lock,
    including section presence). Kept for callers outside the worker."""
    return ingest_asset(asset, only_if_stale=True)


def cleanup_tombstones(asset=None, now=None, older_than_days=TOMBSTONE_RETENTION_DAYS):
    """Delete tombstones not seen present for longer than the retention window.

    Runs once per worker pass (fleet-wide) - never per GET request and never
    per asset report. Because last_seen advances on every report where the
    event is present, the window starts at actual disappearance. Returns the
    number of deleted rows.
    """
    cutoff = (now or timezone.now()) - timedelta(days=older_than_days)
    qs = WinupdItem.objects.filter(present=False, last_seen__lt=cutoff)
    if asset is not None:
        qs = qs.filter(asset_id=_asset_pk(asset))
    deleted_total = 0
    last_id = 0
    while True:
        ids = list(
            qs.filter(id__gt=last_id)
            .order_by("id")
            .values_list("id", flat=True)[:500]
        )
        if not ids:
            return deleted_total
        last_id = ids[-1]
        deleted, _ = WinupdItem.objects.filter(id__in=ids).delete()
        deleted_total += deleted


def assets_with_section():
    """All assets that currently have a WinUpd section stored."""
    sections = list(Section.objects.filter(name=SECTION_NAME))
    if not sections:
        return InventoryBase.objects.none()
    return InventoryBase.objects.filter(
        id__in=InventorySection.objects.filter(
            template_section__in=sections
        ).values_list("base_id", flat=True)
    ).distinct()
