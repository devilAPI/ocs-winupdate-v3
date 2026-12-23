"""Ingestion regression tests: complete-report validation, upsert/tombstones,
staleness, retention, no-op handling, size bounds and the one-SQL read.

Run inside the OCS v3 backend test environment (pytest):
copy the extension into EXTENSIONS_DIR, install+enable it, then:
    pytest extensions/winupdate
"""

import pytest
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from extensions.winupdate import ingestion
from extensions.winupdate.ingestion import (
    MAX_REPORT_ROWS,
    ReportError,
    _as_bool,
    _as_dt,
    assets_with_section,
    cleanup_tombstones,
    event_base,
    event_id,
    get_section_rows,
    ingest_asset,
    ingest_if_stale,
    is_stale,
    validate_report,
)
from extensions.winupdate.models import WinupdItem, WinupdState
from extensions.winupdate.tests.report_factory import (
    CONTRACT_EVENT_IDS,
    CONTRACT_FIXTURES,
    assign_event_ids,
    make_report,
    make_row,
    state_only_row,
    store_report,
)


@pytest.fixture
def asset(db):
    from asset.inventory_base.models import InventoryBase

    return InventoryBase.objects.create(name="WIN-001", uuid="uuid-win-001")


@pytest.fixture
def win_template(db):
    from django.core.management import call_command
    from inventory.template.models import Template

    template = Template.objects.create(name="Windows", os="WIN")
    call_command("winupdate_setup", verbosity=0)
    return template


@pytest.fixture
def section_asset(win_template):
    """An asset whose WinUpd section data lives in the database."""
    from asset.inventory_base.models import InventoryBase

    return InventoryBase.objects.create(
        name="WIN-SECTION",
        uuid="uuid-win-section",
        osname="Microsoft Windows 11 Pro",
        template=win_template,
    )


def _write_queries(queries):
    """SQL statements that write (INSERT/UPDATE/DELETE) in a captured log."""
    return [
        q["sql"]
        for q in queries
        if q["sql"].lstrip().upper().startswith(("INSERT", "UPDATE", "DELETE"))
    ]


# ---- contract event identity ------------------------------------------------


def test_event_identity_matches_shared_contract_vectors():
    """The test helper (and thus the backfill algorithm) matches the
    shared contract reference implementation exactly."""
    assert assign_event_ids(CONTRACT_FIXTURES) == CONTRACT_EVENT_IDS
    # ingestion's own helpers agree with the reference too
    bases = [event_base(row) for row in CONTRACT_FIXTURES]
    occurrences = {}
    ids = []
    for base in bases:
        occurrences[base] = occurrences.get(base, 0) + 1
        ids.append(event_id(base, occurrences[base]))
    assert ids == CONTRACT_EVENT_IDS


def test_status_does_not_change_identity():
    row_a = make_row(status="Succeeded")
    row_b = make_row(status="Failed", result_code="4", description="other")
    assert event_base(row_a) == event_base(row_b)


# ---- small parsers -----------------------------------------------------------


def test_as_bool():
    assert _as_bool("True") is True
    assert _as_bool("true") is True
    assert _as_bool("1") is True
    assert _as_bool("False") is False
    assert _as_bool("") is False


def test_as_dt_parses_and_rejects():
    assert _as_dt("2023-12-23T10:00:00") is not None
    assert _as_dt("") is None
    assert _as_dt("not a date") is None


# ---- successful ingestion ----------------------------------------------------


def test_ingest_creates_state_and_items(asset):
    rows, report_id = make_report(
        [
            make_row(),
            make_row(kb="KB5005463", status="Failed", result_code="4", source="hotfix"),
        ]
    )
    state = ingest_asset(asset, rows=rows)

    assert state.history_count == 2
    assert state.succeeded_count == 1
    assert state.failed_count == 1
    assert state.pending_reboot is False
    assert state.service_state == "Running"
    assert state.last_search is not None
    assert state.last_install is not None
    assert state.last_scan is not None
    assert state.last_report_id == report_id
    assert state.inventory_last_update == asset.last_update
    assert state.last_error == ""
    items = WinupdItem.objects.filter(asset=asset)
    assert items.count() == 2
    assert all(item.present for item in items)
    assert all(item.report_id == report_id for item in items)
    assert all(item.event_id for item in items)
    item = WinupdItem.objects.get(asset=asset, kb="KB5031354")
    assert item.operation == "Installation"
    assert item.support_url == "https://support.microsoft.com/"


def test_ingest_end_to_end_from_stored_section(section_asset):
    """The full path: agent-style section rows -> one-SQL read -> apply."""
    rows, report_id = make_report([make_row(), make_row(kb="KB5005463")])
    store_report(section_asset, rows)
    state = ingest_asset(section_asset)
    assert state.last_report_id == report_id
    assert state.history_count == 2
    assert WinupdItem.objects.filter(asset=section_asset, present=True).count() == 2


def test_state_only_marker_is_not_an_update(asset):
    rows, _ = make_report([state_only_row()])
    state = ingest_asset(asset, rows=rows)
    assert state.history_count == 0
    assert state.succeeded_count == 0
    assert state.failed_count == 0
    assert WinupdItem.objects.filter(asset=asset).count() == 0
    # machine-level state still applied
    assert state.service_state == "Running"
    assert state.last_report_id


def test_state_only_report_tombstones_everything(asset):
    rows1, _ = make_report([make_row(), make_row(kb="KB5005463")])
    ingest_asset(asset, rows=rows1)
    rows2, _ = make_report([state_only_row()])
    state = ingest_asset(asset, rows=rows2)
    assert state.history_count == 0
    assert WinupdItem.objects.filter(asset=asset, present=True).count() == 0
    assert WinupdItem.objects.filter(asset=asset, present=False).count() == 2


def test_ingest_missing_dates(asset):
    rows, _ = make_report([make_row(last_search="", last_install="", pending_reboot="True")])
    state = ingest_asset(asset, rows=rows)
    assert state.last_search is None
    assert state.last_install is None
    assert state.pending_reboot is True


def test_state_one_per_asset(asset):
    rows, _ = make_report([make_row()])
    ingest_asset(asset, rows=rows)
    rows2, _ = make_report([make_row()])
    ingest_asset(asset, rows=rows2)
    assert WinupdState.objects.filter(asset=asset).count() == 1


# ---- report validation: legacy / partial / mismatched / error ----------------


def test_legacy_report_is_rejected_and_retryable(asset):
    """Pre-contract rows (no REPORT_ID/REPORT_ROWS/EVENT_ID) never apply."""
    legacy = [make_row()]
    with pytest.raises(ReportError):
        ingest_asset(asset, rows=legacy)
    state = WinupdState.objects.get(asset=asset)
    assert state.last_error
    assert state.last_report_id == ""
    assert WinupdItem.objects.filter(asset=asset).count() == 0
    # remains retryable: the failed report keeps the asset stale
    assert is_stale(state, asset) is True


def test_missing_report_is_rejected(asset):
    with pytest.raises(ReportError):
        ingest_asset(asset, rows=[])
    state = WinupdState.objects.get(asset=asset)
    assert state.last_error
    assert is_stale(state, asset) is True


def test_partial_report_row_count_mismatch_preserves_snapshot(asset):
    rows1, report1 = make_report([make_row(), make_row(kb="KB5005463")])
    ingest_asset(asset, rows=rows1)
    before = list(
        WinupdItem.objects.filter(asset=asset).values_list("id", "last_seen")
    )

    rows2, _ = make_report([make_row(kb="KB9999999")])
    rows2[0]["report_rows"] = "5"  # declares more rows than were stored
    with pytest.raises(ReportError):
        ingest_asset(asset, rows=rows2)

    state = WinupdState.objects.get(asset=asset)
    assert state.last_report_id == report1  # last good snapshot kept
    assert "partial" in state.last_error
    after = list(WinupdItem.objects.filter(asset=asset).values_list("id", "last_seen"))
    assert after == before  # not a single row touched
    assert is_stale(state, asset) is True


def test_mixed_report_ids_are_rejected(asset):
    rows, _ = make_report([make_row(), make_row(kb="KB5005463")])
    rows[1]["report_id"] = "12345678-1234-1234-1234-123456789abc"
    with pytest.raises(ReportError):
        ingest_asset(asset, rows=rows)
    assert WinupdItem.objects.filter(asset=asset).count() == 0


def test_mixed_report_rows_are_rejected(asset):
    rows, _ = make_report([make_row(), make_row(kb="KB5005463")])
    rows[1]["report_rows"] = "3"
    with pytest.raises(ReportError):
        ingest_asset(asset, rows=rows)


def test_duplicate_event_ids_are_rejected(asset):
    rows, _ = make_report([make_row(), make_row(kb="KB5005463")])
    rows[1]["event_id"] = rows[0]["event_id"]
    with pytest.raises(ReportError):
        ingest_asset(asset, rows=rows)
    assert WinupdItem.objects.filter(asset=asset).count() == 0


def test_missing_required_field_is_rejected(asset):
    rows, _ = make_report([make_row()])
    del rows[0]["kb"]
    with pytest.raises(ReportError):
        ingest_asset(asset, rows=rows)


def test_malformed_event_id_is_rejected(asset):
    rows, _ = make_report([make_row()])
    rows[0]["event_id"] = "NOTHEX"
    with pytest.raises(ReportError):
        ingest_asset(asset, rows=rows)


def test_uppercase_report_id_is_rejected(asset):
    rows, report_id = make_report([make_row()])
    rows[0]["report_id"] = report_id.upper()
    with pytest.raises(ReportError):
        ingest_asset(asset, rows=rows)


def test_error_report_preserves_snapshot_and_retries(asset):
    rows1, report1 = make_report([make_row()])
    ingest_asset(asset, rows=rows1)
    item_before = WinupdItem.objects.get(asset=asset)
    last_seen_before = item_before.last_seen

    # collector execution failed: ERROR is final and non-empty on every row
    rows2, _ = make_report([make_row()], error="history: entry bound reached")
    with pytest.raises(ReportError):
        ingest_asset(asset, rows=rows2)

    state = WinupdState.objects.get(asset=asset)
    assert state.last_report_id == report1
    assert "entry bound" in state.last_error
    item_after = WinupdItem.objects.get(asset=asset)
    assert item_after.present is True
    assert item_after.last_seen == last_seen_before  # snapshot untouched
    assert is_stale(state, asset) is True  # retryable

    # the next good report applies and clears the error
    rows3, report3 = make_report([make_row()])
    state = ingest_asset(asset, rows=rows3)
    assert state.last_error == ""
    assert state.last_report_id == report3
    assert is_stale(state, asset) is False


def test_overlong_field_values_are_rejected_not_sliced(asset):
    """B4: values above their model cap are rejected, never silently
    truncated into storage."""
    rows, _ = make_report([make_row(kb="K" * 33)])  # cap is 32
    with pytest.raises(ReportError):
        ingest_asset(asset, rows=rows)
    assert WinupdItem.objects.filter(asset=asset).count() == 0

    rows, _ = make_report([make_row(description="x" * 10001)])  # cap 10000
    with pytest.raises(ReportError):
        ingest_asset(asset, rows=rows)

    rows, _ = make_report([make_row(service_state="S" * 65)])  # cap 64
    with pytest.raises(ReportError):
        ingest_asset(asset, rows=rows)


def test_row_byte_budget_uses_real_utf8_bytes(asset, monkeypatch):
    """S1: the row budget counts UTF-8 bytes, not characters - a row that is
    small in characters but large in bytes is rejected."""
    monkeypatch.setattr(ingestion, "MAX_ROW_BYTES", 1000)
    # 900 emoji = 900 characters (within every field cap) but 3600 bytes
    rows, _ = make_report([make_row(description="😀" * 900)])
    with pytest.raises(ReportError):
        validate_report(rows)
    # ...while an ASCII row of the same character count passes the budget
    monkeypatch.setattr(ingestion, "MAX_ROW_BYTES", 100000)
    report = validate_report(rows)
    assert report.rows[0]["description"] == "😀" * 900


def test_huge_report_rows_never_raises_value_error(asset):
    """S1: a huge-digit REPORT_ROWS is rejected as non-canonical instead of
    crashing int() with a ValueError."""
    rows, _ = make_report([make_row()])
    rows[0]["report_rows"] = "9" * 5000
    with pytest.raises(ReportError):
        validate_report(rows)
    rows, _ = make_report([make_row()])
    rows[0]["report_rows"] = "007"  # leading zeros are non-canonical
    with pytest.raises(ReportError):
        validate_report(rows)


def test_whitespace_padded_identity_values_are_rejected(asset):
    """B4: padded EVENT_ID/REPORT_ID/REPORT_ROWS fail closed instead of being
    silently stripped (a padded EVENT_ID would validate stripped but upsert
    under its raw value)."""
    rows, report_id = make_report([make_row()])
    rows[0]["event_id"] = " " + rows[0]["event_id"]
    with pytest.raises(ReportError):
        ingest_asset(asset, rows=rows)

    rows, _ = make_report([make_row()])
    rows[0]["report_id"] = report_id + " "
    with pytest.raises(ReportError):
        ingest_asset(asset, rows=rows)

    rows, _ = make_report([make_row()])
    rows[0]["report_rows"] = " 1"
    with pytest.raises(ReportError):
        ingest_asset(asset, rows=rows)


def test_duplicate_known_field_in_one_row_is_rejected(section_asset):
    """B4: two InventoryField rows with the same template field in one
    section fail closed instead of silently overwriting."""
    from asset.inventory_field.models import InventoryField
    from asset.inventory_section.models import InventorySection
    from inventory.field.models import Field
    from inventory.section.models import Section

    rows, _ = make_report([make_row()])
    store_report(section_asset, rows)
    section = Section.objects.get(
        name="WinUpd WIN", template=section_asset.template
    )
    inv_section = InventorySection.objects.filter(base=section_asset).first()
    kb_field = Field.objects.get(section=section, name="KB")
    InventoryField.objects.create(
        inventory_section=inv_section, template_field=kb_field, value="KB9999999"
    )
    with pytest.raises(ReportError):
        get_section_rows(section_asset)


def test_zero_field_section_becomes_empty_row_and_fails_validation(section_asset):
    """B4: the LEFT JOIN read turns a zero-field section into an empty row
    which validation rejects - corrupt sections are never silently dropped."""
    from asset.inventory_section.models import InventorySection
    from inventory.section.models import Section

    rows, _ = make_report([make_row()])
    store_report(section_asset, rows)
    section = Section.objects.get(
        name="WinUpd WIN", template=section_asset.template
    )
    InventorySection.objects.create(base=section_asset, template_section=section)

    read = get_section_rows(section_asset)
    assert len(read) == 2
    assert {} in read  # the zero-field section is visible as an empty row
    with pytest.raises(ReportError):
        ingest_asset(section_asset)


def test_too_many_rows_are_rejected(asset, monkeypatch):
    monkeypatch.setattr(ingestion, "MAX_REPORT_ROWS", 3)
    rows, _ = make_report([make_row(kb=f"KB{i:07d}") for i in range(4)])
    with pytest.raises(ReportError):
        validate_report(rows)
    with pytest.raises(ReportError):
        ingest_asset(asset, rows=rows)


def test_section_read_bails_out_beyond_max_rows(section_asset, monkeypatch):
    monkeypatch.setattr(ingestion, "MAX_REPORT_ROWS", 2)
    rows, _ = make_report([make_row(kb=f"KB{i:07d}") for i in range(5)])
    store_report(section_asset, rows)
    with pytest.raises(ReportError):
        get_section_rows(section_asset)


def test_validate_report_accepts_state_only_report():
    rows, report_id = make_report([state_only_row()])
    report = validate_report(rows)
    assert report.report_id == report_id
    assert len(report.rows) == 1


# ---- no-op and changed-row handling -------------------------------------------


def test_identical_report_is_a_complete_noop(asset):
    rows, report_id = make_report([make_row(), make_row(kb="KB5005463")])
    state = ingest_asset(asset, rows=rows)
    last_scan = state.last_scan
    item_stamps = list(
        WinupdItem.objects.filter(asset=asset).values_list("id", "last_seen")
    )

    with CaptureQueriesContext(connection) as queries:
        state2 = ingest_asset(asset, rows=rows)
    assert _write_queries(queries) == []  # zero writes
    assert state2.last_scan == last_scan
    assert state2.last_report_id == report_id
    assert (
        list(WinupdItem.objects.filter(asset=asset).values_list("id", "last_seen"))
        == item_stamps
    )


def test_new_report_advances_metadata_only_for_unchanged_rows(asset):
    """B1: on a NEW report ID, unchanged present rows advance last_seen and
    report_id via bounded metadata-only updates - content columns are never
    rewritten, first_seen is preserved, and matched rows leave report_id=""."""
    rows1, report1 = make_report([make_row()])
    ingest_asset(asset, rows=rows1)
    item_before = WinupdItem.objects.get(asset=asset)

    rows2, report2 = make_report([make_row()])  # new execution, same content
    assert report2 != report1
    with CaptureQueriesContext(connection) as queries:
        state = ingest_asset(asset, rows=rows2)
    item_writes = [
        sql for sql in _write_queries(queries) if "winupditem" in sql.lower()
    ]
    assert item_writes, "metadata advance must write on a new report id"
    for sql in item_writes:
        assert "report_id" in sql and "last_seen" in sql
        # metadata-only: no content column is rewritten
        for content_column in ("title", "description", "kb", "status", "support_url"):
            assert f'"{content_column}"' not in sql, sql
    assert state.last_report_id == report2
    assert state.inventory_last_update == asset.last_update
    item_after = WinupdItem.objects.get(asset=asset)
    assert item_after.id == item_before.id
    assert item_after.report_id == report2  # left the legacy/old epoch marker
    assert item_after.last_seen > item_before.last_seen
    assert item_after.first_seen == item_before.first_seen


def test_same_report_newer_inventory_updates_state_only(asset):
    """B2: same REPORT_ID with a newer asset.last_update advances only
    state.inventory_last_update (staleness clears, no item writes); with both
    unchanged the re-read stays a zero-write no-op."""
    from datetime import timedelta

    from asset.inventory_base.models import InventoryBase

    rows, report_id = make_report([make_row()])
    state = ingest_asset(asset, rows=rows)
    first_inventory_update = state.inventory_last_update
    item_before = WinupdItem.objects.get(asset=asset)

    # inventory moved (e.g. another section changed) but the WinUpd report
    # is the same execution
    InventoryBase.objects.filter(id=asset.id).update(
        last_update=timezone.now() + timedelta(minutes=5)
    )
    asset.refresh_from_db()
    assert is_stale(state, asset) is True

    with CaptureQueriesContext(connection) as queries:
        state2 = ingest_asset(asset, rows=rows)
    writes = _write_queries(queries)
    assert len(writes) == 1, writes
    assert "winupdstate" in writes[0] and "winupditem" not in writes[0]
    assert "inventory_last_update" in writes[0]
    state2.refresh_from_db()
    assert state2.inventory_last_update == asset.last_update
    assert state2.inventory_last_update > first_inventory_update
    assert state2.last_scan == state.last_scan  # untouched
    assert is_stale(state2, asset) is False  # staleness cleared
    item_after = WinupdItem.objects.get(asset=asset)
    assert item_after.last_seen == item_before.last_seen  # no item writes
    assert item_after.report_id == report_id

    # both unchanged now: zero-write no-op again
    with CaptureQueriesContext(connection) as queries2:
        ingest_asset(asset, rows=rows)
    assert _write_queries(queries2) == []


def test_section_generation_prevents_old_report_from_being_marked_fresh(section_asset):
    """Core timestamp-first collection cannot hide a replacement report."""
    from datetime import timedelta
    from asset.inventory_base.models import InventoryBase
    from extensions.winupdate.ingestion import get_section_generation

    rows1, report1 = make_report([make_row(kb="KB1000001")])
    store_report(section_asset, rows1)
    state = ingest_asset(section_asset)
    assert state.last_report_id == report1

    # Core saves the asset first; the old complete R1 rows are still present.
    InventoryBase.objects.filter(id=section_asset.id).update(
        last_update=timezone.now() + timedelta(minutes=5)
    )
    section_asset.refresh_from_db()
    state = ingest_asset(section_asset, only_if_stale=True)
    assert state.last_report_id == report1
    assert state.inventory_last_update == section_asset.last_update

    # Core now installs R2 with new section IDs. The recorded T1 must not make
    # R2 fresh: generation changes and the next pass applies R2.
    rows2, report2 = make_report([make_row(kb="KB1000002")])
    store_report(section_asset, rows2)
    has_section, generation = get_section_generation(section_asset)
    assert has_section
    assert generation != state.inventory_section_generation
    assert is_stale(
        state,
        section_asset,
        has_section=True,
        section_generation=generation,
    )
    state = ingest_asset(section_asset, only_if_stale=True)
    assert state.last_report_id == report2
    assert state.inventory_section_generation == generation


def test_fresh_noop_does_not_fetch_inventory_fields(section_asset):
    from asset.inventory_field.models import InventoryField

    rows, _ = make_report([make_row()])
    store_report(section_asset, rows)
    ingest_asset(section_asset)
    field_table = InventoryField._meta.db_table
    with CaptureQueriesContext(connection) as queries:
        ingest_asset(section_asset, only_if_stale=True)
    assert not [q["sql"] for q in queries if field_table in q["sql"]]


def test_changed_content_updates_row_and_preserves_first_seen(asset):
    rows1, _ = make_report([make_row()])
    ingest_asset(asset, rows=rows1)
    before = WinupdItem.objects.get(asset=asset)

    rows2, _ = make_report([make_row(status="Failed", result_code="4")])
    ingest_asset(asset, rows=rows2)
    after = WinupdItem.objects.get(asset=asset)
    assert after.id == before.id  # same row reused (stable event identity)
    assert after.status == "Failed"
    assert after.first_seen == before.first_seen
    assert after.last_seen > before.last_seen


# ---- tombstones / reappearance / retention -------------------------------------


def test_missing_event_becomes_tombstone(asset):
    rows1, _ = make_report([make_row(), make_row(kb="KB5005463")])
    ingest_asset(asset, rows=rows1)
    gone_before = WinupdItem.objects.get(asset=asset, kb="KB5005463")
    last_seen_before = gone_before.last_seen

    rows2, report2 = make_report([make_row()])
    state = ingest_asset(asset, rows=rows2)

    gone = WinupdItem.objects.get(asset=asset, kb="KB5005463")
    assert gone.present is False
    assert gone.last_seen == last_seen_before  # tombstoning never bumps last_seen
    assert gone.report_id == report2  # the tombstoning report wrote the row
    assert gone.first_seen == gone_before.first_seen
    assert state.history_count == 1
    # tombstones disappear from the current APIs/counts
    assert WinupdItem.objects.filter(asset=asset, present=True).count() == 1


def test_reappearing_event_reuses_row_and_preserves_first_seen(asset):
    rows1, _ = make_report([make_row()])
    ingest_asset(asset, rows=rows1)
    original = WinupdItem.objects.get(asset=asset)

    rows2, _ = make_report([state_only_row()])
    ingest_asset(asset, rows=rows2)
    assert WinupdItem.objects.get(asset=asset).present is False

    rows3, _ = make_report([make_row()])
    ingest_asset(asset, rows=rows3)
    revived = WinupdItem.objects.get(asset=asset)
    assert revived.id == original.id  # row reused, not re-created
    assert revived.present is True
    assert revived.first_seen == original.first_seen  # first_seen preserved
    assert revived.last_seen > original.last_seen


def test_retention_deletes_only_old_tombstones(asset):
    rows1, _ = make_report([make_row(), make_row(kb="KB5005463")])
    ingest_asset(asset, rows=rows1)
    rows2, _ = make_report([make_row()])
    ingest_asset(asset, rows=rows2)
    old = WinupdItem.objects.get(asset=asset, kb="KB5005463")
    assert old.present is False

    # a recent tombstone survives
    assert cleanup_tombstones(asset=asset) == 0
    # age it beyond the retention window
    WinupdItem.objects.filter(id=old.id).update(
        last_seen=timezone.now() - timezone.timedelta(days=31)
    )
    assert cleanup_tombstones(asset=asset) == 1
    assert not WinupdItem.objects.filter(id=old.id).exists()
    # the still-present row is never touched by retention
    assert WinupdItem.objects.filter(asset=asset, present=True).count() == 1


def test_retention_scoped_to_one_asset(asset, db):
    from asset.inventory_base.models import InventoryBase

    other = InventoryBase.objects.create(name="WIN-002", uuid="uuid-win-002")
    for machine in (asset, other):
        rows1, _ = make_report([make_row()])
        ingest_asset(machine, rows=rows1)
        rows2, _ = make_report([state_only_row()])
        ingest_asset(machine, rows=rows2)
    WinupdItem.objects.filter(present=False).update(
        last_seen=timezone.now() - timezone.timedelta(days=31)
    )
    assert cleanup_tombstones(asset=asset) == 1
    assert WinupdItem.objects.filter(asset=other, present=False).count() == 1
    assert cleanup_tombstones() == 1  # fleet-wide pass gets the rest


def test_tombstone_retention_window_starts_at_disappearance(asset):
    """B1 regression: because last_seen advances on every report where the
    event is present, a tombstone's retention window starts at actual
    disappearance. With the old unchanged-row skip, last_seen would stay
    stale and the tombstone would be deleted immediately."""
    rows1, _ = make_report([make_row()])
    ingest_asset(asset, rows=rows1)
    # simulate an item whose last_seen was not advanced for a long time
    WinupdItem.objects.filter(asset=asset).update(
        last_seen=timezone.now() - timezone.timedelta(days=31)
    )
    # a new report where the event is still present advances last_seen (B1)
    rows2, _ = make_report([make_row()])
    ingest_asset(asset, rows=rows2)
    item = WinupdItem.objects.get(asset=asset)
    assert item.last_seen > timezone.now() - timezone.timedelta(days=1)

    # now it disappears: tombstone
    rows3, _ = make_report([state_only_row()])
    ingest_asset(asset, rows=rows3)
    item.refresh_from_db()
    assert item.present is False
    # retention must NOT delete it: it disappeared only now
    assert cleanup_tombstones(asset=asset) == 0
    assert WinupdItem.objects.filter(id=item.id).exists()


# ---- staleness ------------------------------------------------------------------


def test_is_stale_logic(asset):
    from datetime import timedelta

    from asset.inventory_base.models import InventoryBase

    assert is_stale(None, asset) is True
    rows, _ = make_report([make_row()])
    state = ingest_asset(asset, rows=rows)
    assert is_stale(state, asset) is False

    # inventory moved past the last applied report -> stale
    InventoryBase.objects.filter(id=asset.id).update(
        last_update=timezone.now() + timedelta(minutes=5)
    )
    asset.refresh_from_db()
    assert is_stale(state, asset) is True

    # last_error keeps the asset retryable even without new inventory data
    InventoryBase.objects.filter(id=asset.id).update(
        last_update=state.inventory_last_update
    )
    asset.refresh_from_db()
    state.last_error = "boom"
    assert is_stale(state, asset) is True
    state.last_error = ""
    assert is_stale(state, asset) is False

    # never successfully applied -> stale
    state.inventory_last_update = None
    assert is_stale(state, asset) is True


def test_is_stale_state_without_section_is_stale_even_if_unchanged(asset):
    """B3: an asset that has a WinupdState but no stored section is stale
    even when last_update is unchanged, so ingestion reaches missing-report
    handling instead of silently keeping outdated data."""
    rows, _ = make_report([make_row()])
    state = ingest_asset(asset, rows=rows)
    assert is_stale(state, asset, has_section=True) is False
    assert is_stale(state, asset, has_section=False) is True


def test_missing_section_reaches_error_handling_under_lock(section_asset):
    """B3: the under-lock recheck lets a state-but-no-section asset reach
    missing-report handling: last_error is recorded and the last good items
    are preserved."""
    from asset.inventory_section.models import InventorySection

    rows, report_id = make_report([make_row()])
    store_report(section_asset, rows)
    state = ingest_asset(section_asset)
    item_before = WinupdItem.objects.get(asset=section_asset)
    assert item_before.present is True

    # the section disappears (agent stops reporting / template changed)
    InventorySection.objects.filter(base=section_asset).delete()
    with pytest.raises(ReportError):
        ingest_asset(section_asset, only_if_stale=True)

    state.refresh_from_db()
    assert state.last_error  # missing report recorded
    assert state.last_report_id == report_id  # last good marker kept
    item_after = WinupdItem.objects.get(asset=section_asset)
    assert item_after.present is True  # items preserved
    assert item_after.last_seen == item_before.last_seen


def test_ingest_if_stale_is_cheap_noop(section_asset):
    rows, _ = make_report([make_row()])
    store_report(section_asset, rows)
    ingest_asset(section_asset)
    item_ids = list(
        WinupdItem.objects.filter(asset=section_asset).values_list("id", flat=True)
    )
    with CaptureQueriesContext(connection) as queries:
        ingest_if_stale(section_asset)
    assert _write_queries(queries) == []
    assert sorted(
        WinupdItem.objects.filter(asset=section_asset).values_list("id", flat=True)
    ) == sorted(item_ids)


def test_only_if_stale_rechecks_under_lock(asset):
    """A fresh state is not re-ingested even when rows are passed explicitly."""
    rows1, report1 = make_report([make_row()])
    state = ingest_asset(asset, rows=rows1)
    rows2, _ = make_report([make_row(kb="KB9999999")])
    with CaptureQueriesContext(connection) as queries:
        state2 = ingest_asset(asset, rows=rows2, only_if_stale=True)
    assert _write_queries(queries) == []
    assert state2.last_report_id == report1
    assert WinupdItem.objects.filter(asset=asset, present=True).count() == 1


# ---- atomicity (replaces the old exception-swallowing test) --------------------


def test_ingest_is_atomic_on_error(asset, monkeypatch):
    """A failing write must roll back state AND items, not half-apply."""
    rows1, report1 = make_report([make_row()])
    ingest_asset(asset, rows=rows1)

    def boom(*args, **kwargs):
        raise RuntimeError("boom")

    monkeypatch.setattr(WinupdItem.objects, "bulk_create", boom)
    rows2, _ = make_report([make_row(kb="KB0000001")])
    with pytest.raises(RuntimeError):
        ingest_asset(asset, rows=rows2)

    # the previous snapshot survived completely
    state = WinupdState.objects.get(asset=asset)
    assert state.last_report_id == report1
    assert state.history_count == 1
    items = WinupdItem.objects.filter(asset=asset)
    assert items.count() == 1
    assert items.get().kb == "KB5031354"
    assert items.get().present is True


# ---- one-SQL read -----------------------------------------------------------------


def test_get_section_rows_uses_one_sql_statement(section_asset):
    rows, _ = make_report([make_row(kb=f"KB{i:07d}") for i in range(50)])
    store_report(section_asset, rows)
    with CaptureQueriesContext(connection) as queries:
        read = get_section_rows(section_asset)
    assert len(queries) == 1, [q["sql"] for q in queries]
    assert len(read) == 50
    assert all(row["event_id"] for row in read)
    assert all(row["report_id"] for row in read)


def test_get_section_rows_one_statement_regardless_of_row_count(section_asset):
    rows, _ = make_report([make_row()])
    store_report(section_asset, rows)
    with CaptureQueriesContext(connection) as small:
        get_section_rows(section_asset)
    rows, _ = make_report([make_row(kb=f"KB{i:07d}") for i in range(200)])
    store_report(section_asset, rows)
    with CaptureQueriesContext(connection) as large:
        get_section_rows(section_asset)
    assert len(small) == len(large) == 1


def test_assets_with_section(section_asset, asset):
    rows, _ = make_report([make_row()])
    store_report(section_asset, rows)
    assert list(assets_with_section()) == [section_asset]


# ---- one-time identity-epoch upgrade boundary ---------------------------------
#
# The pre-contract collector emitted DATE as local ToString('s'); the current
# collector emits UTC ISO ('...Z'). DATE is part of the EVENT_ID base, so
# backfilled legacy EVENT_IDs cannot match the first post-upgrade report even
# for the same logical event. The first valid report applied to an asset is
# therefore an explicit one-time identity-epoch boundary (see
# ingestion._upsert_events).


def _legacy_rows(asset, classic_rows):
    """Simulate pre-upgrade rows: migration-0003-style backfilled EVENT_IDs
    computed from the stored OLD-format values, report_id="" (legacy epoch),
    plus a state row without report tracking."""
    from collections import defaultdict

    occurrences = defaultdict(int)
    items = []
    for row in classic_rows:
        base = event_base(row)
        occurrences[base] += 1
        items.append(
            WinupdItem(
                asset=asset,
                kb=str(row.get("kb", ""))[:32],
                title=str(row.get("title", ""))[:512],
                date=str(row.get("date", ""))[:64],
                operation=str(row.get("operation", ""))[:32],
                status=str(row.get("status", ""))[:32],
                result_code=str(row.get("result_code", ""))[:8],
                support_url=str(row.get("support_url", ""))[:1024],
                description=str(row.get("description", ""))[:10000],
                source=str(row.get("source", ""))[:16],
                event_id=event_id(base, occurrences[base]),
                report_id="",
                present=True,
            )
        )
    WinupdItem.objects.bulk_create(items)
    WinupdState.objects.create(
        asset=asset, history_count=len(items), last_scan=timezone.now()
    )
    return list(WinupdItem.objects.filter(asset=asset))


def _age_rows(asset, days=100):
    stamp = timezone.now() - timezone.timedelta(days=days)
    WinupdItem.objects.filter(asset=asset).update(first_seen=stamp, last_seen=stamp)


def test_identity_epoch_boundary_replaces_legacy_rows(asset):
    """First valid post-upgrade report: old-identity rows are replaced
    outright - no tombstoned duplicates linger - and the one-time first_seen
    reset happens exactly here."""
    legacy = _legacy_rows(
        asset,
        [
            make_row(date="2023-10-12T18:04:12"),  # old local format
            make_row(kb="KB5005463", date="2023-09-12T10:00:00", status="Failed"),
        ],
    )
    _age_rows(asset)
    legacy_ids = {item.id for item in legacy}
    legacy_first_seen = legacy[0].first_seen

    # same logical events, new UTC ISO date format -> different EVENT_IDs
    rows, report_id = make_report(
        [
            make_row(date="2023-10-12T18:04:12.000Z"),
            make_row(kb="KB5005463", date="2023-09-12T10:00:00.000Z", status="Failed"),
        ]
    )
    state = ingest_asset(asset, rows=rows)

    assert not WinupdItem.objects.filter(id__in=legacy_ids).exists()  # replaced
    items = list(WinupdItem.objects.filter(asset=asset))
    assert len(items) == 2  # no duplicates
    assert all(item.present for item in items)
    assert all(item.report_id == report_id for item in items)
    assert state.last_report_id == report_id
    assert state.history_count == 2
    # the documented one-time first_seen reset (unavoidable: DATE is part of
    # the identity base and its format changed)
    assert all(item.first_seen > legacy_first_seen for item in items)


def test_identity_epoch_boundary_keeps_matching_rows_and_first_seen(asset):
    """Legacy rows whose identity base is format-independent (empty DATE)
    match the new report and are updated in place: first_seen preserved, and
    even an unchanged matched row leaves the legacy epoch (report_id="") via
    the metadata-only advance (B1)."""
    legacy = _legacy_rows(
        asset,
        [
            make_row(kb="KB5005463", date="", source="hotfix"),
            make_row(kb="KB5005464", date="", source="hotfix"),
        ],
    )
    _age_rows(asset)
    before = {
        item.kb: (item.id, item.first_seen, item.last_seen)
        for item in WinupdItem.objects.filter(asset=asset)
    }

    # one row changes content (status), one is byte-identical
    rows, report_id = make_report(
        [
            make_row(kb="KB5005463", date="", source="hotfix", status="Failed"),
            make_row(kb="KB5005464", date="", source="hotfix"),
        ]
    )
    ingest_asset(asset, rows=rows)
    items = {item.kb: item for item in WinupdItem.objects.filter(asset=asset)}
    assert set(items) == {"KB5005463", "KB5005464"}
    changed = items["KB5005463"]
    assert changed.id == before["KB5005463"][0]  # updated in place, not replaced
    assert changed.first_seen == before["KB5005463"][1]
    assert changed.status == "Failed"
    assert changed.report_id == report_id
    unchanged = items["KB5005464"]
    assert unchanged.id == before["KB5005464"][0]
    assert unchanged.first_seen == before["KB5005464"][1]  # preserved
    assert unchanged.report_id == report_id  # B1: left report_id="" via metadata
    assert unchanged.last_seen > before["KB5005464"][2]


def test_identity_epoch_boundary_fires_only_once(asset):
    """After the boundary, normal semantics resume: missing events are
    tombstoned (not deleted) and reappearing events keep first_seen."""
    _legacy_rows(asset, [make_row(date="2023-10-12T18:04:12")])
    rows1, report1 = make_report([make_row(date="2023-10-12T18:04:12.000Z")])
    ingest_asset(asset, rows=rows1)  # boundary
    first = WinupdItem.objects.get(asset=asset)
    assert first.report_id == report1

    rows2, report2 = make_report([state_only_row()])
    ingest_asset(asset, rows=rows2)
    item = WinupdItem.objects.get(asset=asset)
    assert item.present is False  # normal tombstone, row still exists
    assert item.report_id == report2

    first_seen = item.first_seen
    rows3, _ = make_report([make_row(date="2023-10-12T18:04:12.000Z")])
    ingest_asset(asset, rows=rows3)
    revived = WinupdItem.objects.get(asset=asset)
    assert revived.id == item.id
    assert revived.present is True
    assert revived.first_seen == first_seen  # stable IDs preserve first_seen


def test_identity_epoch_boundary_waits_for_a_valid_report(asset):
    """Rejected reports never trigger the boundary; legacy rows (the last
    good snapshot) stay visible until a valid report arrives."""
    legacy = _legacy_rows(asset, [make_row(date="2023-10-12T18:04:12")])
    legacy_ids = {item.id for item in legacy}

    with pytest.raises(ReportError):
        ingest_asset(asset, rows=[make_row(date="2023-10-12T18:04:12")])
    assert WinupdItem.objects.filter(id__in=legacy_ids).count() == 1

    with pytest.raises(ReportError):
        ingest_asset(
            asset, rows=make_report([make_row(date="2023-10-12T18:04:12.000Z")], error="boom")[0]
        )
    assert WinupdItem.objects.filter(id__in=legacy_ids).count() == 1

    rows, _ = make_report([make_row(date="2023-10-12T18:04:12.000Z")])
    ingest_asset(asset, rows=rows)
    assert not WinupdItem.objects.filter(id__in=legacy_ids).exists()
