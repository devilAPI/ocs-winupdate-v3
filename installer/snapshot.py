#!/usr/bin/env python3
"""Pre-install snapshot of every piece of state the WinUpdate installer modifies.

Runs with the OCS server's own Python/Django environment *before* the install
changes anything, so it must work when the extension is not installed yet:
the winupdate app is looked up dynamically and its tables are read with raw
SQL, never through the extension's own code.

Fail-closed by design (deployment review): if any required core model is
unavailable, if a restored model has auto_now fields, or if the snapshot
cannot be written completely within the free space, the snapshot FAILS and
the install refuses to start - an incomplete backup must never look like a
complete one.

Captured state (all of it WinUpdate-namespaced unless noted):

  - file facts: folder present, .installed marker present
  - the FULL extension registry (all rows) so recovery can verify that the
    core manifest sync did not create/update other extensions' rows, plus the
    WinUpdate row itself
  - extension migration rows (django_migrations) and the prior migration
    target used by recovery to reverse only this extension's migrations
  - extension data tables (<ext_name>_%): full content streamed to disk in
    chunks with real byte/free-space accounting, plus a native schema
    signature (columns with types + constraints/indexes) per table so
    recovery can detect schema changes that migration names do not record
  - the winupdate scheduler row (automation.scheduler, by task name)
  - only the 'WinUpd WIN' template Section rows and their Field rows
  - full ContentType AND Permission rows of the extension's app label
  - last_update timestamps of the WIN templates the setup touches
  - whether the DB backend supports transactional DDL (upgrade gate)

Usage:
  snapshot.py --backend-dir DIR --backup-dir DIR [--extensions-dir DIR]
              [--ext-name winupdate] [--section-name "WinUpd WIN"]
              [--scheduler-name winupdateIngest] [--template-oses WIN]

Exit codes: 0 snapshot written · 1 error (nothing was modified)
"""

import argparse
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import installer_common as common

STREAM_CHUNK_ROWS = 500
SPACE_MARGIN_BYTES = 8 * 1024 * 1024  # keep this much free while writing


def parse_args(argv):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--backend-dir", required=True)
    parser.add_argument("--backup-dir", required=True)
    parser.add_argument("--extensions-dir", default=None)
    parser.add_argument("--ext-name", default="winupdate")
    parser.add_argument("--section-name", default="WinUpd WIN")
    parser.add_argument("--scheduler-name", default="winupdateIngest")
    parser.add_argument("--template-oses", default="WIN",
                        help="comma-separated template os codes the setup touches")
    return parser.parse_args(argv)


def capture_file_facts(snapshot, extensions_dir, ext_name):
    folder = os.path.join(extensions_dir, ext_name) if extensions_dir else None
    snapshot["extensions_dir"] = extensions_dir
    snapshot["folder_present"] = bool(folder and os.path.isdir(folder))
    snapshot["marker_present"] = bool(
        folder and os.path.isfile(os.path.join(folder, ".installed"))
    )


def capture_registry(snapshot, ext_name):
    """Full registry (all rows) + the WinUpdate row itself."""
    model = common.get_model_or_none("extension", "Extension")
    if model is None:  # require_models() already failed closed earlier
        raise RuntimeError("extension.Extension model unavailable")
    common.check_no_auto_fields(model, fatal=True)
    snapshot["registry_rows"] = common.dump_model_queryset(
        model.objects.all().order_by("id")
    )
    row = model.objects.filter(django_app=ext_name).first()
    snapshot["registry_row"] = common.dump_model_row(row) if row else None


def capture_migration_rows(snapshot, ext_name):
    from django.db import connection
    from django.db.migrations.recorder import MigrationRecorder

    table = MigrationRecorder.Migration._meta.db_table
    if table not in common.table_names():
        snapshot["migration_rows"] = []
        snapshot["prior_migration_target"] = None
        return
    with connection.cursor() as cursor:
        cursor.execute(
            f"SELECT id, app, name, applied FROM {common.quote(table)} "
            "WHERE app = %s ORDER BY id",
            [ext_name],
        )
        rows = [
            {
                "id": row[0],
                "app": row[1],
                "name": row[2],
                "applied": common.serialize_value(row[3]),
            }
            for row in cursor.fetchall()
        ]
    snapshot["migration_rows"] = rows
    snapshot["prior_migration_target"] = rows[-1]["name"] if rows else None


def table_names_for(ext_name):
    prefix = ext_name + "_"
    return sorted(t for t in common.table_names() if t.startswith(prefix))


def capture_scheduler_rows(snapshot, scheduler_name):
    model = common.get_model_or_none("scheduler", "Scheduler")
    if model is None:
        raise RuntimeError("scheduler.Scheduler model unavailable")
    common.check_no_auto_fields(model, fatal=True)
    rows = model.objects.filter(name=scheduler_name).order_by("id")
    snapshot["scheduler_rows"] = common.dump_model_queryset(rows)


def capture_template_rows(snapshot, section_name, template_oses):
    """Only the 'WinUpd WIN' sections and their fields - never other sections."""
    section_model = common.get_model_or_none("section", "Section")
    field_model = common.get_model_or_none("field", "Field")
    if section_model is None or field_model is None:
        raise RuntimeError("section/field models unavailable")
    common.check_no_auto_fields(section_model, fatal=True)
    common.check_no_auto_fields(field_model, fatal=True)
    sections = list(section_model.objects.filter(name=section_name).order_by("id"))
    snapshot["sections"] = common.dump_model_queryset(sections)
    section_ids = [s.pk for s in sections]
    fields = field_model.objects.filter(section_id__in=section_ids).order_by("id")
    snapshot["fields"] = common.dump_model_queryset(fields)

    template_model = common.get_model_or_none("template", "Template")
    if template_model is None:
        raise RuntimeError("template.Template model unavailable")
    snapshot["templates"] = []
    os_codes = [c.strip() for c in template_oses.split(",") if c.strip()]
    parent_ids = {s.template_id for s in sections}
    queryset = (
        template_model.objects.filter(os__in=os_codes)
        | template_model.objects.filter(pk__in=parent_ids)
    ).distinct()
    snapshot["templates"] = [
        {"id": t.pk, "last_update": common.serialize_value(t.last_update)}
        for t in queryset.order_by("id")
    ]


def capture_content_types_and_permissions(snapshot, ext_name):
    """Full ContentType AND Permission rows of the extension's app label."""
    ct_model = common.get_model_or_none("contenttypes", "ContentType")
    perm_model = common.get_model_or_none("auth", "Permission")
    if ct_model is None or perm_model is None:
        raise RuntimeError("contenttypes/auth.Permission models unavailable")
    cts = list(ct_model.objects.filter(app_label=ext_name).order_by("id"))
    snapshot["content_types"] = common.dump_model_queryset(cts)
    snapshot["content_type_ids"] = [ct.pk for ct in cts]
    ct_ids = [ct.pk for ct in cts]
    perms = perm_model.objects.filter(content_type_id__in=ct_ids).order_by("id")
    snapshot["permissions"] = common.dump_model_queryset(perms)


def capture_transactional_ddl(snapshot):
    from django.db import connection

    snapshot["transactional_ddl"] = bool(
        getattr(connection.features, "can_rollback_ddl", False)
    )


class SnapshotWriter:
    """Incremental JSON writer with real byte accounting and space checks.

    Writes a valid JSON document while streaming large table row sets in
    chunks, so memory stays bounded and the free-space check uses the ACTUAL
    bytes written rather than an estimate.
    """

    def __init__(self, path, backup_dir):
        self.path = path
        self.tmp_path = path + ".tmp"
        self.backup_dir = backup_dir
        self.handle = open(self.tmp_path, "w", encoding="utf-8")
        self.bytes_written = 0
        os.chmod(self.tmp_path, 0o600)

    def write(self, text):
        self.handle.write(text)
        self.bytes_written += len(text.encode("utf-8"))

    def check_space(self):
        free = common.free_bytes(self.backup_dir)
        if free < self.bytes_written + SPACE_MARGIN_BYTES:
            raise RuntimeError(
                f"insufficient free space in {self.backup_dir} while writing "
                f"the snapshot ({self.bytes_written} bytes written, {free} "
                "bytes free) - refusing to leave an incomplete backup"
            )

    def close(self):
        self.handle.close()
        os.replace(self.tmp_path, self.path)

    def abort(self):
        self.handle.close()
        try:
            os.unlink(self.tmp_path)
        except OSError:
            pass


def _json(text):
    return json.dumps(text, default=str)


def write_snapshot_streaming(backup_dir, meta, tables):
    """Write one valid JSON document, always including tables/table_schemas."""
    from django.db import connection

    path = os.path.join(backup_dir, common.SNAPSHOT_FILENAME)
    writer = SnapshotWriter(path, backup_dir)
    try:
        writer.write("{\n")
        for key, value in meta.items():
            writer.write(f"  {_json(key)}: {_json(value)},\n")
        writer.write('  "tables": {')
        if tables:
            writer.write("\n")
        for t_index, (name, columns, schema) in enumerate(tables):
            writer.check_space()
            writer.write(f"    {_json(name)}: {{\n")
            writer.write(f'      "columns": {_json(columns)},\n')
            writer.write(f'      "schema": {_json(schema)},\n')
            writer.write('      "rows": [')
            first_row = True
            row_count = 0
            with connection.cursor() as cursor:
                cursor.execute(f"SELECT * FROM {common.quote(name)}")
                while True:
                    chunk = cursor.fetchmany(STREAM_CHUNK_ROWS)
                    if not chunk:
                        break
                    for row in chunk:
                        serialized = []
                        for value in row:
                            if isinstance(value, (dict, list)):
                                raise RuntimeError(
                                    f"table {name} contains a non-scalar (JSON) value"
                                )
                            serialized.append(common.serialize_value(value))
                        if not first_row:
                            writer.write(",")
                        writer.write("\n        " + _json(serialized))
                        first_row = False
                        row_count += 1
                    writer.check_space()
            writer.write("\n      ]\n    }")
            writer.write(",\n" if t_index < len(tables) - 1 else "\n")
            common.log(f"tabledump {name}: {row_count} row(s) streamed")
        writer.write("  }\n}\n")
        writer.check_space()
        writer.close()
    except Exception:
        writer.abort()
        raise
    return path


def main(argv):
    args = parse_args(argv)
    backup_dir = os.path.abspath(args.backup_dir)
    os.makedirs(backup_dir, exist_ok=True)
    os.chmod(backup_dir, 0o700)

    common.setup_django(args.backend_dir, read_only=True)
    common.require_models()  # fail closed on missing required core models

    snapshot = {
        "format": common.SNAPSHOT_FORMAT,
        "ext_name": args.ext_name,
        "section_name": args.section_name,
        "scheduler_name": args.scheduler_name,
        "template_oses": args.template_oses,
    }
    extensions_dir = args.extensions_dir
    if extensions_dir is None:
        from django.conf import settings

        extensions_dir = str(settings.EXTENSIONS_DIR)

    common.log(f"capturing pre-install state of '{args.ext_name}'")
    capture_file_facts(snapshot, extensions_dir, args.ext_name)
    capture_transactional_ddl(snapshot)
    capture_registry(snapshot, args.ext_name)
    capture_migration_rows(snapshot, args.ext_name)
    capture_scheduler_rows(snapshot, args.scheduler_name)
    capture_template_rows(snapshot, args.section_name, args.template_oses)
    capture_content_types_and_permissions(snapshot, args.ext_name)

    tables = [
        (name, common.table_columns(name), common.schema_signature(name))
        for name in table_names_for(args.ext_name)
    ]

    prior = snapshot["prior_migration_target"]
    common.log(
        "state: folder=%s marker=%s registry=%s migrations=%s prior_target=%s "
        "tables=%s scheduler_rows=%s sections=%s fields=%s transactional_ddl=%s"
        % (
            snapshot["folder_present"],
            snapshot["marker_present"],
            "yes" if snapshot["registry_row"] else "no",
            len(snapshot["migration_rows"]),
            prior or "none",
            len(tables),
            len(snapshot["scheduler_rows"]),
            len(snapshot["sections"]),
            len(snapshot["fields"]),
            snapshot["transactional_ddl"],
        )
    )

    snapshot["table_schemas"] = {
        name: schema for name, _columns, schema in tables
    }
    meta = {k: v for k, v in snapshot.items() if k != "tables"}
    path = write_snapshot_streaming(backup_dir, meta, tables)
    common.log(f"snapshot written to {path}")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main(sys.argv[1:]))
    except Exception as exc:  # noqa: BLE001 - fail closed with a clear message
        print(f"FAIL snapshot failed: {exc}", file=sys.stderr)
        sys.exit(1)
