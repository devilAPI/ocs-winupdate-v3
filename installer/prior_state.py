#!/usr/bin/env python3
"""Preflight probe: prior installation state + writer-fencing gates.

Used by install.sh BEFORE anything is modified to decide whether the run is a
fresh install or an upgrade of an existing installation, and to enforce the
deployment-review gates:

  - Writer fencing (migration 0003): upgrading an EXISTING installation
    requires an explicit administrator attestation that application writers
    are stopped (handled by install.sh from the exit code below).
  - Transactional DDL (review blocker 3): on backends without transactional
    DDL (MySQL), a failed migration can leave the schema changed under
    UNCHANGED migration names (implicit commit). Upgrades on such backends
    are REFUSED (exit 6) - fresh installs remain allowed because their
    recovery target is "no extension state".
  - Core manifest sync (review blocker 4): ``extensions install`` iterates
    ALL manifests and can create/update OTHER extensions' registry rows.
    A read-only emulation refuses the run (exit 5) when a sync would change
    any row that does not belong to this extension.

The probe uses the OCS Python/Django environment but only raw SQL and
introspection - never the extension's own code and no core model imports -
so it works on any core version and before anything is deployed. It is
side-effect free (no bytecode, no log files, no database creation).

Exit codes:
  0  no prior operational state (fresh install) - no attestation needed
  3  prior operational state exists (upgrade) - attestation required
  1  probe failed (install.sh fails closed)
  5  REFUSED: core manifest sync would change other extensions' registry rows
  6  REFUSED: prior state exists but the DB backend lacks transactional DDL
"""

import argparse
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import installer_common as common

EXIT_FRESH = 0
EXIT_ERROR = 1
EXIT_PRIOR = 3
EXIT_SYNC_WOULD_TOUCH_OTHERS = 5
EXIT_NO_TRANSACTIONAL_DDL = 6


def main(argv):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--backend-dir", required=True)
    parser.add_argument("--extensions-dir", required=True)
    parser.add_argument("--ext-name", default="winupdate")
    args = parser.parse_args(argv)

    reasons = []

    # 1. File state: the .installed marker means the core loads this app.
    marker = os.path.join(args.extensions_dir, args.ext_name, ".installed")
    if os.path.isfile(marker):
        reasons.append("installed marker present (%s)" % marker)

    # 2. Database state. Raw SQL only; every check degrades to "absent" when
    #    the table does not exist (fresh database, older core, ...).
    transactional_ddl = None
    try:
        common.setup_django(args.backend_dir, read_only=True)
        from django.db import connection
        from django.db.migrations.recorder import MigrationRecorder

        existing = common.table_names()
        transactional_ddl = bool(
            getattr(connection.features, "can_rollback_ddl", False)
        )

        # Registry row (extension registry / enablement).
        registry_table = None
        model = common.get_model_or_none("extension", "Extension")
        if model is not None:
            registry_table = model._meta.db_table
        elif "extension_extension" in existing:
            registry_table = "extension_extension"
        if registry_table and registry_table in existing:
            with connection.cursor() as cursor:
                cursor.execute(
                    "SELECT 1 FROM %s WHERE django_app = %%s" % common.quote(registry_table),
                    [args.ext_name],
                )
                if cursor.fetchone():
                    reasons.append("extension registry row present")

        # Migration history.
        migration_table = MigrationRecorder.Migration._meta.db_table
        if migration_table in existing:
            with connection.cursor() as cursor:
                cursor.execute(
                    "SELECT 1 FROM %s WHERE app = %%s" % common.quote(migration_table),
                    [args.ext_name],
                )
                if cursor.fetchone():
                    reasons.append("migration history present")

        # Extension data tables.
        prefix = args.ext_name + "_"
        tables = sorted(t for t in existing if t.startswith(prefix))
        if tables:
            reasons.append("data table(s) present: %s" % ", ".join(tables))
    except Exception as exc:  # noqa: BLE001 - fail closed, install.sh decides
        print("probe error: %s" % exc, file=sys.stderr)
        return EXIT_ERROR

    prior = bool(reasons)

    # 3. Core manifest sync emulation (read-only): refuse when a sync would
    #    create/update registry rows of OTHER extensions during our run.
    try:
        others, own = common.emulate_sync_changes(args.ext_name, args.extensions_dir)
    except RuntimeError as exc:
        # A minimal/non-OCS layout has no registry to synchronize. The real
        # snapshot still requires every core model and fails closed later.
        if "model unavailable" not in str(exc):
            print("probe error during sync emulation: %s" % exc, file=sys.stderr)
            return EXIT_ERROR
        others, own = [], None
    except Exception as exc:  # noqa: BLE001
        print("probe error during sync emulation: %s" % exc, file=sys.stderr)
        return EXIT_ERROR
    if others:
        for reason in others:
            print("sync would change other extension: %s" % reason)
        return EXIT_SYNC_WOULD_TOUCH_OTHERS
    if own:
        print("sync will update this extension's own registry row: %s" % own)

    # 4. Transactional DDL gate for upgrades.
    if prior and transactional_ddl is False:
        print(
            "prior state exists but the database backend does not support "
            "transactional DDL (can_rollback_ddl=False); upgrades are refused "
            "because a failed migration could leave the schema changed under "
            "unchanged migration names"
        )
        return EXIT_NO_TRANSACTIONAL_DDL

    for reason in reasons:
        print("prior state: %s" % reason)
    if prior:
        print("transactional DDL supported: %s" % transactional_ddl)
        return EXIT_PRIOR
    print("prior state: none (fresh install)")
    return EXIT_FRESH


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
