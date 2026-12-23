#!/usr/bin/env python3
"""Coordinated recovery for a failed WinUpdate install or upgrade.

Reads the pre-install snapshot written by snapshot.py and restores every
piece of WinUpdate-namespaced state the failed run modified. Deployment-review
hardening (fail closed, never destroy shared state):

  1. Migration reversal: only this extension's migrations are reversed, to
     the exact prior migration target captured in the snapshot ('zero' when
     the extension was not installed before). The reversal runs in a child
     process so the parent never loads the - possibly broken - freshly
     deployed extension code. Before reversing, a read-only emulation of the
     core manifest sync refuses to run when it would create/update OTHER
     extensions' registry rows. After reversing, the native schema signature
     of every extension table is compared against the snapshot: if migration
     names match but the schema differs (e.g. MySQL implicit-commit DDL left
     a partial change), recovery FAILS CLOSED instead of restoring data into
     an unknown schema. A guarded raw-SQL fallback removes residual migration
     rows and drops only tables that did not exist before, and only when
     every snapshotted table still has exactly its snapshotted schema.
  2. Data restore: extension tables are refilled from the snapshot only when
     their current schema signature matches the snapshot exactly. This covers
     migration 0002's irreversible data cleaning - pre-install rows come back
     verbatim.
  3. Targeted row restore WITHOUT deleting pre-existing parents: registry,
     scheduler, Section and Field rows are UPDATEd in place by primary key
     (QuerySet.update - no delete, so no FK cascade into InventorySection /
     InventoryField / automation History dependents), inserted when missing,
     and only rows whose primary key is NOT in the snapshot (i.e. created by
     the failed run inside our namespace) are deleted. Other extensions'
     registry rows are never deleted - a mismatch fails verification.
  4. Full ContentType AND Permission rows of the extension's app label are
     restored exactly (delete only rows created by the failed run).
  5. WIN template last_update timestamps are restored through
     QuerySet.update() (bypasses auto_now, exact field adaptation); errors
     are FATAL, and timestamps are compared during verification.
  6. Verification compares EVERY dimension (migrations, full registry,
     scheduler, sections, fields, content types, permissions, template
     timestamps, table existence + schema signature + rows). The no-change
     short-circuit only triggers when all dimensions match.

Usage:
  recover.py --backend-dir DIR --backup-dir DIR [--verify-only]
  recover.py _migrate-child --backend-dir DIR --ext-name NAME --target TARGET

Exit codes: 0 recovered and verified · 1 recovered with problems / verification
failed (see output)
"""

import argparse
import os
import subprocess
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import installer_common as common
import snapshot as snap


def log(msg):
    print(f"    [recover] {msg}", flush=True)


def warn(msg):
    print(f"    [recover] WARNING: {msg}", file=sys.stderr, flush=True)


# ---------------------------------------------------------------------------
# Child process: the only place that loads the extension app (for migrate)
# ---------------------------------------------------------------------------

def migrate_child(argv):
    parser = argparse.ArgumentParser()
    parser.add_argument("--backend-dir", required=True)
    parser.add_argument("--ext-name", required=True)
    parser.add_argument("--target", required=True)
    args = parser.parse_args(argv)
    try:
        common.setup_django(args.backend_dir, read_only=False)
        from django.core.management import call_command

        log(f"child: reversing migrations of '{args.ext_name}' to '{args.target}'")
        call_command("migrate", args.ext_name, args.target, interactive=False)
        return 0
    except Exception as exc:  # noqa: BLE001 - reported, then exit 1
        warn(f"child: migration reversal failed: {exc}")
        return 1


# ---------------------------------------------------------------------------
# Parent
# ---------------------------------------------------------------------------

def parse_args(argv):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--backend-dir", required=True)
    parser.add_argument("--backup-dir", required=True)
    parser.add_argument("--verify-only", action="store_true",
                        help="only assess and compare against the snapshot; no writes")
    return parser.parse_args(argv)


def assess_current(snapshot):
    """Re-read the current DB state with the same capturers as the snapshot."""
    current = {
        "ext_name": snapshot["ext_name"],
        "section_name": snapshot["section_name"],
        "scheduler_name": snapshot["scheduler_name"],
        "template_oses": snapshot.get("template_oses", "WIN"),
    }
    snap.capture_registry(current, snapshot["ext_name"])
    snap.capture_migration_rows(current, snapshot["ext_name"])
    snap.capture_scheduler_rows(current, snapshot["scheduler_name"])
    snap.capture_template_rows(
        current, snapshot["section_name"], snapshot.get("template_oses", "WIN")
    )
    snap.capture_content_types_and_permissions(current, snapshot["ext_name"])
    # Tables + schema signatures (streamed capture is for writing; here we
    # dump fully for comparison).
    current["tables"] = {}
    current["table_schemas"] = {}
    for name in snap.table_names_for(snapshot["ext_name"]):
        try:
            current["tables"][name] = common.dump_table(name)
            current["table_schemas"][name] = common.schema_signature(name)
        except Exception as exc:  # noqa: BLE001 - verification must report it
            current["tables_error"] = f"{name}: {exc}"
    return current


def migration_names(rows):
    return [r["name"] for r in rows]


def run_step(label, fn, *args):
    """Run one recovery step; a crash fails the step, not the whole recovery."""
    try:
        return bool(fn(*args))
    except Exception as exc:  # noqa: BLE001 - reported, recovery continues
        warn(f"step '{label}' failed: {exc}")
        return False


def run_migrate_child(snapshot, backend_dir, folder, marker):
    """Reverse migrations in a child process that loads the extension app."""
    if not os.path.isdir(folder):
        warn("extension folder is absent; cannot run the Django migration reversal")
        return False
    touched = False
    if not os.path.isfile(marker):
        # settings.py loads the app only when __init__.py AND .installed exist
        if not os.path.isfile(os.path.join(folder, "__init__.py")):
            warn("extension folder has no __init__.py; cannot load it for migrate")
            return False
        with open(marker, "w"):
            pass
        touched = True
    target = snapshot["prior_migration_target"] or "zero"
    cmd = [
        sys.executable,
        os.path.abspath(__file__),
        "_migrate-child",
        "--backend-dir", backend_dir,
        "--ext-name", snapshot["ext_name"],
        "--target", target,
    ]
    try:
        # env inherited (DB credentials stay in the environment, never argv)
        proc = subprocess.run(cmd)
    finally:
        if touched:
            try:
                os.unlink(marker)
            except OSError:
                pass
    return proc.returncode == 0


def raw_fallback_safe(snapshot, current):
    """True when the raw-SQL fallback cannot strand data in a changed schema."""
    snapshot_names = set(migration_names(snapshot["migration_rows"]))
    current_names = set(migration_names(current["migration_rows"]))
    if snapshot_names - current_names:
        # migrations applied before but missing now cannot be re-applied raw
        return False
    existing = common.table_names()
    for table, dump in snapshot["tables"].items():
        if table not in existing:
            return False
        if common.schema_signature(table) != snapshot["table_schemas"][table]:
            return False
    return True


def apply_raw_fallback(snapshot, current):
    """Last-resort reversal when Django cannot unapply the migrations.

    Only runs when raw_fallback_safe() approved it: drops tables that did not
    exist before the install and deletes the residual migration rows. Schema
    changes to pre-existing tables are never guessed at - the safety check
    refuses those and the operator gets an honest manual-recovery message.
    """
    from django.db import connection
    from django.db.migrations.recorder import MigrationRecorder

    ext_name = snapshot["ext_name"]
    prefix = ext_name + "_"
    snapshot_tables = set(snapshot["tables"].keys())
    snapshot_names = set(migration_names(snapshot["migration_rows"]))
    current_names = set(migration_names(current["migration_rows"]))
    residuals = sorted(current_names - snapshot_names)

    existing = sorted(t for t in common.table_names() if t.startswith(prefix))
    for table in existing:
        if table not in snapshot_tables:
            warn(f"raw fallback: dropping table {table} (not present before install)")
            common.drop_table_if_exists(table)
    if residuals:
        table = MigrationRecorder.Migration._meta.db_table
        # One placeholder PER name (a single tuple binding fails on SQLite).
        placeholders = ", ".join(["%s"] * len(residuals))
        with connection.cursor() as cursor:
            cursor.execute(
                f"DELETE FROM {common.quote(table)} "
                f"WHERE app = %s AND name IN ({placeholders})",
                [ext_name, *residuals],
            )
        warn(f"raw fallback: deleted residual migration row(s): {residuals}")


def restore_tables(snapshot):
    """Refill extension tables; fail closed on any schema signature mismatch."""
    ok = True
    prefix = snapshot["ext_name"] + "_"
    existing = {t for t in common.table_names() if t.startswith(prefix)}
    snapshot_tables = set(snapshot["tables"].keys())

    for table in sorted(existing - snapshot_tables):
        warn(
            f"table {table} exists but was not present before the install; "
            "left in place for manual inspection"
        )
        ok = False

    for table, dump in sorted(snapshot["tables"].items()):
        if table not in existing:
            warn(
                f"table {table} is missing after recovery; its data is preserved "
                "in the snapshot for manual restore"
            )
            ok = False
            continue
        signature_now = common.schema_signature(table)
        if signature_now != snapshot["table_schemas"][table]:
            warn(
                f"table {table} schema signature differs from the snapshot "
                "(schema changed under unchanged migration names?); refusing "
                "to restore data into an unknown schema"
            )
            ok = False
            continue
        if common.table_columns(table) != dump["columns"]:
            warn(f"table {table} columns differ from the snapshot; skipping restore")
            ok = False
            continue
        common.replace_table_rows(table, dump["columns"], dump["rows"])
        log(f"restored {len(dump['rows'])} row(s) into {table}")
    return ok


def _restore_rows_by_pk(model, dumps, current_rows, scope_desc, delete_extra=True, guard_cascades=False):
    """Update-by-PK restore: never delete pre-existing parents.

    Order matters: rows created by the failed run (PK not in the snapshot)
    are deleted FIRST - their dependents were created in the same window, and
    deleting first avoids unique-natural-key collisions on re-insert and lets
    the subsequent snapshot updates repair any order-signal side effects.
    Pre-existing rows (PK in the snapshot) are only ever UPDATEd in place
    (QuerySet.update - no delete, so no FK cascade into dependents such as
    InventorySection / InventoryField / automation History) or INSERTed when
    missing.
    """
    from django.db import transaction

    ok = True
    pk_att = common.model_pk_attname(model)
    snapshot_pks = set()
    for dump in dumps:
        for f, v in zip(dump["fields"], dump["values"]):
            if f == pk_att:
                snapshot_pks.add(common.deserialize_value(v))
    def cascade_dependent(row):
        """Return a dependent description, or None only when deletion is safe."""
        from django.db import models

        for rel in model._meta.related_objects:
            if not (rel.one_to_many or rel.one_to_one):
                continue
            if rel.on_delete is not models.CASCADE:
                continue
            try:
                related = rel.related_model
                lookup = {rel.field.name: getattr(row, pk_att)}
                if related.objects.filter(**lookup).exists():
                    return f"{related._meta.label} via {rel.field.name}"
            except Exception as exc:  # unknown dependents => fail closed
                return f"unverifiable dependents ({exc})"
        return None

    with transaction.atomic():
        if delete_extra:
            for row in current_rows:
                if getattr(row, pk_att) not in snapshot_pks:
                    if guard_cascades:
                        dependent = cascade_dependent(row)
                        if dependent:
                            warn(
                                f"refusing to delete {scope_desc} row pk={getattr(row, pk_att)}: "
                                f"shared dependent records exist ({dependent}); manual recovery required"
                            )
                            ok = False
                            continue
                    log(f"deleting {scope_desc} row pk={getattr(row, pk_att)} "
                        "(created by the failed run, not in snapshot)")
                    row.delete()
        for dump in dumps:
            if not common.update_model_row_by_pk(model, dump):
                common.restore_model_row(model, dump, force_insert=True)
    return ok


def restore_registry(snapshot):
    """Restore the FULL registry; never delete other extensions' rows.

    Rows are matched on django_app (the registry's unique natural key): a
    current row whose django_app is in the snapshot but whose PK differs was
    re-created by the failed run and is replaced by the snapshot row; rows
    whose django_app is not in the snapshot at all are NEVER deleted - a
    mismatch with another extension's row fails verification instead.
    """
    model = common.get_model_or_none("extension", "Extension")
    if model is None:
        warn("extension.Extension model unavailable; cannot restore the registry")
        return False
    from django.db import transaction

    ext_name = snapshot["ext_name"]
    ok = True
    with transaction.atomic():
        snapshot_apps = set()
        for dump in snapshot.get("registry_rows", []):
            values = dict(zip(dump["fields"], dump["values"]))
            django_app = common.deserialize_value(values.get("django_app"))
            snapshot_apps.add(django_app)
            current = model.objects.filter(django_app=django_app).first()
            if current is None:
                common.restore_model_row(model, dump, force_insert=True)
            elif current.pk == common.deserialize_value(values.get("id")):
                common.update_model_row_by_pk(model, dump)
            else:
                # Re-keyed during the failed run: replace with the snapshot row.
                log(f"registry row '{django_app}' was re-keyed by the failed run; "
                    "restoring the snapshot row")
                current.delete()
                common.restore_model_row(model, dump, force_insert=True)
        for row in model.objects.all().order_by("id"):
            if row.django_app in snapshot_apps:
                continue
            if row.django_app == ext_name:
                log(f"registry row for '{ext_name}' removed (fresh-install recovery)")
                row.delete()
            else:
                warn(
                    f"registry row for OTHER extension '{row.django_app}' is not "
                    "in the snapshot; refusing to delete it - manual inspection "
                    "required"
                )
                ok = False
    log(f"registry restored ({len(snapshot.get('registry_rows', []))} row(s) in snapshot)")
    return ok


def restore_scheduler_rows(snapshot):
    model = common.get_model_or_none("scheduler", "Scheduler")
    if model is None:
        warn("scheduler model unavailable; cannot restore the scheduler row")
        return False
    name = snapshot["scheduler_name"]
    current_rows = list(model.objects.filter(name=name).order_by("id"))
    ok = _restore_rows_by_pk(
        model, snapshot["scheduler_rows"], current_rows,
        f"scheduler '{name}'", guard_cascades=True,
    )
    log(f"scheduler row '{name}': restored {len(snapshot['scheduler_rows'])} row(s)")
    return ok


def restore_template_rows(snapshot):
    """Restore only the 'WinUpd WIN' sections/fields, update-by-PK (no cascades)."""
    section_model = common.get_model_or_none("section", "Section")
    field_model = common.get_model_or_none("field", "Field")
    if section_model is None or field_model is None:
        warn("section/field models unavailable; cannot restore template rows")
        return False
    name = snapshot["section_name"]
    ok = True
    current_sections = list(section_model.objects.filter(name=name).order_by("id"))
    ok = _restore_rows_by_pk(
        section_model, snapshot["sections"], current_sections, f"section '{name}'",
        guard_cascades=True,
    ) and ok
    section_ids = [s.pk for s in section_model.objects.filter(name=name)]
    current_fields = list(field_model.objects.filter(section_id__in=section_ids).order_by("id"))
    ok = _restore_rows_by_pk(
        field_model, snapshot["fields"], current_fields, f"field of '{name}'",
        guard_cascades=True,
    ) and ok
    log(
        f"template rows '{name}': restored {len(snapshot['sections'])} section(s) "
        f"and {len(snapshot['fields'])} field(s) (update-by-PK, no cascade deletes)"
    )
    return ok


def restore_content_types_and_permissions(snapshot):
    ct_model = common.get_model_or_none("contenttypes", "ContentType")
    perm_model = common.get_model_or_none("auth", "Permission")
    if ct_model is None or perm_model is None:
        warn("contenttypes/permission models unavailable")
        return False
    ext_name = snapshot["ext_name"]
    ok = True
    current_cts = list(ct_model.objects.filter(app_label=ext_name).order_by("id"))
    ok = _restore_rows_by_pk(
        ct_model, snapshot.get("content_types", []), current_cts,
        f"content type (app_label={ext_name})",
    ) and ok
    ct_model.objects.clear_cache()
    ct_ids = [ct.pk for ct in ct_model.objects.filter(app_label=ext_name)]
    current_perms = list(perm_model.objects.filter(content_type_id__in=ct_ids).order_by("id"))
    ok = _restore_rows_by_pk(
        perm_model, snapshot.get("permissions", []), current_perms,
        f"permission (app_label={ext_name})",
    ) and ok
    log("content types and permissions restored exactly")
    return ok


def restore_template_timestamps(snapshot):
    """Restore template.last_update via QuerySet.update() (bypasses auto_now).

    Errors are FATAL (returned as False) - timestamps are part of the
    verified state, not a best-effort extra.
    """
    model = common.get_model_or_none("template", "Template")
    if model is None:
        warn("template model unavailable; cannot restore timestamps")
        return False
    ok = True
    restored = 0
    for entry in snapshot.get("templates", []):
        try:
            current = model.objects.filter(pk=entry["id"]).first()
            if current is None:
                warn(f"template {entry['id']} missing; cannot restore its timestamp")
                ok = False
                continue
            prior = common.deserialize_value(entry["last_update"])
            if current.last_update != prior:
                model.objects.filter(pk=entry["id"]).update(last_update=prior)
                restored += 1
        except Exception as exc:  # noqa: BLE001 - fatal, reported
            warn(f"could not restore last_update of template {entry['id']}: {exc}")
            ok = False
    if restored:
        log(f"restored last_update on {restored} template(s)")
    return ok


def restore_marker_state(snapshot, folder, marker, aside):
    """Put the .installed marker back the way it was before the install."""
    try:
        if not os.path.isdir(folder):
            for path in (marker, aside):
                if os.path.isfile(path):
                    os.unlink(path)
            return
        if snapshot.get("marker_present"):
            if os.path.isfile(aside):
                os.replace(aside, marker)
            elif not os.path.isfile(marker):
                with open(marker, "w"):
                    pass
        else:
            for path in (marker, aside):
                if os.path.isfile(path):
                    os.unlink(path)
    except OSError as exc:
        warn(f"could not restore the .installed marker state: {exc}")


def execute_recovery(snapshot, current, backend_dir, folder, marker, aside):
    from django.db import transaction

    ok = True
    snapshot_names = migration_names(snapshot["migration_rows"])
    current_names = migration_names(current["migration_rows"])

    if current_names != snapshot_names:
        log(
            f"migration reversal needed: current={current_names} "
            f"prior={snapshot_names}"
        )
        # Repeat the read-only sync emulation before the recovery migration:
        # if the core sync would create/update OTHER extensions' registry rows
        # during this window, fail closed instead of letting it happen.
        others, _own = common.emulate_sync_changes(
            snapshot["ext_name"], snapshot.get("extensions_dir") or ""
        )
        if others:
            warn(
                "core manifest sync would change OTHER extensions' registry "
                f"rows during recovery: {others}; skipping migration reversal "
                "(fail closed)"
            )
            ok = False
        else:
            run_step("migration reversal", run_migrate_child, snapshot, backend_dir,
                     folder, marker)
        current = assess_current(snapshot)
        current_names = migration_names(current["migration_rows"])
        residuals = sorted(set(current_names) - set(snapshot_names))
        missing = sorted(set(snapshot_names) - set(current_names))
        if residuals or missing:
            if raw_fallback_safe(snapshot, current):
                warn("Django reversal left residuals; applying guarded raw fallback")
                run_step("raw fallback", apply_raw_fallback, snapshot, current)
            else:
                warn(
                    "migration history could not be fully restored "
                    f"(residual={residuals} missing={missing}); manual recovery "
                    "required - the snapshot is preserved in the backup dir"
                )
                ok = False
        # Schema signatures must match the snapshot even when migration names
        # do (MySQL implicit-commit DDL can leave schema changed under
        # unchanged names) - fail closed on any difference.
        current = assess_current(snapshot)
        for table, schema in snapshot.get("table_schemas", {}).items():
            now = current.get("table_schemas", {}).get(table)
            if now is not None and now != schema:
                warn(
                    f"table {table} schema differs from the snapshot after "
                    "reversal (partial/unrecorded DDL?); failing closed"
                )
                ok = False

    with transaction.atomic():
        ok = run_step("table data restore", restore_tables, snapshot) and ok
        ok = run_step("registry restore", restore_registry, snapshot) and ok
        ok = run_step("scheduler row restore", restore_scheduler_rows, snapshot) and ok
        ok = run_step("template row restore", restore_template_rows, snapshot) and ok
        ok = run_step("content type/permission restore",
                      restore_content_types_and_permissions, snapshot) and ok
    ok = run_step("template timestamp restore", restore_template_timestamps, snapshot) and ok
    restore_marker_state(snapshot, folder, marker, aside)
    return ok


def row_digests(rows, exclude_pk=False):
    digests = []
    for dump in rows:
        if exclude_pk:
            pairs = [
                (f, v)
                for f, v in zip(dump["fields"], dump["values"])
                if f != "id"
            ]
            dump = {
                "fields": [f for f, _ in pairs],
                "values": [v for _, v in pairs],
            }
        digests.append(common.model_row_digest(dump))
    return sorted(digests)


def compare_states(snapshot, current):
    """Return the list of ways the current DB state differs from the snapshot.

    EVERY captured dimension is compared: migrations, the full registry,
    scheduler rows, sections, fields, content types, permissions, template
    timestamps, and per-table existence + schema signature + rows.
    """
    problems = []

    if migration_names(current["migration_rows"]) != migration_names(
        snapshot["migration_rows"]
    ):
        problems.append(
            f"migration rows: current={migration_names(current['migration_rows'])} "
            f"snapshot={migration_names(snapshot['migration_rows'])}"
        )

    # Full registry: every row must match (other extensions included).
    if row_digests(current.get("registry_rows", [])) != row_digests(
        snapshot.get("registry_rows", [])
    ):
        problems.append("extension registry rows differ from the snapshot")

    if row_digests(current["scheduler_rows"]) != row_digests(snapshot["scheduler_rows"]):
        problems.append("scheduler row(s) differ from the snapshot")
    if row_digests(current["sections"]) != row_digests(snapshot["sections"]):
        problems.append("template section row(s) differ from the snapshot")
    if row_digests(current["fields"]) != row_digests(snapshot["fields"]):
        problems.append("template field row(s) differ from the snapshot")
    if row_digests(current.get("content_types", [])) != row_digests(
        snapshot.get("content_types", [])
    ):
        problems.append("content type rows differ from the snapshot")
    if row_digests(current.get("permissions", [])) != row_digests(
        snapshot.get("permissions", [])
    ):
        problems.append("permission rows differ from the snapshot")

    # Template timestamps are a verified dimension, not best-effort.
    current_ts = {t["id"]: t["last_update"] for t in current.get("templates", [])}
    snapshot_ts = {t["id"]: t["last_update"] for t in snapshot.get("templates", [])}
    for tid, ts in snapshot_ts.items():
        if tid not in current_ts:
            problems.append(f"template {tid} missing after recovery")
        elif current_ts[tid] != ts:
            problems.append(f"template {tid} last_update differs from the snapshot")

    if "tables_error" in current:
        problems.append(f"could not re-read extension tables: {current['tables_error']}")
    else:
        prefix = snapshot["ext_name"] + "_"
        existing = {t for t in common.table_names() if t.startswith(prefix)}
        if existing != set(snapshot["tables"].keys()):
            problems.append(
                f"extension tables differ: current={sorted(existing)} "
                f"snapshot={sorted(snapshot['tables'].keys())}"
            )
        for table, dump in snapshot["tables"].items():
            if table not in current["tables"]:
                continue
            now = current["tables"][table]
            if now["columns"] != dump["columns"] or now["rows"] != dump["rows"]:
                problems.append(f"table {table} content differs from the snapshot")
            if current.get("table_schemas", {}).get(table) != snapshot.get(
                "table_schemas", {}
            ).get(table):
                problems.append(f"table {table} schema signature differs from the snapshot")

    return problems


def verify(snapshot):
    """Re-read everything and compare against the snapshot."""
    current = assess_current(snapshot)
    problems = compare_states(snapshot, current)
    if problems:
        for problem in problems:
            warn(f"verification: {problem}")
        return False
    log("verification: all recovered state matches the pre-install snapshot")
    return True


def main(argv):
    if argv and argv[0] == "_migrate-child":
        return migrate_child(argv[1:])
    args = parse_args(argv)
    backup_dir = os.path.abspath(args.backup_dir)
    backend_dir = os.path.abspath(args.backend_dir)

    snapshot_path = os.path.join(backup_dir, common.SNAPSHOT_FILENAME)
    # Automated comparison intentionally favors correctness over silent OOM.
    # Very large fleets get the preserved snapshot + manual recovery path.
    max_bytes = 256 * 1024 * 1024
    try:
        snapshot_bytes = os.path.getsize(snapshot_path)
    except OSError as exc:
        print(f"FAIL cannot stat snapshot: {exc}", file=sys.stderr)
        return 1
    if snapshot_bytes > max_bytes:
        print(
            f"FAIL snapshot is {snapshot_bytes} bytes (limit {max_bytes}); "
            "automated recovery is refused to avoid unbounded memory use. "
            f"The preserved snapshot remains at {snapshot_path} for manual recovery.",
            file=sys.stderr,
        )
        return 1
    snapshot = common.read_snapshot(backup_dir)
    ext_name = snapshot["ext_name"]
    extensions_dir = snapshot.get("extensions_dir")
    if not extensions_dir:
        print("FAIL snapshot does not record the extensions dir", file=sys.stderr)
        return 1
    folder = os.path.join(extensions_dir, ext_name)
    marker = os.path.join(folder, ".installed")
    aside = marker + ".winupdate-recovery-aside"

    log(f"recovering '{ext_name}' from snapshot in {backup_dir}")

    if args.verify_only:
        try:
            common.setup_django(backend_dir, read_only=True)
            return 0 if verify(snapshot) else 1
        except Exception as exc:  # noqa: BLE001
            warn(f"verification failed to run: {exc}")
            return 1

    # Move the marker aside so this process never loads the freshly deployed
    # (possibly broken) extension code; the migrate child re-creates it.
    if os.path.isfile(marker):
        os.replace(marker, aside)

    try:
        common.setup_django(backend_dir, read_only=False)
        current = assess_current(snapshot)
        if not compare_states(snapshot, current):
            # The failure happened before any database write (e.g. during the
            # file copy): there is nothing to restore, only the marker state.
            # ALL dimensions matched, including timestamps and permissions.
            log("no database changes detected; skipping row restores")
            restore_marker_state(snapshot, folder, marker, aside)
            log("recovery completed and verified")
            return 0
        ok = execute_recovery(snapshot, current, backend_dir, folder, marker, aside)
        verified = verify(snapshot)
        if ok and verified:
            log("recovery completed and verified")
            return 0
        warn("recovery finished with problems; see the messages above")
        return 1
    except Exception as exc:  # noqa: BLE001 - fail closed with a clear message
        warn(f"recovery aborted: {exc}")
        return 1
    finally:
        # Safety net for crash paths: never leave the marker moved aside.
        try:
            restore_marker_state(snapshot, folder, marker, aside)
        except Exception:  # noqa: BLE001
            pass


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
