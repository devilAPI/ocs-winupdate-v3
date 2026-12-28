"""Tests for the hourly winupdateIngest automation worker.

Covers runtime task registration (no core edits), the union candidate set
(section assets + state assets), bounded chunked processing with per-chunk
prefetch, per-asset error continuation, the atomic reentrancy claim, the
one-hour scheduler backoff on failure, retention integration, and the real
core automation command path.
"""

import pytest
from django.core.management import call_command
from django.utils import timezone
from django.utils.module_loading import import_string

from asset.inventory_base.models import InventoryBase
from automation.scheduler.models import Scheduler
from extensions.winupdate import worker
from extensions.winupdate.ingestion import ReportError
from extensions.winupdate.models import WinupdItem, WinupdState
from extensions.winupdate.tests.report_factory import (
    make_report,
    make_row,
    state_only_row,
    store_report,
)
from extensions.winupdate.worker import (
    SCHEDULER_NAME,
    WinupdateIngest,
    iter_stale_asset_ids,
    register_task,
    run_worker,
)


@pytest.fixture
def win_template(db):
    from inventory.template.models import Template

    template = Template.objects.create(name="Windows", os="WIN")
    call_command("winupdate_setup", verbosity=0)
    return template


def _asset_with_report(template, name, rows):
    asset = InventoryBase.objects.create(
        name=name,
        uuid=f"uuid-{name}",
        osname="Microsoft Windows 11 Pro",
        template=template,
    )
    store_report(asset, rows)
    return asset


def _touch(asset):
    """Bump asset.last_update like a real inventory contact would, so the
    asset becomes stale again after new section data was stored."""
    InventoryBase.objects.filter(id=asset.id).update(last_update=timezone.now())
    asset.refresh_from_db()
    return asset


def _winupdate_writes(queries):
    return [
        q["sql"]
        for q in queries
        if q["sql"].lstrip().upper().startswith(("INSERT", "UPDATE", "DELETE"))
        and "winupdate_" in q["sql"]
    ]


# ---- runtime registration ----------------------------------------------------


def test_task_registered_in_core_namespace():
    """AppConfig.ready() registered the task; core's import_string resolves it."""
    register_task()  # idempotent re-registration must not fail
    assert import_string("automation.tasks.winupdateIngest") is WinupdateIngest
    assert (
        import_string("automation.tasks.winupdateIngest.WinupdateIngest")
        is WinupdateIngest
    )


def test_task_class_follows_core_calling_convention(monkeypatch):
    """Core does task_class().execute(); that must run the worker."""
    called = {}

    def fake_run(chunk_size=worker.WORKER_CHUNK_SIZE, now=None):
        called["ran"] = True
        return {"claimed": True, "processed": 0, "rejected": 0, "unexpected": 0}

    monkeypatch.setattr(worker, "run_worker", fake_run)
    WinupdateIngest().execute()
    assert called.get("ran") is True


def test_setup_creates_hourly_scheduler_row(win_template):
    row = Scheduler.objects.get(name=SCHEDULER_NAME)
    assert row.recurrence == "hourly"
    assert row.active is True


# ---- chunked processing --------------------------------------------------------


def test_worker_ingests_stale_assets(win_template):
    rows_a, _ = make_report([make_row()])
    rows_b, _ = make_report([make_row(kb="KB5005463")])
    asset_a = _asset_with_report(win_template, "WK-001", rows_a)
    asset_b = _asset_with_report(win_template, "WK-002", rows_b)

    result = run_worker()
    assert result["claimed"] is True
    assert result["processed"] == 2
    assert result["rejected"] == 0
    assert WinupdState.objects.filter(asset=asset_a).exists()
    assert WinupdState.objects.filter(asset=asset_b).exists()
    assert WinupdItem.objects.filter(asset=asset_a, present=True).count() == 1


def test_worker_skips_fresh_assets(win_template):
    rows, _ = make_report([make_row()])
    asset = _asset_with_report(win_template, "WK-010", rows)
    run_worker()
    state = WinupdState.objects.get(asset=asset)
    assert state.last_report_id

    # second pass one hour later: claim succeeds, nothing is stale, and no
    # winupdate table is written
    from django.db import connection
    from django.test.utils import CaptureQueriesContext

    with CaptureQueriesContext(connection) as queries:
        result = run_worker(now=timezone.now() + timezone.timedelta(hours=2))
    assert result["claimed"] is True
    assert result["processed"] == 0
    writes = _winupdate_writes(queries)
    # Claim INSERT/DELETE and retention DELETE are allowed; no state/item write.
    assert not [
        sql for sql in writes
        if ("winupdstate" in sql or "winupditem" in sql)
        and not sql.lstrip().upper().startswith("DELETE")
    ]
    assert len(writes) <= 3  # claim INSERT/DELETE + optional retention DELETE


def test_worker_chunks_are_bounded(win_template):
    """IDs are processed in bounded keyset chunks with per-chunk prefetch."""
    assets = []
    for index in range(5):
        rows, _ = make_report([make_row(kb=f"KB{index:07d}")])
        assets.append(_asset_with_report(win_template, f"WK-C{index}", rows))

    from django.db import connection
    from django.test.utils import CaptureQueriesContext

    with CaptureQueriesContext(connection) as queries:
        ids = list(iter_stale_asset_ids(chunk_size=2))
    assert ids == [asset.id for asset in assets]
    # candidate ids are evaluated ONCE (1 query, not re-run per chunk);
    # per chunk: states + assets + section presence = 3 queries;
    # 3 chunks -> 10; assert a hard bound, not exact.
    assert len(queries) <= 11, [q["sql"] for q in queries]


def test_worker_unions_state_assets_without_section(win_template):
    """B3: an asset with a WinupdState but no stored section is a worker
    candidate and reaches missing-report handling (items preserved)."""
    asset = InventoryBase.objects.create(
        name="WK-NOSEC", uuid="uuid-wk-nosec", osname="Microsoft Windows 11 Pro"
    )
    WinupdState.objects.create(
        asset=asset,
        history_count=1,
        last_scan=timezone.now(),
        inventory_last_update=asset.last_update,
        last_report_id="11111111-1111-1111-1111-111111111111",
    )
    item = WinupdItem.objects.create(
        asset=asset, kb="KB0000001", event_id="a" * 64, present=True
    )

    result = run_worker()
    assert result["claimed"] is True
    assert result["rejected"] == 1  # missing report rejected, not silently kept
    state = WinupdState.objects.get(asset=asset)
    assert state.last_error
    item.refresh_from_db()
    assert item.present is True  # last good items preserved


def test_worker_continues_past_report_errors(win_template):
    """An invalid report on one asset must not stop the others and must not
    raise (expected, retryable outcome - no WorkerError, no error backoff)."""
    good_rows, _ = make_report([make_row()])
    good = _asset_with_report(win_template, "WK-GOOD", good_rows)
    bad = _asset_with_report(win_template, "WK-BAD", [make_row()])  # legacy format

    result = run_worker()
    assert result["claimed"] is True
    assert result["processed"] == 1
    assert result["rejected"] == 1
    assert WinupdState.objects.get(asset=good).last_report_id
    bad_state = WinupdState.objects.get(asset=bad)
    assert bad_state.last_error


def test_run_worker_claim_skips_recent_run(win_template):
    """A live owner-token claim excludes contenders without touching Scheduler."""
    row = Scheduler.objects.get(name=SCHEDULER_NAME)
    before = row.last_execution
    now = timezone.now()
    token = worker._claim_run(now)
    assert token is not None
    try:
        assert worker._claim_run(now) is None
        row.refresh_from_db()
        assert row.last_execution == before
    finally:
        worker._release_claim(token)
    # Release is owner-conditional and a later run can claim cleanly.
    later = worker._claim_run(timezone.now())
    assert later is not None
    worker._release_claim(later)

def test_worker_backoff_on_unexpected_per_asset_error(win_template, monkeypatch):
    """Unexpected per-asset errors are collected while the run continues;
    afterwards the one-hour backoff is applied and WorkerError raised."""
    good_rows, _ = make_report([make_row()])
    good = _asset_with_report(win_template, "WK-OK", good_rows)
    bad = _asset_with_report(win_template, "WK-BOOM", make_report([make_row(kb="KB1")])[0])

    real_ingest = worker.ingest_asset

    def flaky(asset, **kwargs):
        if asset == bad.id or getattr(asset, "pk", None) == bad.id:
            raise RuntimeError("database hiccup")
        return real_ingest(asset, **kwargs)

    monkeypatch.setattr(worker, "ingest_asset", flaky)
    before = timezone.now()
    with pytest.raises(worker.WorkerError):
        run_worker()

    # the good asset was still processed (per-asset continuation)
    assert WinupdState.objects.get(asset=good).last_report_id
    # backoff: last_execution stamped before raising so core waits an hour
    row = Scheduler.objects.get(name=SCHEDULER_NAME)
    assert row.last_execution is not None
    assert row.last_execution >= before


def test_worker_backoff_on_task_level_failure(win_template, monkeypatch):
    def boom(chunk_size=worker.WORKER_CHUNK_SIZE):
        raise RuntimeError("chunk iteration failed")

    monkeypatch.setattr(worker, "iter_stale_asset_ids", boom)
    before = timezone.now()
    with pytest.raises(RuntimeError):
        run_worker()
    row = Scheduler.objects.get(name=SCHEDULER_NAME)
    assert row.last_execution is not None
    assert row.last_execution >= before


def test_worker_skips_when_scheduler_row_missing(db, monkeypatch):
    """Without the provisioned Scheduler row the worker skips (nothing is
    scheduled); a claim database error still lets the run proceed."""
    def boom(chunk_size=worker.WORKER_CHUNK_SIZE):
        raise RuntimeError("task failure")

    monkeypatch.setattr(worker, "iter_stale_asset_ids", boom)
    # no Scheduler row (setup not run): claim finds nothing -> skip, no raise
    result = run_worker()
    assert result["claimed"] is False

    # claim database error: best effort -> the run proceeds and fails loudly
    from inventory.template.models import Template

    Template.objects.create(name="Windows", os="WIN")
    call_command("winupdate_setup", verbosity=0)

    def broken_claim(now):
        raise RuntimeError("claim db down")

    monkeypatch.setattr(worker, "_claim_run", broken_claim)
    with pytest.raises(RuntimeError):
        run_worker()


# ---- core automation command path (S5) -----------------------------------------


def test_core_automation_command_runs_worker(win_template):
    """End-to-end through core's real automation command: import_string +
    execute + history + last_execution."""
    from automation.history.models import History

    rows, report_id = make_report([make_row()])
    asset = _asset_with_report(win_template, "WK-CORE", rows)

    call_command("automation", force=SCHEDULER_NAME, verbosity=0)

    state = WinupdState.objects.get(asset=asset)
    assert state.last_report_id == report_id
    row = Scheduler.objects.get(name=SCHEDULER_NAME)
    assert row.last_execution is not None  # core marked the run
    assert History.objects.filter(scheduler=row).exists()


def test_core_automation_forced_rerun_is_claim_skipped(win_template, monkeypatch):
    """Core contention raises a skip and cannot save last_execution."""
    rows, _ = make_report([make_row()])
    _asset_with_report(win_template, "WK-CORE2", rows)
    call_command("automation", force=SCHEDULER_NAME, verbosity=0)
    token = worker._claim_run(timezone.now())
    assert token is not None
    row = Scheduler.objects.get(name=SCHEDULER_NAME)
    before = row.last_execution
    calls = []
    monkeypatch.setattr(
        worker, "iter_stale_asset_ids", lambda chunk_size=250: calls.append(1)
    )
    try:
        # Core logs the dedicated skip as a failed task and does not save success.
        call_command("automation", force=SCHEDULER_NAME, verbosity=0)
        assert calls == []
        row.refresh_from_db()
        assert row.last_execution == before
    finally:
        worker._release_claim(token)


# ---- retention integration -------------------------------------------------------


def test_worker_applies_retention(win_template):
    rows1, _ = make_report([make_row()])
    asset = _asset_with_report(win_template, "WK-RET", rows1)
    start = timezone.now()
    run_worker(now=start)
    assert WinupdItem.objects.filter(asset=asset, present=True).count() == 1

    # tombstone the event via a state-only report (new inventory contact)
    store_report(asset, make_report([state_only_row()])[0])
    _touch(asset)
    run_worker(now=start + timezone.timedelta(hours=2))
    item = WinupdItem.objects.get(asset=asset)
    assert item.present is False

    WinupdItem.objects.filter(id=item.id).update(
        last_seen=timezone.now() - timezone.timedelta(days=31)
    )
    run_worker(now=start + timezone.timedelta(hours=4))
    assert not WinupdItem.objects.filter(id=item.id).exists()
