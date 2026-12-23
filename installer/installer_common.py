#!/usr/bin/env python3
"""Shared helpers for the WinUpdate installer snapshot/recovery scripts.

These helpers run inside the OCS server's own Python/Django environment (the
interpreter and settings of the detected backend). They intentionally use
*dynamic app lookup* (``apps.get_model``) plus raw SQL only where the
extension's own app may not be loadable yet, so a snapshot works before a
fresh extension is installed and a recovery works even when the freshly
deployed code is broken.

No secrets are handled here: database credentials stay inside Django's
settings/environment and are never printed, logged or passed on a command
line. Probes are side-effect free: no bytecode caches, no log files, and a
missing SQLite database file is refused instead of being created.
"""

import base64
import datetime
import decimal
import hashlib
import json
import os
import sys

SNAPSHOT_FORMAT = 2
SNAPSHOT_FILENAME = "db-snapshot.json"

# Core models whose state the installer captures/restores exactly. If any of
# these is unavailable the snapshot FAILS (fail closed) instead of silently
# capturing an incomplete state.
REQUIRED_MODELS = [
    ("extension", "Extension"),
    ("scheduler", "Scheduler"),
    ("section", "Section"),
    ("field", "Field"),
    ("template", "Template"),
    ("contenttypes", "ContentType"),
    ("auth", "Permission"),
]


def log(msg):
    print(f"    [installer] {msg}", flush=True)


def warn(msg):
    print(f"    [installer] WARNING: {msg}", file=sys.stderr, flush=True)


def setup_django(backend_dir, read_only=True):
    """Bootstrap Django against the OCS backend, side-effect free.

    - ``PYTHONDONTWRITEBYTECODE`` is set so probes never write .pyc caches.
    - ``LOGGING_CONFIG`` is disabled before ``django.setup()`` so probes never
      create or write the OCS log files.
    - For SQLite backends a missing database file is REFUSED (read-only
      probes must never create a database); pass ``read_only=False`` only
      where a write connection is genuinely required.
    """
    os.environ["PYTHONDONTWRITEBYTECODE"] = "1"
    backend_dir = os.path.abspath(backend_dir)
    os.environ.setdefault("DJANGO_SETTINGS_MODULE", "ocsinventory_backend.settings")
    if backend_dir not in sys.path:
        sys.path.insert(0, backend_dir)
    os.chdir(backend_dir)

    from django.conf import settings as dj_settings

    # Accessing settings loads the module; disabling LOGGING_CONFIG before
    # django.setup() prevents dictConfig from creating/writing log files.
    dj_settings.LOGGING_CONFIG = None

    if read_only:
        engine = dj_settings.DATABASES.get("default", {}).get("ENGINE", "")
        if engine.endswith("sqlite3"):
            name = dj_settings.DATABASES["default"].get("NAME") or ""
            if name and name != ":memory:" and not os.path.exists(name):
                raise RuntimeError(
                    f"SQLite database file {name} does not exist; refusing to "
                    "create it from a read-only probe"
                )

    import django

    django.setup()


def get_model_or_none(app_label, model_name):
    """Dynamic app lookup that degrades gracefully when the app is absent."""
    from django.apps import apps

    try:
        return apps.get_model(app_label, model_name)
    except (LookupError, ValueError):
        return None


def require_models():
    """Fail closed when a required core model is unavailable."""
    missing = [
        f"{app}.{name}"
        for app, name in REQUIRED_MODELS
        if get_model_or_none(app, name) is None
    ]
    if missing:
        raise RuntimeError(
            "required core model(s) unavailable: %s - the installer cannot "
            "capture/restore state exactly on this core; refusing to proceed"
            % ", ".join(missing)
        )


def check_no_auto_fields(model, fatal=True):
    """auto_now/auto_now_add fields make an exact ORM restore impossible.

    Returns the list of such fields; raises when ``fatal`` (snapshot fails
    closed) so an inexact restore can never happen silently. The Template
    model is excluded by callers because its last_update is restored through
    QuerySet.update(), which bypasses auto_now exactly.
    """
    auto = [
        f.name
        for f in model._meta.fields
        if getattr(f, "auto_now", False) or getattr(f, "auto_now_add", False)
    ]
    if auto and fatal:
        raise RuntimeError(
            f"model {model._meta.label} has auto_now/auto_now_add field(s) "
            f"{auto}; exact restore is not possible - update the installer "
            "before installing this core version"
        )
    return auto


# ---------------------------------------------------------------------------
# Value (de)serialization
# ---------------------------------------------------------------------------

def serialize_value(value):
    if value is None or isinstance(value, (bool, int, float, str)):
        return value
    if isinstance(value, datetime.datetime):
        return {"__type__": "datetime", "value": value.isoformat()}
    if isinstance(value, datetime.date):
        return {"__type__": "date", "value": value.isoformat()}
    if isinstance(value, datetime.time):
        return {"__type__": "time", "value": value.isoformat()}
    if isinstance(value, datetime.timedelta):
        return {"__type__": "timedelta", "value": value.total_seconds()}
    if isinstance(value, decimal.Decimal):
        return {"__type__": "decimal", "value": str(value)}
    if isinstance(value, (bytes, bytearray, memoryview)):
        return {
            "__type__": "bytes",
            "value": base64.b64encode(bytes(value)).decode("ascii"),
        }
    if isinstance(value, (dict, list)):
        return {"__type__": "json", "value": value}
    return {"__type__": "str", "value": str(value)}


def deserialize_value(value):
    if isinstance(value, dict) and "__type__" in value:
        type_name = value["__type__"]
        raw = value["value"]
        if type_name == "datetime":
            return datetime.datetime.fromisoformat(raw)
        if type_name == "date":
            return datetime.date.fromisoformat(raw)
        if type_name == "time":
            return datetime.time.fromisoformat(raw)
        if type_name == "timedelta":
            return datetime.timedelta(seconds=raw)
        if type_name == "decimal":
            return decimal.Decimal(raw)
        if type_name == "bytes":
            return base64.b64decode(raw)
        if type_name == "json":
            return raw
        if type_name == "str":
            return raw
        raise ValueError(f"unknown serialized value type {type_name!r}")
    return value


def adapt_raw_value(value):
    """Adapt a deserialized value for a raw SQL parameter."""
    if isinstance(value, (dict, list)):
        return json.dumps(value)
    return value


# ---------------------------------------------------------------------------
# Raw table access
# ---------------------------------------------------------------------------

def quote(name):
    from django.db import connection

    return connection.ops.quote_name(name)


def table_names():
    from django.db import connection

    with connection.cursor() as cursor:
        return set(connection.introspection.table_names(cursor))


def table_columns(table):
    """Column names of an existing table, in ordinal order."""
    from django.db import connection

    with connection.cursor() as cursor:
        cursor.execute(f"SELECT * FROM {quote(table)} WHERE 1=0")
        return [col[0] for col in cursor.description]


def schema_signature(table):
    """Native schema signature: columns with types + constraints/indexes.

    Used to detect schema changes that migration *names* do not record (e.g.
    MySQL implicit-commit DDL leaving a changed schema under unchanged
    migration names). Compared before data restore and during verification;
    any difference fails closed.
    """
    from django.db import connection

    with connection.cursor() as cursor:
        description = connection.introspection.get_table_description(cursor, table)
        columns = [
            {
                "name": col.name,
                "type": str(col.type_code),
                "null_ok": bool(col.null_ok),
            }
            for col in description
        ]
        try:
            constraints = connection.introspection.get_constraints(cursor, table)
        except Exception:  # noqa: BLE001 - backend without constraint introspection
            constraints = {}
        normalized_constraints = {}
        for name, c in sorted(constraints.items()):
            normalized_constraints[name] = {
                "columns": list(c.get("columns", [])),
                "primary_key": bool(c.get("primary_key", False)),
                "unique": bool(c.get("unique", False)),
                # JSON turns tuples into lists; use lists on both sides so a
                # round-tripped snapshot compares equal to a fresh signature.
                "foreign_key": list(c.get("foreign_key") or []) if c.get("foreign_key") else None,
                "index": bool(c.get("index", False)),
                "type": c.get("type", ""),
            }
    return {"columns": columns, "constraints": normalized_constraints}


def dump_table(table, chunk_size=1000):
    """Raw dump of a whole table: column list + serialized rows.

    Rows are fetched in chunks (fetchmany) so memory stays bounded on large
    tables. Refuses non-scalar values (dict/list): those mean a JSON column
    reached through a raw cursor, which cannot be restored portably.
    """
    from django.db import connection

    with connection.cursor() as cursor:
        cursor.execute(f"SELECT * FROM {quote(table)}")
        columns = [col[0] for col in cursor.description]
        rows = []
        while True:
            chunk = cursor.fetchmany(chunk_size)
            if not chunk:
                break
            for row in chunk:
                serialized = []
                for value in row:
                    if isinstance(value, (dict, list)):
                        raise RuntimeError(
                            f"table {table} contains a non-scalar (JSON) value; "
                            "the installer snapshot only supports scalar column "
                            "types in extension tables - update the installer "
                            "before installing this version"
                        )
                    serialized.append(serialize_value(value))
                rows.append(serialized)
    return {"columns": columns, "rows": rows}


def replace_table_rows(table, columns, rows):
    """Replace the whole content of a table with the given rows (raw SQL)."""
    from django.db import connection

    column_sql = ", ".join(quote(c) for c in columns)
    placeholders = ", ".join(["%s"] * len(columns))
    with connection.cursor() as cursor:
        cursor.execute(f"DELETE FROM {quote(table)}")
        for row in rows:
            values = [adapt_raw_value(deserialize_value(v)) for v in row]
            cursor.execute(
                f"INSERT INTO {quote(table)} ({column_sql}) VALUES ({placeholders})",
                values,
            )


def drop_table_if_exists(table):
    from django.db import connection

    with connection.cursor() as cursor:
        cursor.execute(f"DROP TABLE IF EXISTS {quote(table)}")


def rows_digest(columns, rows):
    """Stable SHA256 over a dumped table, used by recovery verification."""
    canonical = json.dumps(
        {"columns": columns, "rows": rows},
        sort_keys=True,
        separators=(",", ":"),
        default=str,
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def signature_digest(signature):
    canonical = json.dumps(signature, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


# ---------------------------------------------------------------------------
# ORM row dump/restore
# ---------------------------------------------------------------------------

def dump_model_row(obj):
    fields = list(obj._meta.fields)
    return {
        "model": obj._meta.label,
        "table": obj._meta.db_table,
        "fields": [f.attname for f in fields],
        "values": [serialize_value(f.value_from_object(obj)) for f in fields],
    }


def dump_model_queryset(queryset):
    return [dump_model_row(obj) for obj in queryset]


def model_pk_attname(model):
    return model._meta.pk.attname


def restore_model_row(model, dump, force_insert=True):
    """Re-insert one dumped row with its original primary key."""
    kwargs = {
        attname: deserialize_value(value)
        for attname, value in zip(dump["fields"], dump["values"])
    }
    obj = model(**kwargs)
    obj.save(force_insert=force_insert)
    return obj


def update_model_row_by_pk(model, dump):
    """Update an existing row in place to the snapshot values (by PK).

    Uses QuerySet.update(): no delete (so no FK cascade into dependent rows
    such as InventorySection/InventoryField/History), no auto_now override,
    and the field's own database adaptation. Returns False when the row with
    the snapshot PK does not exist (caller then inserts it).
    """
    pk_att = model_pk_attname(model)
    pairs = [
        (f, deserialize_value(v))
        for f, v in zip(dump["fields"], dump["values"])
        if f != pk_att
    ]
    pk_value = None
    for f, v in zip(dump["fields"], dump["values"]):
        if f == pk_att:
            pk_value = deserialize_value(v)
    if pk_value is None:
        raise RuntimeError(f"dump for {model._meta.label} has no primary key")
    updated = model.objects.filter(**{pk_att: pk_value}).update(
        **{f: v for f, v in pairs}
    )
    return updated > 0


def model_row_digest(dump):
    canonical = json.dumps(dump, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


# ---------------------------------------------------------------------------
# Snapshot file helpers
# ---------------------------------------------------------------------------

def write_snapshot(backup_dir, snapshot):
    path = os.path.join(backup_dir, SNAPSHOT_FILENAME)
    tmp_path = path + ".tmp"
    with open(tmp_path, "w", encoding="utf-8") as handle:
        json.dump(snapshot, handle, indent=1, sort_keys=True, default=str)
        handle.write("\n")
    os.chmod(tmp_path, 0o600)
    os.replace(tmp_path, path)
    return path


def read_snapshot(backup_dir):
    path = os.path.join(backup_dir, SNAPSHOT_FILENAME)
    with open(path, "r", encoding="utf-8") as handle:
        snapshot = json.load(handle)
    if snapshot.get("format") != SNAPSHOT_FORMAT:
        raise RuntimeError(
            f"unsupported snapshot format {snapshot.get('format')!r} in {path} "
            "(expected %d)" % SNAPSHOT_FORMAT
        )
    return snapshot


def free_bytes(directory):
    stat = os.statvfs(directory)
    return stat.f_bavail * stat.f_frsize


def dir_size_bytes(path):
    """Portable recursive size in bytes (no GNU du dependency)."""
    total = 0
    for root, _dirs, files in os.walk(path):
        for name in files:
            try:
                total += os.lstat(os.path.join(root, name)).st_size
            except OSError:
                pass
    return total


def emulate_sync_changes(ext_name, extensions_dir):
    """Read-only emulation of the core ``sync_extensions_from_filesystem()``.

    The core ``extensions install`` command (and post-migrate hooks) iterate
    ALL manifests in EXTENSIONS_DIR and create/update registry rows matched on
    django_app == folder name - including OTHER extensions' rows. This
    emulation computes, without writing anything, which registry rows a sync
    would create or update right now.

    Returns ``(others, own)``: ``others`` is a list of human-readable reasons
    for rows of OTHER extensions that would change (the installer refuses
    such runs - fail closed), ``own`` is the reason for this extension's own
    row (expected on upgrade) or None.
    """
    from pathlib import Path

    model = get_model_or_none("extension", "Extension")
    if model is None:
        raise RuntimeError("extension.Extension model unavailable for sync emulation")
    existing = {row.django_app: row for row in model.objects.all()}
    others = []
    own = None
    root = Path(extensions_dir) if extensions_dir else None
    if root is None or not root.exists():
        return others, own
    for entry in sorted(root.iterdir()):
        if not entry.is_dir():
            continue
        manifest = entry / "extension.json"
        if not manifest.is_file():
            continue
        try:
            data = json.loads(manifest.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if not isinstance(data, dict) or not data.get("name"):
            continue
        folder = entry.name
        defaults = {
            "name": data["name"],
            "description": data.get("description", ""),
            "version": data.get("version", "0.0.0"),
            "author": data.get("author", ""),
        }
        row = existing.get(folder)
        if row is None:
            change = f"would CREATE registry row for '{folder}'"
        else:
            changed = [k for k, v in defaults.items() if getattr(row, k) != v]
            change = (
                f"would UPDATE registry row for '{folder}' (fields: {', '.join(changed)})"
                if changed
                else None
            )
        if change is None:
            continue
        if folder == ext_name:
            own = change
        else:
            others.append(change)
    return others, own
