"""Hourly winupdateIngest automation, runtime-registered without core edits.

Candidates are current-section assets UNION assets with WinupdState (evaluated
once per pass), processed in bounded chunks with per-chunk state/asset/
section-generation prefetch.
Reentrancy uses an extension-owned owner-token+heartbeat claim, never core
Scheduler.last_execution. Contention raises WorkerSkipped through the core task
wrapper so core does not save a successful execution or postpone scheduling.
"""

import logging
import sys
import threading
import types
import uuid
from datetime import timedelta

from asset.inventory_base.models import InventoryBase
from asset.inventory_section.models import InventorySection
from automation.scheduler.models import Scheduler
from automation.tasks.abstractTask import AbstractTask
from django.db import IntegrityError, connection, transaction
from django.db.models import Max, Q
from django.utils import timezone

from .ingestion import (
    SECTION_NAME,
    ReportError,
    cleanup_tombstones,
    ingest_asset,
    is_stale,
)
from .models import WinupdState, WinupdWorkerClaim

logger = logging.getLogger("extensions.winupdate")

TASK_NAME = "winupdateIngest"
TASK_CLASS_NAME = "WinupdateIngest"
SCHEDULER_NAME = TASK_NAME
SCHEDULER_DESCRIPTION = (
    "WinUpdate: ingest reported WinUpd WIN section data into the winupdate tables"
)
WORKER_CHUNK_SIZE = 250
CLAIM_STALE = timedelta(minutes=5)
HEARTBEAT_SECONDS = 15


class WorkerError(Exception):
    """Unexpected worker failure; one-hour Scheduler backoff was applied."""


class WorkerSkipped(Exception):
    """Contention/lost claim: core must not record a successful execution."""


class WinupdateIngest(AbstractTask):
    def execute(self):
        result = run_worker()
        if not result.get("claimed", False):
            raise WorkerSkipped("winupdate worker claim not acquired")


def register_task():
    """Register the core-convention task path at runtime, idempotently."""
    import automation.tasks

    setattr(automation.tasks, TASK_NAME, WinupdateIngest)
    module_name = f"automation.tasks.{TASK_NAME}"
    if module_name not in sys.modules:
        module = types.ModuleType(module_name)
        module.__doc__ = "Runtime-registered winupdate automation task module."
        setattr(module, TASK_CLASS_NAME, WinupdateIngest)
        sys.modules[module_name] = module


def _apply_backoff():
    """Best-effort one-hour failure backoff; never used for contention skips."""
    try:
        Scheduler.objects.filter(name=SCHEDULER_NAME).update(
            last_execution=timezone.now()
        )
    except Exception:
        logger.exception("winupdate worker: could not apply scheduler backoff")


def _claim_run(now):
    """Return a new owner token, or None when another fresh claim exists."""
    token = uuid.uuid4()
    try:
        with transaction.atomic():
            WinupdWorkerClaim.objects.create(
                key=TASK_NAME, owner_token=token, heartbeat=now
            )
        return token
    except IntegrityError:
        pass
    claimed = WinupdWorkerClaim.objects.filter(
        key=TASK_NAME, heartbeat__lt=now - CLAIM_STALE
    ).update(owner_token=token, heartbeat=now)
    return token if claimed else None


def _release_claim(token):
    """Owner-conditional release; a stolen/expired claim is never deleted."""
    try:
        WinupdWorkerClaim.objects.filter(
            key=TASK_NAME, owner_token=token
        ).delete()
    except Exception:
        logger.exception("winupdate worker: could not release claim")


def _heartbeat(token, stop, lost):
    """Keep a long run's claim alive; mark loss on error or ownership change."""
    try:
        while not stop.wait(HEARTBEAT_SECONDS):
            updated = WinupdWorkerClaim.objects.filter(
                key=TASK_NAME, owner_token=token
            ).update(heartbeat=timezone.now())
            if not updated:
                lost.set()
                return
    except Exception:
        logger.exception("winupdate worker: heartbeat failed")
        lost.set()
    finally:
        connection.close()


def _candidate_assets():
    section_asset_ids = InventorySection.objects.filter(
        template_section__name=SECTION_NAME
    ).values_list("base_id", flat=True)
    state_asset_ids = WinupdState.objects.values_list("asset_id", flat=True)
    return InventoryBase.objects.filter(
        Q(id__in=section_asset_ids) | Q(id__in=state_asset_ids)
    ).distinct()


def iter_stale_asset_ids(chunk_size=WORKER_CHUNK_SIZE):
    """Yield stale IDs with bounded queries per keyset chunk.

    The candidate id list is evaluated ONCE (the InventorySection/WinupdState
    subqueries in _candidate_assets are not re-run per chunk); only ids are
    materialized, so the memory cost is 8 bytes per candidate asset.
    """
    candidate_ids = list(_candidate_assets().order_by("id").values_list("id", flat=True))
    for chunk_start in range(0, len(candidate_ids), chunk_size):
        chunk = candidate_ids[chunk_start : chunk_start + chunk_size]
        states = WinupdState.objects.filter(asset_id__in=chunk).in_bulk(
            field_name="asset_id"
        )
        assets = InventoryBase.objects.filter(id__in=chunk).in_bulk()
        section_rows = (
            InventorySection.objects.filter(
                base_id__in=chunk, template_section__name=SECTION_NAME
            )
            .values("base_id")
            .annotate(generation=Max("id"))
        )
        generations = {
            row["base_id"]: row["generation"] for row in section_rows
        }
        for asset_id in chunk:
            asset = assets.get(asset_id)
            if asset is None:
                continue
            generation = generations.get(asset_id)
            if is_stale(
                states.get(asset_id),
                asset,
                has_section=asset_id in generations,
                section_generation=generation,
            ):
                yield asset_id


def run_worker(chunk_size=WORKER_CHUNK_SIZE, now=None):
    """Run one claimed fleet pass; direct callers get claimed=False on skip."""
    now = now or timezone.now()
    if not Scheduler.objects.filter(name=SCHEDULER_NAME).exists():
        return {"claimed": False, "processed": 0, "rejected": 0, "unexpected": 0}
    token = _claim_run(now)
    if token is None:
        return {"claimed": False, "processed": 0, "rejected": 0, "unexpected": 0}

    stop = threading.Event()
    lost = threading.Event()
    heartbeat = threading.Thread(
        target=_heartbeat, args=(token, stop, lost), daemon=True
    )
    heartbeat.start()
    processed = 0
    rejected = 0
    unexpected = []
    try:
        for asset_id in iter_stale_asset_ids(chunk_size):
            if lost.is_set():
                raise WorkerSkipped("winupdate worker claim lost")
            try:
                ingest_asset(asset_id, only_if_stale=True)
                processed += 1
            except ReportError as exc:
                rejected += 1
                logger.warning(
                    "winupdate worker: asset %s report rejected: %s", asset_id, exc
                )
            except Exception:
                unexpected.append(asset_id)
                logger.exception(
                    "winupdate worker: asset %s ingestion failed", asset_id
                )
        cleanup_tombstones(now=now)
        if lost.is_set():
            raise WorkerSkipped("winupdate worker claim lost")
        if unexpected:
            raise WorkerError(
                f"winupdate worker: {len(unexpected)} asset(s) failed unexpectedly "
                f"(first: asset {unexpected[0]})"
            )
    except WorkerSkipped:
        raise
    except Exception:
        _apply_backoff()
        raise
    finally:
        stop.set()
        heartbeat.join(timeout=5)
        _release_claim(token)
    logger.info(
        "winupdate worker finished: %s asset(s) ingested, %s report(s) rejected",
        processed,
        rejected,
    )
    return {
        "claimed": True,
        "processed": processed,
        "rejected": rejected,
        "unexpected": 0,
    }
