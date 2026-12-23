#!/usr/bin/env bash
#
# install.sh — WinUpdate extension installer for OCS Inventory NG 3.x
#
# Installs (or upgrades) the WinUpdate extension into an existing OCS v3
# server: backend Django app + frontend console module + template section
# provisioning. Designed to be safe on non-standard installations:
#
#   - backend dir, console dir, python interpreter and extensions dir are
#     auto-detected but overridable by flags or environment variables
#   - an existing installation is backed up first and RESTORED on failure
#   - re-running the script is an in-place upgrade (setup is idempotent)
#   - --dry-run shows the plan without changing anything
#   - never modifies anything outside the winupdate namespace
#
# Usage:
#   ./install.sh [options]
#
# Options:
#   --backend DIR      OCS backend root (contains manage.py)   [$OCS_BACKEND_DIR, auto]
#   --console DIR      console/frontend root (contains public/) [$OCS_CONSOLE_DIR, auto]
#   --python PATH      python interpreter of the OCS venv        [$OCS_PYTHON, auto]
#   --extensions-dir DIR   backend EXTENSIONS_DIR override      [read from Django settings]
#   --no-frontend      skip deploying the console module
#   --restart          restart the detected app server after install
#                      (runserver or a systemd unit matching ocs*)
#   --dry-run          show what would be done, change nothing
#   -h | --help        this help
#
# Exit codes: 0 success · 1 usage/environment error · 2 install step failed
#             (on 2, any previously existing installation is restored)
#
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
EXT_NAME="winupdate"
BACKEND_SRC="$SCRIPT_DIR/winupdate/backend/winupdate"
FRONTEND_SRC="$SCRIPT_DIR/winupdate/frontend/winupdate"
STAMP="$(date +%Y%m%d-%H%M%S)"
BACKUP_DIR="/tmp/winupdate-install-backup-$STAMP"

# ---------------------------------------------------------------- options ---
DRY_RUN=0
RESTART=0
SKIP_FRONTEND=0
OPT_BACKEND="${OCS_BACKEND_DIR:-}"
OPT_CONSOLE="${OCS_CONSOLE_DIR:-}"
OPT_PYTHON="${OCS_PYTHON:-}"
OPT_EXTDIR=""

usage() { sed -n '2,32p' "$0" | sed 's/^# \{0,1\}//'; exit 1; }

while [ $# -gt 0 ]; do
    case "$1" in
        --backend)       OPT_BACKEND="$2"; shift 2 ;;
        --console)       OPT_CONSOLE="$2"; shift 2 ;;
        --python)        OPT_PYTHON="$2"; shift 2 ;;
        --extensions-dir) OPT_EXTDIR="$2"; shift 2 ;;
        --no-frontend)   SKIP_FRONTEND=1; shift ;;
        --restart)       RESTART=1; shift ;;
        --dry-run)       DRY_RUN=1; shift ;;
        -h|--help)       usage ;;
        *) echo "install.sh: unknown option: $1" >&2; usage ;;
    esac
done

log()  { printf '\033[1;34m==>\033[0m %s\n' "$*"; }
ok()   { printf '\033[1;32m OK\033[0m %s\n' "$*"; }
warn() { printf '\033[1;33mWARN\033[0m %s\n' "$*"; }
die()  { printf '\033[1;31mFAIL\033[0m %s\n' "$*" >&2; exit 2; }

run() {
    # run a command; echo it first (always, also in dry-run)
    printf '    $ %s\n' "$*"
    if [ "$DRY_RUN" -eq 0 ]; then "$@"; fi
}

# ------------------------------------------------------------- detection ---

# --- backend root: must contain manage.py and be an OCS v3 checkout
find_backend() {
    local candidate
    local -a candidates=()
    [ -n "$OPT_BACKEND" ] && candidates+=("$OPT_BACKEND")
    # common layouts
    candidates+=(
        "/opt/ocs-backend"
        "/opt/ocsinventory/ocs-backend"
        "/opt/OCSInventory-Server-Backend-Rework"
        "/usr/local/share/ocsinventory/backend"
        "/usr/share/ocsinventory/backend"
        "/var/www/ocsinventory/backend"
        "$HOME/OCSInventory-Server-Backend-Rework"
        "$SCRIPT_DIR/../.."          # vendored inside another repo
    )
    for candidate in "${candidates[@]}"; do
        if [ -f "$candidate/manage.py" ]; then
            BACKEND_DIR="$(cd "$candidate" && pwd)"
            return 0
        fi
    done
    return 1
}

# --- python: prefer an interpreter that can actually import Django
find_python() {
    local candidate
    local -a candidates=()
    [ -n "$OPT_PYTHON" ] && candidates+=("$OPT_PYTHON")
    # a venv sibling of the backend is the usual v3 layout
    local parent dir
    parent="$(dirname "$BACKEND_DIR")"
    for dir in "$parent"/*; do
        [ -x "$dir/bin/python" ] && candidates+=("$dir/bin/python")
    done
    [ -n "${VIRTUAL_ENV:-}" ] && candidates+=("$VIRTUAL_ENV/bin/python")
    candidates+=("$BACKEND_DIR/venv/bin/python" "$BACKEND_DIR/.venv/bin/python" python3)
    for candidate in "${candidates[@]}"; do
        if "$candidate" -c 'import django' >/dev/null 2>&1; then
            PY="$candidate"
            return 0
        fi
    done
    return 1
}

# --- extensions dir: read EXTENSIONS_DIR from the live Django settings
find_extensions_dir() {
    local detected
    if detected="$("$PY" - <<'EOF' 2>/dev/null
import os, sys
sys.path.insert(0, os.environ["WINUPDATE_BACKEND_DIR"])
os.environ.setdefault("DJANGO_SETTINGS_MODULE", "ocsinventory_backend.settings")
os.chdir(os.environ["WINUPDATE_BACKEND_DIR"])
import django
django.setup()
from django.conf import settings
print(settings.EXTENSIONS_DIR)
EOF
    )"; then
        EXT_DIR="$detected"
        return 0
    fi
    return 1
}

# --- console root: a dir containing public/extensions
find_console() {
    local candidate
    local -a candidates=()
    [ -n "$OPT_CONSOLE" ] && candidates+=("$OPT_CONSOLE")
    candidates+=(
        "/opt/OCSInventory-Server-Frontend-Rework"
        "/opt/ocsinventory/console"
        "/var/www/ocsinventory/console"
        "/usr/local/share/ocsinventory/console"
        "$HOME/OCSInventory-Server-Frontend-Rework"
        "$SCRIPT_DIR/../.."          # vendored inside another repo
    )
    for candidate in "${candidates[@]}"; do
        if [ -d "$candidate/public/extensions" ]; then
            CONSOLE_DIR="$(cd "$candidate" && pwd)"
            return 0
        fi
    done
    # last resort: any sibling dir of the backend with public/extensions
    local dir
    for dir in "$(dirname "$BACKEND_DIR")"/*/; do
        if [ -d "$dir/public/extensions" ]; then
            CONSOLE_DIR="$(cd "$dir" && pwd)"
            return 0
        fi
    done
    return 1
}

# --- app server restart (best effort, explicit --restart only)
restart_app_server() {
    # Only target processes that are actually python running manage.py
    # runserver: a bare `pgrep -f` also matches unrelated processes whose
    # command line merely CONTAINS the pattern (monitoring scripts, ssh
    # wrappers - killing those would tear down the caller's session).
    local pid exe cmdline pids=()
    for pid in $(pgrep -f "manage.py runserver" 2>/dev/null || true); do
        exe="$(readlink -f "/proc/$pid/exe" 2>/dev/null || true)"
        case "$exe" in
            *python*) pids+=("$pid") ;;
        esac
    done
    if [ "${#pids[@]}" -gt 0 ]; then
        cmdline="$(tr '\0' ' ' < "/proc/${pids[0]}/cmdline")"
        local restart_log="${TMPDIR:-/tmp}/ocs-runserver-restarted-by-winupdate.log"
        log "Restarting dev server (pids: ${pids[*]}): $cmdline"
        if [ "$DRY_RUN" -eq 0 ]; then
            kill "${pids[@]}" 2>/dev/null || true
            sleep 1
            for pid in "${pids[@]}"; do kill -9 "$pid" 2>/dev/null || true; done
            # setsid + </dev/null: the restarted server survives this
            # script's (and its caller's) exit
            ( cd "$BACKEND_DIR" && setsid nohup $cmdline >>"$restart_log" 2>&1 < /dev/null & )
            ok "dev server restarted (log: $restart_log)"
        fi
        return
    fi
    local unit
    if unit="$(systemctl list-units --type=service --no-legend 'ocs*' 2>/dev/null | awk '{print $1; exit}')"; then
        [ -n "$unit" ] || { warn "no app server detected; restart it yourself"; return; }
        run systemctl restart "$unit"
        return
    fi
    warn "no app server detected; restart your WSGI/ASGI workers yourself"
}

# ---------------------------------------------------------------- plan ---

log "WinUpdate extension installer for OCS Inventory NG 3.x"

[ -d "$BACKEND_SRC" ] || { echo "cannot find backend sources at $BACKEND_SRC (run from the repo root)" >&2; exit 1; }
[ -d "$FRONTEND_SRC" ] || SKIP_FRONTEND=1

log "Detecting OCS installation..."
if ! find_backend; then
    cat >&2 <<EOF
FAIL  could not locate the OCS v3 backend (a directory containing manage.py).
      Pass it explicitly:   ./install.sh --backend /path/to/ocs-backend
      or export OCS_BACKEND_DIR=/path/to/ocs-backend
EOF
    exit 1
fi
ok "backend: $BACKEND_DIR"

if ! find_python; then
    cat >&2 <<EOF
FAIL  no usable python interpreter found (need one that can import Django).
      Pass the venv python explicitly: ./install.sh --python /opt/venv/bin/python
EOF
    exit 1
fi
ok "python:  $PY ($("$PY" -c 'import django; print("Django", django.get_version())' 2>/dev/null || echo "django import failed"))"

export WINUPDATE_BACKEND_DIR="$BACKEND_DIR"
if [ -n "$OPT_EXTDIR" ]; then
    EXT_DIR="$OPT_EXTDIR"
else
    if ! find_extensions_dir; then
        warn "could not read EXTENSIONS_DIR from Django settings; falling back to $BACKEND_DIR/extensions"
        EXT_DIR="$BACKEND_DIR/extensions"
    fi
fi
ok "extensions dir: $EXT_DIR"
[ -d "$EXT_DIR" ] || die "extensions dir '$EXT_DIR' does not exist - is this an OCS v3 server?"

TARGET_EXT_DIR="$EXT_DIR/$EXT_NAME"
[ -w "$EXT_DIR" ] || die "no write permission in $EXT_DIR (run as the OCS user or root)"

# preflight: the interpreter must have a working DB connection. This catches
# "right python, missing environment" (settings load fine without the DB env
# but every manage.py DB command would explode mid-install).
if ! ( cd "$BACKEND_DIR" && "$PY" - <<'PREFLIGHT' >/dev/null 2>&1
import os
os.environ.setdefault("DJANGO_SETTINGS_MODULE", "ocsinventory_backend.settings")
import django
django.setup()
from django.db import connection
connection.ensure_connection()
PREFLIGHT
) ; then
    cat >&2 <<EOF2
FAIL  the detected python ($PY) cannot connect to the OCS database.
      The install must run in the OCS server's environment (the same one
      your app server runs with - env file, systemd EnvironmentFile,
      activated venv, ...). For example on a dev rig:
          source /path/to/env.sh && ./install.sh
      or point --python at the right interpreter AFTER sourcing the env.
EOF2
    exit 1
fi
ok "database connection: working"

FRONTEND_TARGET=""
if [ "$SKIP_FRONTEND" -eq 0 ]; then
    if find_console; then
        ok "console: $CONSOLE_DIR"
        FRONTEND_TARGET="$CONSOLE_DIR/public/extensions/$EXT_NAME"
        [ -w "$CONSOLE_DIR/public/extensions" ] || die "no write permission in $CONSOLE_DIR/public/extensions"
    else
        warn "console (public/extensions) not found - skipping frontend deployment"
        warn "deploy manually: cp -r winupdate/frontend/winupdate <console>/public/extensions/"
    fi
fi

echo
log "Plan:"
echo "    1. backup existing installation to $BACKUP_DIR (if any)"
echo "    2. copy backend app -> $TARGET_EXT_DIR"
[ -n "$FRONTEND_TARGET" ] && echo "    3. copy console module -> $FRONTEND_TARGET"
echo "    4. manage.py extensions install $EXT_NAME --noinput --enable   (registers + migrates)"
echo "    5. manage.py winupdate_setup                                    (template section)"
[ "$RESTART" -eq 1 ] && echo "    6. restart app server"
echo
[ "$DRY_RUN" -eq 1 ] && { log "dry-run: no changes made"; exit 0; }

# ------------------------------------------------------------ rollback ---
did_backup_backend=0
did_backup_frontend=0
restore_on_failure() {
    local rc=$?
    if [ "$rc" -ne 0 ]; then
        warn "install failed (rc=$rc) - restoring previous state"
        if [ "$did_backup_backend" -eq 1 ]; then
            rm -rf "$TARGET_EXT_DIR"
            [ -d "$BACKUP_DIR/backend" ] && cp -a "$BACKUP_DIR/backend" "$TARGET_EXT_DIR"
        fi
        if [ "$did_backup_frontend" -eq 1 ] && [ -n "$FRONTEND_TARGET" ]; then
            rm -rf "$FRONTEND_TARGET"
            [ -d "$BACKUP_DIR/frontend" ] && cp -a "$BACKUP_DIR/frontend" "$FRONTEND_TARGET"
        fi
        warn "restored; see the messages above for the failure reason"
    fi
    rm -rf "$BACKUP_DIR"
    exit "$rc"
}
trap restore_on_failure EXIT

# ---------------------------------------------------------------- steps ---

# 1+2. backend deploy with backup
mkdir -p "$BACKUP_DIR"
had_marker=0
[ -f "$TARGET_EXT_DIR/.installed" ] && had_marker=1
if [ -d "$TARGET_EXT_DIR" ]; then
    log "Backing up existing backend extension..."
    cp -a "$TARGET_EXT_DIR" "$BACKUP_DIR/backend"
    did_backup_backend=1
    rm -rf "$TARGET_EXT_DIR"
fi
run mkdir -p "$TARGET_EXT_DIR"
log "Deploying backend app..."
( cd "$BACKEND_SRC" && tar cf - --exclude='__pycache__' --exclude='*.pyc' . ) | ( cd "$TARGET_EXT_DIR" && tar xf - )
# CRITICAL: preserve the .installed marker on upgrades. Without it the app
# loader drops the app from INSTALLED_APPS while the DB row still mounts its
# URL config -> EVERY manage.py command on the server crashes with
# "Model class ... isn't in an application in INSTALLED_APPS".
# (A fresh install has no marker; `extensions install` creates it.)
if [ "$had_marker" -eq 1 ]; then
    touch "$TARGET_EXT_DIR/.installed"
    ok ".installed marker preserved (upgrade)"
fi
ok "backend deployed to $TARGET_EXT_DIR"

# 3. frontend deploy with backup
if [ -n "$FRONTEND_TARGET" ]; then
    if [ -d "$FRONTEND_TARGET" ]; then
        log "Backing up existing console module..."
        cp -a "$FRONTEND_TARGET" "$BACKUP_DIR/frontend"
        did_backup_frontend=1
        rm -rf "$FRONTEND_TARGET"
    fi
    run mkdir -p "$FRONTEND_TARGET"
    log "Deploying console module..."
    ( cd "$FRONTEND_SRC" && tar cf - . ) | ( cd "$FRONTEND_TARGET" && tar xf - )
    ok "console module deployed to $FRONTEND_TARGET"
fi

# 4. register + migrate + enable
log "Registering extension (install + enable)..."
( cd "$BACKEND_DIR" && run "$PY" manage.py extensions install "$EXT_NAME" --noinput --enable ) \
    || die "extensions install failed"
ok "extension installed and enabled"

# 5. provision the template section
log "Provisioning the WinUpd WIN template section..."
( cd "$BACKEND_DIR" && run "$PY" manage.py winupdate_setup ) \
    || die "winupdate_setup failed"
ok "template section provisioned (idempotent on re-run)"

# 6. optional restart
if [ "$RESTART" -eq 1 ]; then
    restart_app_server
else
    cat <<EOF

    ACTION REQUIRED: the app server must reload to mount the new routes.
    - dev runserver: restart it (it auto-reloads on file changes, but the
      URL table is built at startup)
    - production: restart your WSGI/ASGI workers (systemctl, supervisor...)
      or re-run this script with --restart

EOF
fi

# --------------------------------------------------------------- verify ---
log "Verifying..."
( cd "$BACKEND_DIR" && "$PY" manage.py extensions list ) | grep -E "^$EXT_NAME" \
    || die "extension not listed after install"
( cd "$BACKEND_DIR" && "$PY" manage.py extensions list ) | grep -E "^$EXT_NAME" | grep -q yes \
    || die "extension listed but not enabled"
ok "extensions list: $EXT_NAME enabled"

echo
ok "WinUpdate installed successfully."
echo "    Windows agents report on their next inventory cycle."
echo "    Console: menu entry 'Windows Update' (reload the console page)."
[ "$did_backup_backend" -eq 1 ] && echo "    Backup of the previous version: $BACKUP_DIR (kept)"
trap - EXIT
[ "$did_backup_backend" -eq 0 ] && rm -rf "$BACKUP_DIR"
exit 0
