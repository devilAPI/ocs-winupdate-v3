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
#   - a portable pre-install snapshot (files + every WinUpdate-owned DB
#     state: extension tables, schema/migration rows, registry/enablement,
#     the winupdate scheduler row and only the 'WinUpd WIN' section/field
#     rows) is taken before anything changes; on failure a coordinated
#     recovery reverses only this extension's migrations to the captured
#     prior target, restores the snapshotted rows and data, then restores
#     the previous files and verifies the result
#   - a failed FRESH install is disabled/removed cleanly; a failed UPGRADE
#     restores the prior schema/data/files without purging shared rows
#   - re-running the script is an in-place upgrade (setup is idempotent)
#   - --dry-run shows the plan without changing anything
#   - never modifies anything outside the winupdate namespace
#
# Restart and health verification:
#   - --restart only touches a runserver whose executable AND working
#     directory match this backend, or the explicit --systemd-unit; no
#     generic ocs* unit is ever selected
#   - after the restart, bounded process health checks run; when
#     OCS_HEALTH_URL is set, a bounded authenticated HTTP health check runs
#     too (credential via OCS_HEALTH_TOKEN or OCS_HEALTH_TOKEN_FILE - env or
#     file only, never command-line arguments; see installer/healthcheck.py)
#
# Usage:
#   ./install.sh [options]
#
# Options:
#   --backend DIR      OCS backend root (contains manage.py)   [$OCS_BACKEND_DIR, auto]
#   --console DIR      console root (contains extensions/ or public/extensions/),
#                      or the extensions folder itself      [$OCS_CONSOLE_DIR, auto]
#   --python PATH      python interpreter of the OCS venv        [$OCS_PYTHON, auto]
#   --extensions-dir DIR   backend EXTENSIONS_DIR override      [read from Django settings]
#   --env-file FILE    environment file with the server's DB credentials,
#                      sourced (exported) before any Django settings probe;
#                      on apt hosts pass e.g.
#                      /usr/share/ocsinventory-backend/.env     [$OCS_ENV_FILE,
#                      auto-probed in common locations when unset]
#   --no-frontend      skip deploying the console module
#   --restart          restart the app server after install
#                      (matching runserver, or the explicit --systemd-unit)
#   --systemd-unit UNIT  verified administrator-supplied systemd unit to restart
#   --restart-unit UNIT  restart exactly this systemd unit after install
#                      (ownership-verified like --systemd-unit; unattended-safe:
#                       this is the only automatic restart in --yes runs)
#   --probe-unit UNIT  diagnostic: print whether UNIT is verifiably owned by
#                      this backend and which source matched (ExecStart,
#                      WorkingDirectory, Environment or a referenced config
#                      file such as a uwsgi ini); changes nothing, exit 0/1
#   --yes              unattended run: never prompt, and never restart anything
#                      that was not explicitly requested via --restart /
#                      --restart-unit                     [$OCS_YES=1]
#   --maintenance-confirmed
#                      attest that application writers are stopped before the
#                      schema migrations run (required for UPGRADES of an
#                      existing installation; env: OCS_MAINTENANCE_CONFIRMED=1)
#   --dry-run          show what would be done, change nothing
#   -h | --help        this help
#
# Writer fencing for upgrades:
#   Migration 0003 (report-identity backfill + unique constraint) is only
#   deterministic when no old or new application worker writes extension data
#   concurrently. Upgrading an EXISTING WinUpdate installation therefore
#   requires --maintenance-confirmed (or OCS_MAINTENANCE_CONFIRMED=1),
#   attesting that the application writers are stopped for the maintenance
#   window. Without it the installer refuses before changing anything.
#   Fresh installs need no attestation (no extension writers exist yet).
#   The installer never stops processes itself; when verified backend
#   processes for this backend are still active it warns loudly and proceeds
#   only on the explicit attestation.
#
# Environment for the optional HTTP health check (never command-line secrets):
#   OCS_HEALTH_URL          URL to GET after the restart
#   OCS_HEALTH_TOKEN        credential sent as 'Authorization: Token <token>'
#   OCS_HEALTH_TOKEN_FILE   file with the credential (alternative to the above)
#   OCS_HEALTH_TIMEOUT / OCS_HEALTH_INTERVAL / OCS_HEALTH_REQUEST_TIMEOUT /
#   OCS_HEALTH_EXPECT       bounds and expected status (see healthcheck.py)
#
# Exit codes: 0 success · 1 usage/environment error · 2 install step failed
#             (on 2, the coordinated snapshot recovery runs: DB state, then
#             files, then verification; the backup is always kept)
#
#             A restart that cannot be performed or verified does NOT fail
#             the install: the completed install is kept, a manual-restart
#             ACTION REQUIRED note is printed and the exit code stays 0.
#             (SysV-generated units like Debian's uwsgi wrapper never expose
#             a MainPID; their stable active state is accepted as success.)
#
set -euo pipefail

# Probes must never write bytecode caches into the OCS installation
# (deployment review: dry-run side effects).
export PYTHONDONTWRITEBYTECODE=1

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
EXT_NAME="winupdate"
SECTION_NAME="WinUpd WIN"
SCHEDULER_NAME="winupdateIngest"
BACKEND_SRC="$SCRIPT_DIR/winupdate/backend/winupdate"
FRONTEND_SRC="$SCRIPT_DIR/winupdate/frontend/winupdate"
INSTALLER_DIR="$SCRIPT_DIR/installer"
BACKUP_DIR=""

# ---------------------------------------------------------------- options ---
DRY_RUN=0
RESTART=0
SKIP_FRONTEND=0
RESTART_DONE=0
YES_FLAG=0
case "${OCS_YES:-}" in
    1|true|TRUE|yes|YES|Yes) YES_FLAG=1 ;;
    *) YES_FLAG=0 ;;
esac
OPT_BACKEND="${OCS_BACKEND_DIR:-}"
OPT_CONSOLE="${OCS_CONSOLE_DIR:-}"
OPT_PYTHON="${OCS_PYTHON:-}"
OPT_EXTDIR=""
OPT_SYSTEMD_UNIT="${OCS_SYSTEMD_UNIT:-}"
OPT_RESTART_UNIT="${OCS_RESTART_UNIT:-}"
OPT_PROBE_UNIT="${OCS_PROBE_UNIT:-}"
OPT_ENV_FILE="${OCS_ENV_FILE:-}"
# Writer-fencing attestation for upgrades (flag or environment).
MAINTENANCE_CONFIRMED="${OCS_MAINTENANCE_CONFIRMED:-}"
case "$MAINTENANCE_CONFIRMED" in
    1|true|TRUE|yes|YES|Yes) MAINTENANCE_CONFIRMED=1 ;;
    *) MAINTENANCE_CONFIRMED=0 ;;
esac

usage() { sed -n '2,/^set -euo pipefail$/p' "$0" | sed '$d' | sed 's/^# \{0,1\}//'; exit 1; }

while [ $# -gt 0 ]; do
    case "$1" in
        --backend)       OPT_BACKEND="$2"; shift 2 ;;
        --console)       OPT_CONSOLE="$2"; shift 2 ;;
        --python)        OPT_PYTHON="$2"; shift 2 ;;
        --extensions-dir) OPT_EXTDIR="$2"; shift 2 ;;
        --systemd-unit)  OPT_SYSTEMD_UNIT="$2"; shift 2 ;;
        --restart-unit)  OPT_RESTART_UNIT="$2"; shift 2 ;;
        --probe-unit)    OPT_PROBE_UNIT="$2"; shift 2 ;;
        --yes)           YES_FLAG=1; shift ;;
        --env-file)      OPT_ENV_FILE="$2"; shift 2 ;;
        --maintenance-confirmed) MAINTENANCE_CONFIRMED=1; shift ;;
        --no-frontend)   SKIP_FRONTEND=1; shift ;;
        --restart)       RESTART=1; shift ;;
        --dry-run)       DRY_RUN=1; shift ;;
        -h|--help)       usage ;;
        *) echo "install.sh: unknown option: $1" >&2; usage ;;
    esac
done

# --restart-unit UNIT is the unattended-safe explicit form: it implies
# --restart with this exact, ownership-verified unit (a conflicting
# --systemd-unit is a usage error).
if [ -n "$OPT_RESTART_UNIT" ]; then
    if [ -n "$OPT_SYSTEMD_UNIT" ] && [ "$OPT_SYSTEMD_UNIT" != "$OPT_RESTART_UNIT" ]; then
        echo "install.sh: --systemd-unit and --restart-unit conflict" >&2
        usage
    fi
    RESTART=1
    OPT_SYSTEMD_UNIT="$OPT_RESTART_UNIT"
fi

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
    if [ -n "$OPT_BACKEND" ]; then
        [ -f "$OPT_BACKEND/manage.py" ] || return 1
        BACKEND_DIR="$(cd "$OPT_BACKEND" && pwd)"
        return 0
    fi
    local candidate
    local -a candidates=()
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
# PY_TRIED collects every candidate that was probed so the failure message
# can show exactly what was tried (one per line).
PY_TRIED=""

_python_usable() {  # _python_usable <candidate> -> 0 when it imports Django
    local candidate="$1"
    [ -n "$candidate" ] || return 1
    command -v "$candidate" >/dev/null 2>&1 || return 1
    "$candidate" -c 'import django' >/dev/null 2>&1
}

# Candidates from an executable wrapper script's shebang line. Handles both
# absolute shebangs (#!/opt/venv/bin/python) and env-style ones
# (#!/usr/bin/env python3): the literal '/usr/bin/env python3' is NOT an
# executable - the interpreter name after 'env' must be resolved via PATH.
_shebang_pythons() {  # _shebang_pythons <script> -> prints candidate paths
    local script="$1" first interpreter rest
    [ -f "$script" ] && [ -x "$script" ] || return 0
    first="$(head -n1 "$script" 2>/dev/null || true)"
    case "$first" in
        '#!'*) ;;
        *) return 0 ;;
    esac
    rest="${first#\#!}"
    rest="${rest# *}"
    rest="${rest%$'\r'}"
    case "$rest" in
        /usr/bin/env\ *|/bin/env\ *|env\ *)
            interpreter="${rest#*env }"
            interpreter="${interpreter%% *}"
            command -v "$interpreter" 2>/dev/null || true
            ;;
        /*)
            printf '%s\n' "${rest%% *}"
            ;;
    esac
    return 0
}

find_python() {
    local candidate dir parent
    if [ -n "$OPT_PYTHON" ]; then
        PY_TRIED="explicit --python $OPT_PYTHON"
        if _python_usable "$OPT_PYTHON"; then
            PY="$OPT_PYTHON"
            return 0
        fi
        return 1
    fi
    local -a candidates=()
    # a venv sibling of the backend is the usual v3 layout
    parent="$(dirname "$BACKEND_DIR")"
    for dir in "$parent"/*; do
        [ -x "$dir/bin/python" ] && candidates+=("$dir/bin/python")
    done
    [ -n "${VIRTUAL_ENV:-}" ] && candidates+=("$VIRTUAL_ENV/bin/python")
    candidates+=(
        "$BACKEND_DIR/venv/bin/python"
        "$BACKEND_DIR/.venv/bin/python"
        # distro layouts (e.g. apt packages): the venv lives outside the
        # backend tree
        /usr/lib/ocsinventory-backend/venv/bin/python
        /usr/share/ocsinventory-backend/venv/bin/python
        /usr/local/ocsinventory-backend/venv/bin/python
        /opt/venv/bin/python
    )
    # wrapper/service scripts may point at the interpreter via their shebang
    while IFS= read -r candidate; do
        [ -n "$candidate" ] && candidates+=("$candidate")
    done < <(_shebang_pythons /usr/bin/ocsinventory-backend 2>/dev/null)
    while IFS= read -r candidate; do
        [ -n "$candidate" ] && candidates+=("$candidate")
    done < <(_shebang_pythons /usr/local/bin/ocsinventory-backend 2>/dev/null)
    # last resort: the system interpreter (rarely has Django installed, but
    # it is the documented fallback and appears in the tried list)
    candidates+=(python3)
    for candidate in "${candidates[@]}"; do
        PY_TRIED="${PY_TRIED}${PY_TRIED:+$'\n'}${candidate}"
        if _python_usable "$candidate"; then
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
from django.conf import settings
settings.LOGGING_CONFIG = None
import django
django.setup()
print(settings.EXTENSIONS_DIR)
EOF
    )"; then
        EXT_DIR="$detected"
        return 0
    fi
    return 1
}

# --- console root: a dir with the extensions folder, either directly
# (built-SPA/apt layout) or under public/ (vite dev layout). CONSOLE_EXT_DIR
# is where extension frontends are deployed; --console accepts the console
# root OR the extensions folder itself.
find_console() {
    local candidate dir extroot
    if [ -n "$OPT_CONSOLE" ]; then
        for extroot in "$OPT_CONSOLE/public/extensions" "$OPT_CONSOLE/extensions" "$OPT_CONSOLE"; do
            if [ -d "$extroot" ]; then
                CONSOLE_DIR="$(cd "$OPT_CONSOLE" && pwd)"
                CONSOLE_EXT_DIR="$(cd "$extroot" && pwd)"
                return 0
            fi
        done
        return 1
    fi
    local -a candidates=()
    candidates+=(
        "/opt/OCSInventory-Server-Frontend-Rework"
        "/opt/ocsinventory/console"
        "/var/www/ocsinventory/console"
        "/usr/share/ocsinventory/console"
        "/usr/share/ocsinventory-frontend"
        "/usr/local/share/ocsinventory/console"
        "$HOME/OCSInventory-Server-Frontend-Rework"
        "$SCRIPT_DIR/../.."          # vendored inside another repo
    )
    # The BACKEND dir also has an extensions/ folder (the Django apps) - it
    # must never be mistaken for the console. Verified: extroot must differ
    # from the backend's own extensions dir and candidate from the backend.
    _console_extroot_ok() {  # _console_extroot_ok <candidate> <extroot>
        [ "$(cd "$1" && pwd)" != "$BACKEND_DIR" ] || return 1
        [ "$(cd "$2" && pwd)" != "$EXT_DIR" ] || return 1
        return 0
    }
    for candidate in "${candidates[@]}"; do
        [ -d "$candidate" ] || continue
        for extroot in "$candidate/public/extensions" "$candidate/extensions"; do
            if [ -d "$extroot" ] && _console_extroot_ok "$candidate" "$extroot"; then
                CONSOLE_DIR="$(cd "$candidate" && pwd)"
                CONSOLE_EXT_DIR="$(cd "$extroot" && pwd)"
                return 0
            fi
        done
    done
    # last resort: any sibling dir of the backend with an extensions folder,
    # under public/ (vite dev) or directly (built SPA / apt layout); the
    # backend itself is excluded (it is not the console)
    for dir in "$(dirname "$BACKEND_DIR")"/*/; do
        for extroot in "${dir}public/extensions" "${dir}extensions"; do
            if [ -d "$extroot" ] && _console_extroot_ok "$dir" "$extroot"; then
                CONSOLE_DIR="$(cd "$dir" && pwd)"
                CONSOLE_EXT_DIR="$(cd "$extroot" && pwd)"
                return 0
            fi
        done
    done
    return 1
}

# --------------------------------------------- bounded process health ------

# Strict process identity helpers. No generic ocs* process/unit is ever used.
RUNSERVER_ARGV=()
RUNSERVER_OLD_STARTS=""

process_start_time() {  # /proc starttime field, robust to spaces in comm
    "$PY" - "$1" <<'EOF'
import sys
try:
    data = open(f"/proc/{sys.argv[1]}/stat", "rb").read().decode("utf-8", "replace")
    print(data.rpartition(") ")[2].split()[19])
except (OSError, IndexError):
    print("")
EOF
}

pid_running() {
    [ -d "/proc/$1" ] || return 1
    ps -o stat= -p "$1" 2>/dev/null | grep -q '^[ZX]' && return 1
    return 0
}

pid_in_list() {  # pid_in_list <pid> <space-separated-list>
    local wanted="$1" pid
    for pid in $2; do [ "$pid" = "$wanted" ] && return 0; done
    return 1
}

runserver_argv() {  # NUL-safe argv read; works without mapfile -d
    RUNSERVER_ARGV=()
    local arg
    # /proc read race: the process may exit between the pgrep listing and
    # this read. A vanished/unreadable cmdline must be a clean "not owned"
    # (return 1), never an unhandled redirection failure under set -e.
    [ -r "/proc/$1/cmdline" ] || return 1
    while IFS= read -r -d '' arg; do RUNSERVER_ARGV+=("$arg"); done < "/proc/$1/cmdline"
    [ "${#RUNSERVER_ARGV[@]}" -gt 0 ]
}

runserver_owned() {  # runserver_owned <pid>; validates exe, argv and manage.py
    local pid="$1" exe cwd py_real manage_real arg found=0
    pid_running "$pid" || return 1
    runserver_argv "$pid" || return 1
    exe="$(readlink -f "/proc/$pid/exe" 2>/dev/null || true)"
    cwd="$(readlink -f "/proc/$pid/cwd" 2>/dev/null || true)"
    py_real="$(readlink -f "$PY" 2>/dev/null || true)"
    [ -n "$exe" ] && [ "$exe" = "$py_real" ] || return 1
    [ "$cwd" = "$BACKEND_DIR" ] || return 1
    case "${RUNSERVER_ARGV[1]:-}" in
        /*) manage_real="$(readlink -f "${RUNSERVER_ARGV[1]}" 2>/dev/null || true)" ;;
        *) manage_real="$(readlink -f "/proc/$pid/cwd/${RUNSERVER_ARGV[1]:-}" 2>/dev/null || true)" ;;
    esac
    [ "$manage_real" = "$(readlink -f "$BACKEND_DIR/manage.py")" ] || return 1
    for arg in "${RUNSERVER_ARGV[@]:2}"; do
        [ "$arg" = "runserver" ] && found=1
    done
    [ "$found" -eq 1 ]
}

matching_runserver_pids() {
    local pid
    for pid in $(pgrep -f "manage.py runserver" 2>/dev/null || true); do
        runserver_owned "$pid" && printf '%s\n' "$pid"
    done
    # No match is a valid empty result, not a shell failure under set -e.
    return 0
}

wait_for_runserver() {  # wait_for_runserver [old-pid-list]
    local old="${1:-}" stable=0 i pids pid new
    for i in $(seq 1 15); do
        pids="$(matching_runserver_pids)"
        new=""
        for pid in $pids; do
            if ! pid_in_list "$pid" "$old"; then new="$pid"; break; fi
            local recorded current
            recorded="$(echo "$RUNSERVER_OLD_STARTS" | tr ' ' '\n' | sed -n "s/^$pid:\(.*\)$/\1/p")"
            current="$(process_start_time "$pid")"
            if [ -z "$recorded" ] || [ "$current" != "$recorded" ]; then new="$pid"; break; fi
        done
        if [ -n "$new" ]; then
            stable=$((stable + 1)); [ "$stable" -ge 3 ] && return 0
        else
            stable=0
        fi
        sleep 1
    done
    return 1
}

wait_for_unit() {  # wait_for_unit <unit> [old-main-pid]
    # Units that expose no main PID are legitimate: Debian's SysV generator
    # produces Type=forking units with GuessMainPID=no and RemainAfterExit=yes
    # (e.g. the uwsgi SysV wrapper), so MainPID is 0 before AND after a
    # successful restart. For those, a stable "active" state is the only
    # available signal and must be accepted. Units that DO expose a main PID
    # (native systemd services, runserver wrappers) still require a NEW pid.
    local unit="$1" old="${2:-}" stable=0 i active main utype
    utype="$(timeout 30 systemctl show "$unit" -p Type --value 2>/dev/null || true)"
    for i in $(seq 1 15); do
        active=0; main=""
        timeout 30 systemctl is-active --quiet "$unit" 2>/dev/null && active=1
        main="$(timeout 30 systemctl show "$unit" -p MainPID --value 2>/dev/null || true)"
        if [ "$active" -ne 1 ]; then
            stable=0
        elif [ -n "$main" ] && [ "$main" != 0 ]; then
            if [ -z "$old" ] || [ "$main" != "$old" ]; then
                stable=$((stable + 1)); [ "$stable" -ge 3 ] && return 0
            else
                stable=0
            fi
        elif [ "$utype" = "forking" ] || [ "$utype" = "oneshot" ]; then
            # no main PID at all (before and after): accept the stable
            # active state - there is no stronger signal for this unit type
            stable=$((stable + 1)); [ "$stable" -ge 3 ] && return 0
        else
            stable=0
        fi
        sleep 2
    done
    return 1
}

# Follow config-file arguments in a systemd ExecStart line: uwsgi
# (--ini/--xml/--yaml/--json, also as separate tokens), gunicorn and friends
# point at config files whose CONTENT references the backend/venv
# (uwsgi ini: chdir=/..., virtualenv=/..., wsgi-file=/...). Directories are
# scanned shallowly (uwsgi emperor / apps-enabled). Everything is size-bounded.
_exec_config_refs() {  # _exec_config_refs <execstart-line> -> prints content
    local exec_start="$1" token path file
    printf '%s\n' "$exec_start" | tr ' ' '\n' | while IFS= read -r token; do
        case "$token" in
            --ini=*|--xml=*|--yaml=*|--yml=*|--json=*|--config=*|--conf=*)
                path="${token#*=}" ;;
            --ini|--xml|--yaml|--yml|--json|--config|--conf)
                read -r path || continue ;;
            /*) path="$token" ;;
            *) continue ;;
        esac
        case "$path" in
            /*) ;;
            *) continue ;;
        esac
        if [ -f "$path" ] && [ -r "$path" ]; then
            head -c 262144 "$path" 2>/dev/null
            printf '\n'
        elif [ -d "$path" ] && [ -x "$path" ]; then
            # emperor/app directory: read its (bounded) config files
            for file in "$path"/*.ini "$path"/*.json "$path"/*.xml "$path"/*.yaml "$path"/*.yml; do
                [ -f "$file" ] && [ -r "$file" ] || continue
                head -c 262144 "$file" 2>/dev/null
                printf '\n'
            done
        fi
    done
    # Debian uwsgi: whether the unit is a uwsgi@instance template (--ini
    # /etc/uwsgi/apps-enabled/%i.ini) or the SysV wrapper (/etc/init.d/uwsgi
    # start, which references nothing), the backend/venv reference lives in
    # /etc/uwsgi/apps-enabled/*.ini. Scan the app directory whenever ExecStart
    # mentions uwsgi - the ini CONTENT still carries the ownership proof
    # (chdir/virtualenv referencing this backend or its venv), so nothing
    # unverified is ever matched.
    case "$exec_start" in
        *uwsgi*)
            for file in /etc/uwsgi/apps-enabled/*.ini; do
                [ -f "$file" ] && [ -r "$file" ] || continue
                head -c 262144 "$file" 2>/dev/null
                printf '\n'
            done
            ;;
    esac
    return 0
}

# Pure ownership decision on a combined references string.
unit_owned_by_refs() {  # unit_owned_by_refs <refs>
    local refs="$1" venv_root
    [ -n "${refs// /}" ] || return 1
    case "$refs" in
        *"$BACKEND_DIR"*) return 0 ;;
    esac
    # The venv match only applies when $PY really lives in a virtualenv.
    # For a SYSTEM python (/usr/bin/python3) the derived root would be /usr
    # and would match nearly every unit on the box (docker, ssh, ...) - a
    # system interpreter can never prove ownership. pyvenv.cfg is the
    # documented venv marker (venv creation writes it into the venv root).
    venv_root="$(dirname "$(dirname "$PY")")"
    if [ -n "$PY" ] && [ -f "$venv_root/pyvenv.cfg" ]; then
        case "$refs" in
            *"$venv_root"*) return 0 ;;
        esac
    fi
    return 1
}

systemd_unit_owned() {  # prove the unit belongs to this backend
    # Ownership = ExecStart, WorkingDirectory or Environment references this
    # backend ($BACKEND_DIR) or its specific venv (the parent of the
    # interpreter's bin dir) - OR a config file referenced by ExecStart does
    # (uwsgi ini: chdir=/..., virtualenv=/...). This covers runserver/
    # manage.py units AND WSGI servers (uwsgi, gunicorn). Units whose
    # properties reference neither are never touched.
    local unit="$1" show exec_start work_dir environment refs
    show="$(timeout 30 systemctl show "$unit" -p ExecStart -p WorkingDirectory -p Environment --no-legend 2>/dev/null)" || return 1
    exec_start="$(echo "$show" | sed -n 's/^ExecStart=//p' | head -1)"
    work_dir="$(echo "$show" | sed -n 's/^WorkingDirectory=//p' | head -1)"
    environment="$(echo "$show" | sed -n 's/^Environment=//p' | tr '\n' ' ')"
    refs="$exec_start $work_dir $environment
$(_exec_config_refs "$exec_start" 2>/dev/null)"
    unit_owned_by_refs "$refs"
}

# All RUNNING services that verifiably belong to this backend, one per line.
list_owned_units() {
    local unit
    while IFS= read -r unit; do
        [ -n "$unit" ] || continue
        if systemd_unit_owned "$unit" >/dev/null 2>&1; then
            printf '%s\n' "$unit"
        fi
    done < <(timeout 30 systemctl list-units --type=service --state=running \
             --no-legend --no-pager 2>/dev/null | awk '{print $1}')
    return 0
}

# --- app server restart (explicit --restart only, verified ownership)
# A restart failure is NOT an install failure: the files, migrations, registry
# and setup steps completed and are verified afterwards. The extension simply
# is not reloaded until an operator restarts the app server. Rolling back a
# good install because its reload could not be confirmed (e.g. a SysV unit
# whose MainPID cannot be checked) destroys working state for no benefit.
RESTART_FAILED=0
restart_failed() {  # restart_failed <message>
    RESTART_FAILED=1
    warn "restart could not be confirmed: $1"
    warn "the WinUpdate install itself COMPLETED; the app server just could not be reloaded/verified."
    print_manual_restart_note
    return 0
}

restart_app_server() {
    # Explicit unit takes precedence and is never guessed from a name pattern.
    if [ -n "$OPT_SYSTEMD_UNIT" ]; then
        if ! systemd_unit_owned "$OPT_SYSTEMD_UNIT"; then
            restart_failed "systemd unit $OPT_SYSTEMD_UNIT is not verifiably owned by $BACKEND_DIR"
            return 0
        fi
        local old_main=""
        old_main="$(timeout 30 systemctl show "$OPT_SYSTEMD_UNIT" -p MainPID --value 2>/dev/null || true)"
        log "Restarting verified systemd unit $OPT_SYSTEMD_UNIT"
        if [ "$DRY_RUN" -eq 0 ]; then
            if ! run timeout 30 systemctl restart "$OPT_SYSTEMD_UNIT"; then
                restart_failed "systemctl restart $OPT_SYSTEMD_UNIT failed"
                return 0
            fi
            if wait_for_unit "$OPT_SYSTEMD_UNIT" "$old_main"; then
                ok "systemd unit restarted and stayed active"
                RESTART_DONE=1
            else
                restart_failed "unit $OPT_SYSTEMD_UNIT did not return (and stay) active"
                return 0
            fi
        fi
        return
    fi

    local -a pids=()
    local pid
    for pid in $(matching_runserver_pids); do pids+=("$pid"); done
    if [ "${#pids[@]}" -eq 0 ]; then
        # No dev runserver: production layouts (uwsgi/gunicorn under systemd)
        # are restarted through their VERIFIED units - the same ownership rule
        # as the interactive prompt (ExecStart/WorkingDirectory/Environment
        # must reference this backend or its venv). Nothing unverified is
        # ever touched.
        local -a units=()
        local unit old_main
        while IFS= read -r unit; do
            [ -n "$unit" ] && units+=("$unit")
        done < <(list_owned_units)
        if [ "${#units[@]}" -eq 0 ]; then
            restart_failed "no verified runserver and no verifiable systemd unit for $BACKEND_DIR (pass --restart-unit <unit> next time)"
            return 0
        fi
        log "Restarting verified systemd unit(s) for $BACKEND_DIR: ${units[*]}"
        if [ "$DRY_RUN" -eq 0 ]; then
            for unit in "${units[@]}"; do
                # re-verify immediately before every restart
                if ! systemd_unit_owned "$unit"; then
                    restart_failed "unit $unit no longer verifiably belongs to $BACKEND_DIR"
                    return 0
                fi
                old_main="$(timeout 30 systemctl show "$unit" -p MainPID --value 2>/dev/null || true)"
                if ! run timeout 30 systemctl restart "$unit"; then
                    restart_failed "systemctl restart $unit failed"
                    return 0
                fi
                if ! wait_for_unit "$unit" "$old_main"; then
                    restart_failed "unit $unit did not return (and stay) active"
                    return 0
                fi
                RESTART_UNIT="${RESTART_UNIT:+$RESTART_UNIT }$unit"
            done
            ok "verified unit(s) restarted and stayed active"
        fi
        RESTART_DONE=1
        RESTART_METHOD="systemd"
        return
    fi
    runserver_argv "${pids[0]}" || die "could not read verified runserver argv"
    local -a argv=("${RUNSERVER_ARGV[@]}")
    RUNSERVER_OLD_STARTS=""
    for pid in "${pids[@]}"; do
        RUNSERVER_OLD_STARTS="$RUNSERVER_OLD_STARTS$pid:$(process_start_time "$pid") "
    done
    log "Restarting verified dev server for $BACKEND_DIR (old pids: ${pids[*]})"
    if [ "$DRY_RUN" -eq 0 ]; then
        for pid in "${pids[@]}"; do
            kill "$pid" 2>/dev/null || die "could not stop verified runserver pid $pid; refusing to continue"
        done
        local i remaining
        for i in 1 2 3 4 5; do
            remaining=""
            for pid in "${pids[@]}"; do pid_running "$pid" && remaining="$remaining $pid"; done
            [ -z "$remaining" ] && break
            sleep 1
        done
        for pid in "${pids[@]}"; do
            if pid_running "$pid"; then kill -9 "$pid" 2>/dev/null || die "could not kill old runserver pid $pid"; fi
        done
        sleep 1
        for pid in "${pids[@]}"; do
            pid_running "$pid" && die "old runserver pid $pid is still alive; refusing to start a duplicate"
        done
        local restart_log
        restart_log="$(mktemp "${TMPDIR:-/tmp}/ocs-runserver-restart.XXXXXXXX")"
        local -a setsid_cmd=(setsid)
        if setsid --help 2>&1 | grep -q -- '--fork'; then setsid_cmd=(setsid --fork); fi
        ( cd "$BACKEND_DIR" && exec 9>&- && exec "${setsid_cmd[@]}" nohup "${argv[@]}" ) >>"$restart_log" 2>&1 < /dev/null &
        disown 2>/dev/null || true
        wait_for_runserver "${pids[*]}" || die "no NEW verified runserver appeared within the bounded wait (log: $restart_log)"
        ok "dev server restarted; process health check passed with a new verified process (log: $restart_log)"
    fi
    RESTART_DONE=1
}

# --- optional bounded HTTP health check (env/file credentials only)
run_http_health_check() {
    if [ -z "${OCS_HEALTH_URL:-}" ]; then
        warn "OCS_HEALTH_URL not set; skipping the HTTP health check (process state was verified)"
        return 0
    fi
    command -v timeout >/dev/null 2>&1 || die "timeout is required for the bounded health check"
    local health_timeout="${OCS_HEALTH_TIMEOUT:-60}"
    case "$health_timeout" in
        ''|*[!0-9]*) die "OCS_HEALTH_TIMEOUT must be a positive integer" ;;
        0) die "OCS_HEALTH_TIMEOUT must be a positive integer" ;;
    esac
    local mode="authenticated"
    if [ -z "${OCS_HEALTH_TOKEN:-}" ] && [ -z "${OCS_HEALTH_TOKEN_FILE:-}" ]; then
        mode="unauthenticated"
    fi
    log "Running bounded $mode HTTP health check (total deadline ${health_timeout}s)..."
    # The Python check has its own total alarm; this outer hard timeout also
    # kills DNS/slow-drip edge cases and closes the caller's output pipe.
    if timeout "$((health_timeout + 5))" "$PY" "$INSTALLER_DIR/healthcheck.py"; then
        ok "HTTP health check passed ($mode)"
    else
        die "HTTP health check failed; recovering the pre-install state"
    fi
}

# --- post-install restart suggestion (interactive runs only) ---------------

print_manual_restart_note() {
    cat <<EOF

    ACTION REQUIRED: the app server must reload to mount the new routes.
    - dev runserver: restart it (it auto-reloads on file changes, but the
      URL table is built at startup)
    - production: restart your WSGI/ASGI workers (systemctl, supervisor...)
      or re-run this script with --restart / --restart-unit <unit>

EOF
    if [ -n "${OCS_HEALTH_URL:-}" ]; then
        warn "OCS_HEALTH_URL is set but no restart was performed; no HTTP health check was run"
    fi
    return 0
}

local_prompt_restart() {
    # Interactive runs: list every systemd unit that VERIFIABLY belongs to
    # this backend (ExecStart/WorkingDirectory/Environment reference the
    # backend or its venv - runserver and WSGI servers like uwsgi alike)
    # and ask before restarting. Anything else: manual restart note.
    local -a units=()
    local unit answer old_main
    while IFS= read -r unit; do
        [ -n "$unit" ] && units+=("$unit")
    done < <(list_owned_units)
    if [ "${#units[@]}" -eq 0 ]; then
        echo
        echo "No systemd unit could be proven to belong to $BACKEND_DIR."
        echo "Pass --restart-unit <unit> to restart a specific unit" \
             "(ownership-verified), or restart manually:"
        print_manual_restart_note
        return 0
    fi
    echo
    echo "The following systemd units verifiably belong to this backend:"
    printf '  - %s\n' "${units[@]}"
    printf 'Restart these services now so the new code is loaded? [y/N] '
    # -t: a held-open stdin (pipes, automation, CI) must never hang the
    # installer; after 60s without input the safe default (no restart) wins.
    read -t 60 -r answer || answer=""
    case "$answer" in
        y|Y|yes|YES|Yes)
            for unit in "${units[@]}"; do
                # re-verify immediately before every restart
                if ! systemd_unit_owned "$unit"; then
                    restart_failed "unit $unit no longer verifiably belongs to $BACKEND_DIR"
                    return 0
                fi
                old_main="$(timeout 30 systemctl show "$unit" -p MainPID --value 2>/dev/null || true)"
                if ! run timeout 30 systemctl restart "$unit"; then
                    restart_failed "systemctl restart $unit failed"
                    return 0
                fi
                if ! wait_for_unit "$unit" "$old_main"; then
                    restart_failed "unit $unit did not return (and stay) active"
                    return 0
                fi
                # recovery support: the exact restarted targets are recorded
                RESTART_DONE=1
                RESTART_METHOD="systemd"
                RESTART_UNIT="${RESTART_UNIT:+$RESTART_UNIT }$unit"
            done
            ok "verified unit(s) restarted: ${units[*]}"
            run_http_health_check
            ;;
        *)
            print_manual_restart_note
            ;;
    esac
    return 0
}

# ------------------------------------------------------- preflight checks ---

# Disk space: the backup must hold the sources + the previous installation +
# the DB snapshot; the targets must hold the new files.
# Disk space: the backup must hold the sources + the previous installation +
# the DB snapshot; the targets must hold the new files. Sizes and free space
# are computed with the detected Python (os.walk/os.statvfs) instead of GNU
# du -sb / df --output for portability (deployment review).
py_dir_size() {  # py_dir_size <path> -> bytes on stdout
    "$PY" - "$1" <<'EOF'
import os, sys
total = 0
for root, _dirs, files in os.walk(sys.argv[1]):
    for name in files:
        try:
            total += os.lstat(os.path.join(root, name)).st_size
        except OSError:
            pass
print(total)
EOF
}

py_free_bytes() {  # py_free_bytes <dir> -> free bytes on stdout
    "$PY" - "$1" <<'EOF'
import os, sys
st = os.statvfs(sys.argv[1])
print(st.f_bavail * st.f_frsize)
EOF
}

preflight_disk_space() {
    local need=0 avail dir
    need=$(( $(py_dir_size "$BACKEND_SRC") + $(py_dir_size "$FRONTEND_SRC") ))
    [ -d "$TARGET_EXT_DIR" ] && need=$(( need + $(py_dir_size "$TARGET_EXT_DIR") ))
    if [ -n "$FRONTEND_TARGET" ] && [ -d "$FRONTEND_TARGET" ]; then
        need=$(( need + $(py_dir_size "$FRONTEND_TARGET") ))
    fi
    # Margin for the DB snapshot and tar temporaries; snapshot.py additionally
    # checks the ACTUAL bytes written against free space while streaming.
    need=$(( need + 67108864 ))
    for dir in "${TMPDIR:-/tmp}" "$EXT_DIR"; do
        avail=$(py_free_bytes "$dir" 2>/dev/null || echo 0)
        if [ "$avail" -lt "$need" ]; then
            die "insufficient disk space on $dir: ~$need bytes needed for backup+deploy, $avail available"
        fi
    done
    if [ -n "$FRONTEND_TARGET" ]; then
        dir="$(dirname "$FRONTEND_TARGET")"
        avail=$(py_free_bytes "$dir" 2>/dev/null || echo 0)
        if [ "$avail" -lt "$need" ]; then
            die "insufficient disk space on $dir: ~$need bytes needed, $avail available"
        fi
    fi
    ok "disk space preflight: sufficient space for backup and deploy"
}

# ------------------------------------------------------- snapshot ----------

run_snapshot() {
    log "Taking the pre-install snapshot (files + WinUpdate-owned DB state)..."
    if ( cd "$BACKEND_DIR" && "$PY" "$INSTALLER_DIR/snapshot.py" \
        --backend-dir "$BACKEND_DIR" \
        --backup-dir "$BACKUP_DIR" \
        --extensions-dir "$EXT_DIR" \
        --ext-name "$EXT_NAME" \
        --section-name "$SECTION_NAME" \
        --scheduler-name "$SCHEDULER_NAME" ); then
        ok "pre-install snapshot written to $BACKUP_DIR"
    else
        echo "FAIL could not take the pre-install snapshot; nothing was modified" >&2
        exit 1
    fi
}

# ------------------------------------------------------------ recovery -----

did_backup_backend=0
did_backup_frontend=0
had_marker=0
# Post-restart failure-path state. RESTART_DONE is set by restart_app_server;
# the target identity and started PIDs are captured immediately afterwards.
RESTART_METHOD=""
RESTART_UNIT=""
STARTED_PIDS=""

# Stop the exact target this installer started before database recovery, so
# no new writer is active while schema/data is rolled back. Runserver PIDs are
# re-verified immediately before every kill.
stop_started_target() {
    [ "$RESTART_DONE" -eq 1 ] || return 0
    if [ "$RESTART_METHOD" = "systemd" ] && [ -n "$RESTART_UNIT" ]; then
        # RESTART_UNIT may hold several space-separated units (the
        # interactive prompt can restart more than one); stop them all,
        # each ownership-re-verified immediately before its stop.
        local u
        for u in $RESTART_UNIT; do
            systemd_unit_owned "$u" || return 1
            timeout 30 systemctl stop "$u" 2>/dev/null || return 1
            for _ in 1 2 3 4 5; do
                timeout 30 systemctl is-active --quiet "$u" 2>/dev/null || break
                sleep 1
            done
            timeout 30 systemctl is-active --quiet "$u" 2>/dev/null && return 1
        done
        return 0
    fi
    # runserver: stop exactly the PIDs captured after our restart, each
    # re-verified (cmdline + cwd + exe) immediately before the kill.
    local pid first=1
    for pid in $STARTED_PIDS; do
        pid_running "$pid" || continue
        runserver_owned "$pid" || { warn "pid $pid failed strict ownership revalidation; refusing to kill"; return 1; }
        if [ "$first" -eq 1 ]; then
            # Capture the verified argv for the post-recovery restart.
            printf '%s\n' "${RUNSERVER_ARGV[@]}" > "$BACKUP_DIR/restart-argv.txt" 2>/dev/null || true
            first=0
        fi
        kill "$pid" 2>/dev/null || { warn "kill of started pid $pid failed"; return 1; }
    done
    local i
    for i in 1 2 3 4 5; do
        local alive=""
        for pid in $STARTED_PIDS; do
            [ -d "/proc/$pid" ] && alive="$alive $pid"
        done
        [ -z "$alive" ] && return 0
        sleep 1
    done
    for pid in $STARTED_PIDS; do
        [ -d "/proc/$pid" ] && kill -9 "$pid" 2>/dev/null
    done
    sleep 1
    for pid in $STARTED_PIDS; do
        [ -d "/proc/$pid" ] && { warn "started pid $pid survived kill -9"; return 1; }
    done
    return 0
}

# After a successful restore, restart the same verified target and repeat the
# process + HTTP health checks. Runserver uses the captured argv and the same
# verified detachment pattern as restart_app_server.
restart_and_verify_target() {
    [ "$RESTART_DONE" -eq 1 ] || return 0
    if [ "$RESTART_METHOD" = "systemd" ] && [ -n "$RESTART_UNIT" ]; then
        # several space-separated units may have been restarted
        local u
        for u in $RESTART_UNIT; do
            systemd_unit_owned "$u" || return 1
            timeout 30 systemctl restart "$u" 2>/dev/null || return 1
            wait_for_unit "$u" || return 1
        done
    else
        [ -f "$BACKUP_DIR/restart-argv.txt" ] || { warn "no captured restart argv"; return 1; }
        local -a argv=()
        local line
        while IFS= read -r line; do
            [ -n "$line" ] && argv+=("$line")
        done < "$BACKUP_DIR/restart-argv.txt"
        [ "${#argv[@]}" -gt 0 ] || { warn "captured restart argv is empty"; return 1; }
        local restart_log
        restart_log="$(mktemp "${TMPDIR:-/tmp}/ocs-runserver-restart.XXXXXXXX")"
        local -a setsid_cmd=(setsid)
        if setsid --help 2>&1 | grep -q -- '--fork'; then setsid_cmd=(setsid --fork); fi
        ( cd "$BACKEND_DIR" && exec 9>&- && exec "${setsid_cmd[@]}" nohup "${argv[@]}" ) >>"$restart_log" 2>&1 < /dev/null &
        disown 2>/dev/null || true
        wait_for_runserver "$STARTED_PIDS" || return 1
        STARTED_PIDS="$(matching_runserver_pids | tr '\n' ' ')"
    fi
    # Repeat the HTTP health check (main-agent integrated function).
    run_http_health_check
}

recover_on_failure() {
    local rc=$?
    trap - EXIT
    if [ "$rc" -eq 0 ]; then
        exit 0
    fi
    warn "install failed (rc=$rc); starting coordinated recovery from $BACKUP_DIR"
    local db_rc=0 file_rc=0 verify_rc=0

    # The whole recovery runs with error tolerance: every step records its own
    # status instead of letting set -e abort the trap midway (review blocker 1).
    set +e

    # 0. Finding 6: if this run restarted a target, STOP THE EXACT STARTED
    #    TARGET before touching the database - new writers must not be active
    #    during schema/data rollback. If we cannot stop it, ABORT automated
    #    recovery (fail closed) rather than recover under active writers.
    if [ "$RESTART_DONE" -eq 1 ]; then
        if ! stop_started_target; then
            warn "could not stop the exact started target; ABORTING automated recovery"
            cat >&2 <<EOF

    RECOVERY ABORTED
      - the app server started by this run could not be stopped safely, so no
        automated recovery was attempted (new writers would still be active).
      - backup preserved at: $BACKUP_DIR
      - stop the application writers manually, then re-run the installer or
        recover manually from the snapshot.
EOF
            exit "$rc"
        fi
        ok "started target stopped before database recovery"
    fi

    # 1. Database recovery (only when a snapshot exists; the trap is installed
    #    after the snapshot, so a missing snapshot means we know nothing about
    #    the DB state - fail closed).
    if [ -f "$BACKUP_DIR/db-snapshot.json" ]; then
        log "Recovering database state (installer/recover.py)..."
        ( cd "$BACKEND_DIR" && "$PY" "$INSTALLER_DIR/recover.py" \
            --backend-dir "$BACKEND_DIR" \
            --backup-dir "$BACKUP_DIR" )
        db_rc=$?
        if [ "$db_rc" -ne 0 ]; then
            warn "database recovery reported problems (rc=$db_rc); see messages above"
        fi
    else
        warn "no db-snapshot.json found; database state is unknown"
        db_rc=1
    fi

    # 2. File restoration ONLY when DB recovery succeeded (review blocker 3:
    #    never activate old files after a failed DB recovery - that would run
    #    old code against an unknown schema).
    if [ "$db_rc" -eq 0 ]; then
        log "Restoring previous files..."
        # Blocker 1: only remove a target that was definitively absent before
        # this run, or restore a VERIFIED complete backup. A pre-existing
        # target without a verified backup is left untouched and reported.
        if [ "$backend_preexisting" -eq 1 ]; then
            if [ "$did_backup_backend" -eq 1 ] && [ -d "$BACKUP_DIR/backend" ]; then
                rm -rf "$TARGET_EXT_DIR"
                cp -a "$BACKUP_DIR/backend" "$TARGET_EXT_DIR"
                if verify_backup "$BACKUP_DIR/backend" "$TARGET_EXT_DIR"; then
                    ok "backend files restored and verified against the backup"
                else
                    warn "backend files restored but differ from the backup; inspect $TARGET_EXT_DIR"
                    file_rc=1
                fi
            else
                warn "pre-existing $TARGET_EXT_DIR has no verified backup; leaving it untouched"
                file_rc=1
            fi
        else
            rm -rf "$TARGET_EXT_DIR"
            if [ ! -e "$TARGET_EXT_DIR" ]; then
                ok "fresh install: deployed backend files removed"
            else
                warn "could not remove $TARGET_EXT_DIR; remove it manually"
                file_rc=1
            fi
        fi
        if [ -n "$FRONTEND_TARGET" ]; then
            if [ "$frontend_preexisting" -eq 1 ]; then
                if [ "$did_backup_frontend" -eq 1 ] && [ -d "$BACKUP_DIR/frontend" ]; then
                    rm -rf "$FRONTEND_TARGET"
                    cp -a "$BACKUP_DIR/frontend" "$FRONTEND_TARGET"
                    if verify_backup "$BACKUP_DIR/frontend" "$FRONTEND_TARGET"; then
                        ok "console files restored and verified against the backup"
                    else
                        warn "console files restored but differ from the backup; inspect $FRONTEND_TARGET"
                        file_rc=1
                    fi
                else
                    warn "pre-existing $FRONTEND_TARGET has no verified backup; leaving it untouched"
                    file_rc=1
                fi
            else
                rm -rf "$FRONTEND_TARGET"
                [ ! -e "$FRONTEND_TARGET" ] && ok "fresh install: deployed console files removed" \
                    || { warn "could not remove $FRONTEND_TARGET"; file_rc=1; }
            fi
        fi

        # 3. Should-fix 10: ALWAYS run a final verification pass after file
        #    restoration, and track its status honestly.
        if [ -f "$BACKUP_DIR/db-snapshot.json" ]; then
            log "Final verification pass (recover.py --verify-only)..."
            ( cd "$BACKEND_DIR" && "$PY" "$INSTALLER_DIR/recover.py" \
                --backend-dir "$BACKEND_DIR" \
                --backup-dir "$BACKUP_DIR" --verify-only )
            verify_rc=$?
            if [ "$verify_rc" -ne 0 ]; then
                warn "final verification failed (rc=$verify_rc)"
                db_rc=$verify_rc
            else
                ok "final verification passed"
            fi
        fi

        # 4. Finding 6: restart the same verified target and repeat the
        #    process + HTTP health checks against the RESTORED state.
        if [ "$RESTART_DONE" -eq 1 ] && [ "$db_rc" -eq 0 ] && [ "$file_rc" -eq 0 ]; then
            if restart_and_verify_target; then
                ok "restored target restarted and health checks passed"
            else
                warn "post-recovery restart/health verification failed - restart the application server manually"
            fi
        fi
    else
        warn "database recovery FAILED (rc=$db_rc); NOT restoring old files (would activate mismatched code)"
    fi

    cat >&2 <<EOF

    RECOVERY SUMMARY
      - database recovery rc=$db_rc (0 = restored and verified)
      - file restoration rc=$file_rc (0 = restored/removed and verified; skipped when db_rc!=0)
      - final verification rc=$verify_rc
      - backup preserved at: $BACKUP_DIR
EOF
    if [ "$db_rc" -ne 0 ] || [ "$file_rc" -ne 0 ]; then
        cat >&2 <<EOF
      - MANUAL RECOVERY REQUIRED: use the snapshot in $BACKUP_DIR
        (db-snapshot.json holds the pre-install rows, schema signatures and
        the prior migration target) before retrying the install.
EOF
    fi
    if [ "$RESTART_DONE" -eq 1 ] && [ "$db_rc" -ne 0 ]; then
        cat >&2 <<EOF
      - the app server was stopped before recovery; start it manually only
        after the database state is resolved.
EOF
    fi
    exit "$rc"
}

# ---------------------------------------------------------------- plan ---

log "WinUpdate extension installer for OCS Inventory NG 3.x"

[ -d "$BACKEND_SRC" ] || { echo "cannot find backend sources at $BACKEND_SRC (run from the repo root)" >&2; exit 1; }
[ -d "$FRONTEND_SRC" ] || die "frontend sources are missing; restore them or explicitly use --no-frontend"
[ -f "$INSTALLER_DIR/snapshot.py" ] || { echo "cannot find installer helpers at $INSTALLER_DIR" >&2; exit 1; }
[ -f "$INSTALLER_DIR/recover.py" ] || { echo "cannot find installer helpers at $INSTALLER_DIR" >&2; exit 1; }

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

# --- environment file: settings discovery requires the server's DB
# credentials. Source it (exported, so the Python probes inherit it) BEFORE
# any Django settings are loaded. Explicit --env-file wins; otherwise common
# locations are probed. A missing/unreadable EXPLICIT file is fatal - a
# silently missing DB env would only fail later, after writes.
ENV_FILE_OK=""
source_env_file() {  # source_env_file <path> <explicit: 0|1>
    local file="$1" explicit="$2"
    if [ ! -r "$file" ]; then
        if [ "$explicit" -eq 1 ]; then
            echo "FAIL  --env-file '$file' is not readable" >&2
            exit 1
        fi
        return 1
    fi
    set -a
    # shellcheck disable=SC1090
    . "$file"
    set +a
    ok "env file: $file (exported before settings discovery)"
    ENV_FILE_OK="$file"
    return 0
}
if [ -n "$OPT_ENV_FILE" ]; then
    source_env_file "$OPT_ENV_FILE" 1
else
    for candidate in \
        "$BACKEND_DIR/.env" \
        /usr/share/ocsinventory-backend/.env \
        /etc/ocsinventory-backend/.env \
        /usr/lib/ocsinventory-backend/.env; do
        source_env_file "$candidate" 0 && break
    done
fi

if ! find_python; then
    cat >&2 <<EOF
FAIL  no usable python interpreter found (need one that can import Django).
      Pass the venv python explicitly: ./install.sh --python /opt/venv/bin/python
      tried:
$(printf '%s\n' "$PY_TRIED" | sed 's/^/        /')
EOF
    exit 1
fi
# Resolve the command name, but NEVER readlink -f the interpreter itself: a
# venv's bin/python is commonly a symlink to the system Python, and resolving
# that final symlink would escape the venv and lose its Django/DB environment.
PY="$(command -v "$PY")" || die "could not resolve the selected python interpreter"
ok "python:  $PY ($("$PY" -c 'import django; print("Django", django.get_version())' 2>/dev/null || echo "django import failed"))"

# --- diagnostic: --probe-unit (changes nothing, exit 0 when owned) -------
if [ -n "$OPT_PROBE_UNIT" ]; then
    show="$(timeout 30 systemctl show "$OPT_PROBE_UNIT" -p ExecStart -p WorkingDirectory -p Environment --no-legend 2>/dev/null)" \
        || { echo "FAIL could not query unit $OPT_PROBE_UNIT" >&2; exit 1; }
    _exec_start="$(echo "$show" | sed -n 's/^ExecStart=//p' | head -1)"
    _work_dir="$(echo "$show" | sed -n 's/^WorkingDirectory=//p' | head -1)"
    _environment="$(echo "$show" | sed -n 's/^Environment=//p' | tr '\n' ' ')"
    _config_refs="$(_exec_config_refs "$_exec_start" 2>/dev/null)"
    _venv_root="$(dirname "$(dirname "$PY")")"
    for _src in "ExecStart:$_exec_start" "WorkingDirectory:$_work_dir" \
                "Environment:$_environment" "ConfigFile:$_config_refs"; do
        _label="${_src%%:*}"; _value="${_src#*:}"
        case "$_value" in
            *"$_venv_root"*) ok "probe: matched $_label against the backend venv ($_venv_root)"; exit 0 ;;
        esac
        case "$_value" in
            *"$BACKEND_DIR"*) ok "probe: matched $_label against the backend dir ($BACKEND_DIR)"; exit 0 ;;
        esac
    done
    echo "probe: unit $OPT_PROBE_UNIT is NOT verifiably owned by $BACKEND_DIR (no ExecStart/WorkingDirectory/Environment/config-file reference to the backend or its venv)" >&2
    exit 1
fi

export WINUPDATE_BACKEND_DIR="$BACKEND_DIR"
if [ -n "$OPT_EXTDIR" ]; then
    EXT_DIR="$OPT_EXTDIR"
else
    if ! find_extensions_dir; then
        # Deployment review: never silently fall back to backend/extensions -
        # a wrong extensions dir would snapshot/deploy against the wrong place.
        cat >&2 <<EOF
FAIL  could not read EXTENSIONS_DIR from the Django settings.
      Pass it explicitly:   ./install.sh --extensions-dir /path/to/extensions
      (the directory that contains the extension folders, e.g. .../extensions)
EOF
        exit 1
    fi
    case "$EXT_DIR" in
        "")
            echo "FAIL  Django settings returned an empty EXTENSIONS_DIR" >&2
            exit 1
            ;;
        *"
"*)
            echo "FAIL  Django settings returned a multiline EXTENSIONS_DIR - refusing to guess" >&2
            exit 1
            ;;
    esac
fi
case "$EXT_DIR" in
    /*) ;;
    *) EXT_DIR="$BACKEND_DIR/${EXT_DIR#./}" ;;
esac
[ -d "$EXT_DIR" ] || die "extensions dir '$EXT_DIR' does not exist - is this an OCS v3 server?"
EXT_DIR="$(cd "$EXT_DIR" && pwd)"
ok "extensions dir: $EXT_DIR"

# Serialize installers without creating a lock file in the OCS installation.
command -v flock >/dev/null 2>&1 || die "flock is required to prevent concurrent installers"
exec 9<"$EXT_DIR"
flock -n 9 || die "another WinUpdate installer is already running"

TARGET_EXT_DIR="$EXT_DIR/$EXT_NAME"
[ -w "$EXT_DIR" ] || die "no write permission in $EXT_DIR (run as the OCS user or root)"

# preflight: the interpreter must have a working DB connection. This catches
# "right python, missing environment" (settings load fine without the DB env
# but every manage.py DB command would explode mid-install).
if ! ( cd "$BACKEND_DIR" && "$PY" - <<'PREFLIGHT' >/dev/null 2>&1
import os
os.environ.setdefault("DJANGO_SETTINGS_MODULE", "ocsinventory_backend.settings")
from django.conf import settings
settings.LOGGING_CONFIG = None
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

# --------------------------------- writer fencing for upgrades -------------
# Migration 0003's backfill/unique-constraint creation is deterministic only
# for quiescent extension writers: old and new application workers must not
# write concurrently during the upgrade. Detect an operational prior
# installation (marker, registry row, migration history, data tables) and
# require an explicit administrator attestation before any schema migration
# runs. Fresh installs have no extension writers and need no attestation.
# The installer never stops processes itself.
UPGRADE_DETECTED=0
PRIOR_REASONS=""
if [ -f "$INSTALLER_DIR/prior_state.py" ]; then
    prior_rc=0
    prior_out="$( cd "$BACKEND_DIR" && "$PY" "$INSTALLER_DIR/prior_state.py" \
        --backend-dir "$BACKEND_DIR" --extensions-dir "$EXT_DIR" --ext-name "$EXT_NAME" 2>&1 )" || prior_rc=$?
    PRIOR_REASONS="$prior_out"
    case "$prior_rc" in
        0) UPGRADE_DETECTED=0 ;;
        3) UPGRADE_DETECTED=1 ;;
        5)
            # Review blocker 4: the core manifest sync would create/update
            # OTHER extensions' registry rows during our run. Refuse before
            # anything is modified; the administrator must let the other
            # extension's state settle (or register it) first.
            cat >&2 <<EOF
FAIL  refusing to install: the core manifest sync would change OTHER
extensions' registry rows during this run:
$(echo "$prior_out" | sed 's/^/      /')
      Nothing was modified. Re-run after the other extension's deployed
      files and registry row are consistent (or after it is registered).
EOF
            exit 1
            ;;
        6)
            # Review blocker 3: non-transactional DDL backend (e.g. MySQL)
            # with prior state - a failed migration could leave the schema
            # changed under unchanged migration names. Upgrades refused.
            cat >&2 <<EOF
FAIL  refusing to upgrade: $(echo "$prior_out" | head -1)
      Supported boundary: upgrades require a backend with transactional
      DDL (PostgreSQL, SQLite). Fresh installs remain allowed.
      Nothing was modified.
EOF
            exit 1
            ;;
        *)
            echo "FAIL could not determine whether a prior WinUpdate installation exists:" >&2
            echo "$prior_out" >&2
            echo "      refusing to run without knowing whether writer fencing is needed" >&2
            exit 1
            ;;
    esac
else
    echo "FAIL installer helper prior_state.py is missing" >&2
    exit 1
fi

if [ "$UPGRADE_DETECTED" -eq 1 ]; then
    if [ "$MAINTENANCE_CONFIRMED" -ne 1 ] && [ "$DRY_RUN" -eq 0 ]; then
        cat >&2 <<EOF
FAIL  upgrading an EXISTING WinUpdate installation requires writer fencing:
      the schema migrations (report-identity backfill + unique constraint) are
      only deterministic when no application worker writes extension data
      concurrently. Stop the application writers for the maintenance window,
      then re-run with an explicit attestation:
          ./install.sh --maintenance-confirmed ...
      or: OCS_MAINTENANCE_CONFIRMED=1 ./install.sh ...
      Prior state detected: $(echo "$PRIOR_REASONS" | tr '\n' '; ')
      Nothing was modified. Fresh installs need no attestation.
EOF
        exit 1
    fi
    if [ "$MAINTENANCE_CONFIRMED" -eq 1 ]; then
        ok "maintenance attestation recorded (writers attested stopped)"
        # Warn loudly when verified backend processes for THIS backend are
        # still active - the attestation is the explicit override, but the
        # administrator should know what is still running. Nothing is stopped.
        active_pids="$(matching_runserver_pids | tr '\n' ' ')"
        if [ -n "$active_pids" ]; then
            warn "active verified backend process(es) for $BACKEND_DIR still running (pids: $active_pids)"
            warn "proceeding only on your maintenance attestation - confirm these writers are stopped"
        fi
        if [ -n "$OPT_SYSTEMD_UNIT" ] && systemctl is-active --quiet "$OPT_SYSTEMD_UNIT" 2>/dev/null; then
            warn "systemd unit $OPT_SYSTEMD_UNIT is still active - confirm it is stopped for the maintenance window"
        fi
    fi
fi

FRONTEND_TARGET=""
if [ "$SKIP_FRONTEND" -eq 0 ]; then
    if find_console; then
        ok "console: $CONSOLE_DIR (extensions at $CONSOLE_EXT_DIR)"
        FRONTEND_TARGET="$CONSOLE_EXT_DIR/$EXT_NAME"
        [ -w "$CONSOLE_EXT_DIR" ] || die "no write permission in $CONSOLE_EXT_DIR"
    else
        die "console not found; pass --console or explicitly use --no-frontend"
    fi
fi

preflight_disk_space

echo
log "Plan:"
if [ "$UPGRADE_DETECTED" -eq 1 ]; then
    echo "    ! upgrade detected: prior WinUpdate state exists ($(echo "$PRIOR_REASONS" | tr '\n' '; '))"
    if [ "$MAINTENANCE_CONFIRMED" -eq 1 ]; then
        echo "    ! writer fencing: maintenance attestation GIVEN (writers attested stopped)"
    else
        echo "    ! writer fencing: maintenance attestation NOT given"
        if [ "$DRY_RUN" -eq 1 ]; then
            echo "    ! a real run would REFUSE here until --maintenance-confirmed (or OCS_MAINTENANCE_CONFIRMED=1) is given"
        fi
    fi
else
    echo "    - fresh install: no prior WinUpdate state (no writer-fencing attestation needed)"
fi
echo "    1. take a pre-install snapshot (files + WinUpdate-owned DB state) into a private temp dir"
echo "    2. copy backend app -> $TARGET_EXT_DIR"
[ -n "$FRONTEND_TARGET" ] && echo "    3. copy console module -> $FRONTEND_TARGET"
echo "    4. manage.py extensions install $EXT_NAME --noinput --enable   (registers + migrates)"
echo "    5. manage.py winupdate_setup                                    (template section)"
if [ "$RESTART" -eq 1 ]; then
    echo "    6. restart the verified app server + bounded process health check"
    [ -n "${OCS_HEALTH_URL:-}" ] && echo "    7. bounded HTTP health check (OCS_HEALTH_URL; token required unless explicitly opted out)"
else
    echo "    6. (no restart requested; the app server must be reloaded manually)"
fi
echo "    on any failure: coordinated recovery (migrations reversed to the prior target,"
echo "    snapshotted rows/data restored, previous files put back, result verified)"
echo
[ "$DRY_RUN" -eq 1 ] && { log "dry-run: no changes made"; exit 0; }

BACKUP_DIR="$(mktemp -d "${TMPDIR:-/tmp}/winupdate-install-backup.XXXXXXXX")"
chmod 700 "$BACKUP_DIR"
run_snapshot

# Deployment review blocker 1: track PREEXISTENCE independently of backup
# success ([-e] also catches symlinks via -L) BEFORE the trap is installed,
# so the recovery trap never references unset variables. Recovery may only
# remove a target that was definitively absent before, or restore a VERIFIED
# complete backup; a pre-existing target with an incomplete/failed backup is
# left untouched and reported.
backend_preexisting=0
if [ -e "$TARGET_EXT_DIR" ] || [ -L "$TARGET_EXT_DIR" ]; then
    backend_preexisting=1
fi
frontend_preexisting=0
if [ -n "$FRONTEND_TARGET" ]; then
    if [ -e "$FRONTEND_TARGET" ] || [ -L "$FRONTEND_TARGET" ]; then
        frontend_preexisting=1
    fi
fi

# Verified backup: copy, then compare; only a verified copy counts.
verify_backup() {  # verify_backup <backup-dir> <source-dir>
    [ -d "$1" ] || return 1
    diff -r "$1" "$2" >/dev/null 2>&1
}

trap recover_on_failure EXIT

# ---------------------------------------------------------------- steps ---

# 1+2. backend deploy with backup
had_marker=0
[ -f "$TARGET_EXT_DIR/.installed" ] && had_marker=1
if [ "$backend_preexisting" -eq 1 ]; then
    log "Backing up existing backend extension..."
    if cp -a "$TARGET_EXT_DIR" "$BACKUP_DIR/backend" 2>/dev/null \
        && verify_backup "$BACKUP_DIR/backend" "$TARGET_EXT_DIR"; then
        did_backup_backend=1
        ok "backend backup verified complete"
    else
        # Never remove a pre-existing target whose backup is incomplete.
        die "backup of the pre-existing $TARGET_EXT_DIR failed or is incomplete; leaving the original untouched"
    fi
    rm -rf "$TARGET_EXT_DIR"
fi
run mkdir -p "$TARGET_EXT_DIR"
log "Deploying backend app..."
( cd "$BACKEND_SRC" && tar cf - --exclude='__pycache__' --exclude='*.pyc' --exclude='*.pyo' . ) | ( cd "$TARGET_EXT_DIR" && tar xf - )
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

# 3. frontend deploy with backup.
# Release hygiene: deploy ONLY the runtime whitelist - plugin.js, components/,
# lib/, locales/ (extend FRONTEND_RUNTIME_ITEMS for future runtime assets).
# Repo-only files (tests/, package.json, docs) must NEVER reach the console
# public/extensions directory.
FRONTEND_RUNTIME_ITEMS="plugin.js components lib locales"
if [ -n "$FRONTEND_TARGET" ]; then
    if [ "$frontend_preexisting" -eq 1 ]; then
        log "Backing up existing console module..."
        if cp -a "$FRONTEND_TARGET" "$BACKUP_DIR/frontend" 2>/dev/null \
            && verify_backup "$BACKUP_DIR/frontend" "$FRONTEND_TARGET"; then
            did_backup_frontend=1
            ok "console backup verified complete"
        else
            die "backup of the pre-existing $FRONTEND_TARGET failed or is incomplete; leaving the original untouched"
        fi
        rm -rf "$FRONTEND_TARGET"
    fi
    run mkdir -p "$FRONTEND_TARGET"
    log "Deploying console module (runtime whitelist: $FRONTEND_RUNTIME_ITEMS)..."
    frontend_items=()
    for item in $FRONTEND_RUNTIME_ITEMS; do
        [ -e "$FRONTEND_SRC/$item" ] && frontend_items+=("$item")
    done
    [ "${#frontend_items[@]}" -gt 0 ] || die "no runtime frontend items found in $FRONTEND_SRC"
    ( cd "$FRONTEND_SRC" && tar cf - "${frontend_items[@]}" ) | ( cd "$FRONTEND_TARGET" && tar xf - )
    ok "console module deployed to $FRONTEND_TARGET (runtime items only)"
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

# 6. optional restart with bounded process health, then optional HTTP health
if [ "$RESTART" -eq 1 ]; then
    # Explicit systemd units take precedence. Both unit and runserver targets
    # are ownership-checked, every kill is fatal on failure, and a genuinely
    # new process must pass bounded health checks before deployment continues.
    restart_app_server
    # Record the exact started target so recovery can stop it before rolling
    # back schema/data while new writers would otherwise still be active.
    RESTART_METHOD="runserver"
    [ -n "$OPT_SYSTEMD_UNIT" ] && RESTART_METHOD="systemd"
    RESTART_UNIT="$OPT_SYSTEMD_UNIT"
    STARTED_PIDS="$(matching_runserver_pids | tr '\n' ' ')"
    run_http_health_check
else
    # No explicit restart: offer a verified restart on interactive runs.
    # Unattended runs (--yes or non-tty stdin) NEVER restart anything the
    # operator did not explicitly request.
    if [ "$YES_FLAG" -eq 1 ] || [ ! -t 0 ]; then
        print_manual_restart_note
    else
        local_prompt_restart
    fi
fi

# --------------------------------------------------------------- verify ---
# Deployment review should-fix 16: verify the REAL enabled state through
# Django (registry row enabled=True), the .installed marker, and that the
# applied migration target matches the deployed code's leaf migration -
# instead of grepping a formatted table whose "yes" column is ambiguous.
log "Verifying..."
if ! ( cd "$BACKEND_DIR" && "$PY" - "$BACKEND_DIR" "$TARGET_EXT_DIR" "$EXT_NAME" <<'VERIFY'
import os, sys
backend_dir, target_dir, ext_name = sys.argv[1], sys.argv[2], sys.argv[3]
sys.path.insert(0, backend_dir)
os.chdir(backend_dir)
os.environ.setdefault("DJANGO_SETTINGS_MODULE", "ocsinventory_backend.settings")
os.environ["PYTHONDONTWRITEBYTECODE"] = "1"
from django.conf import settings as dj_settings
dj_settings.LOGGING_CONFIG = None
import django
django.setup()
from django.db import connection
from django.db.migrations.recorder import MigrationRecorder

problems = []
model = None
try:
    from django.apps import apps
    model = apps.get_model("extension", "Extension")
except LookupError:
    problems.append("extension.Extension model unavailable")
if model is not None:
    row = model.objects.filter(django_app=ext_name).first()
    if row is None:
        problems.append("no registry row for %s" % ext_name)
    elif not row.enabled:
        problems.append("registry row for %s is NOT enabled" % ext_name)
if not os.path.isfile(os.path.join(target_dir, ".installed")):
    problems.append(".installed marker missing in %s" % target_dir)
# Applied migration target must equal the deployed code's leaf migration.
mig_dir = os.path.join(target_dir, "migrations")
deployed = sorted(
    f[:-3] for f in os.listdir(mig_dir)
    if f.endswith(".py") and f != "__init__.py"
) if os.path.isdir(mig_dir) else []
with connection.cursor() as cursor:
    cursor.execute(
        "SELECT name FROM %s WHERE app = %%s ORDER BY id" % connection.ops.quote_name(
            MigrationRecorder.Migration._meta.db_table),
        [ext_name],
    )
    applied = [r[0] for r in cursor.fetchall()]
if deployed and applied != deployed:
    problems.append(
        "applied migrations %s do not match deployed code %s" % (applied, deployed)
    )

# Route smoke check: every named URL of this extension must be reversible.
# reverse(name) alone can NEVER resolve detail routes (they need a pk), so a
# bare reverse must not be the only attempt - that false-failed healthy
# installs before. Fallback chain per route name:
#   bare reverse -> reverse(kwargs={"pk": 1}) -> reverse(args=[1])
from django.urls import NoReverseMatch, get_resolver, reverse

def _iter_names(resolver):
    for pattern in resolver.url_patterns:
        name = getattr(pattern, "name", None)
        if name:
            yield name
        nested = getattr(pattern, "url_patterns", None)
        if nested:
            try:
                yield from _iter_names(pattern)
            except (ImportError, AttributeError):
                pass

try:
    all_names = [n for n in _iter_names(get_resolver()) if ext_name in n or "winupd" in n]
except Exception as exc:  # pragma: no cover - defensive: never crash verify
    all_names = []
    problems.append("route smoke check could not enumerate URL names: %s" % exc)
if len(set(all_names)) < 2:
    problems.append(
        "route smoke check found %d extension route name(s) - expected the "
        "list and detail routes of machines/items" % len(set(all_names))
    )
for name in sorted(set(all_names)):
    resolved = False
    for attempt in ("bare", "kwargs", "args"):
        try:
            if attempt == "bare":
                reverse(name)
            elif attempt == "kwargs":
                reverse(name, kwargs={"pk": 1})
            else:
                reverse(name, args=[1])
            resolved = True
            break
        except NoReverseMatch:
            continue
        except Exception:
            break
    if not resolved:
        problems.append("route '%s' does not reverse (bare, pk kwarg or pk arg)" % name)
if problems:
    for p in problems:
        print("VERIFY-FAIL: %s" % p)
    sys.exit(1)
print("VERIFY-OK: registry enabled, marker present, migrations match deployed code")
VERIFY
); then
    die "post-install verification failed (see VERIFY-FAIL lines above)"
fi
ok "verified: registry enabled + marker present + migrations match deployed code"

echo
if [ "$RESTART_FAILED" -eq 1 ]; then
    warn "ACTION REQUIRED: the app server was NOT (verifiably) reloaded - the new"
    warn "routes (including the actions API) only appear after a manual restart."
else
    ok "WinUpdate installation steps completed; verify runtime health before production use."
fi
echo "    Windows agents report on their next inventory cycle."
if [ -n "$FRONTEND_TARGET" ]; then
    echo "    Console: menu entry 'Windows Update' (reload the console page)."
fi
if [ "$RESTART" -eq 1 ] && [ -z "${OCS_HEALTH_URL:-}" ]; then
    warn "process/systemd state was verified, but no authenticated HTTP health check was performed (set OCS_HEALTH_URL to enable it)"
fi
# Deployment review should-fix 15: retain the backup whenever this was an
# upgrade OR either file backup exists - an orphan/frontend-only upgrade must
# not delete the only DB snapshot.
if [ "$UPGRADE_DETECTED" -eq 1 ] || [ "$did_backup_backend" -eq 1 ] || [ "$did_backup_frontend" -eq 1 ]; then
    echo "    Backup of the previous version + pre-install snapshot: $BACKUP_DIR (kept)"
    trap - EXIT
    exit 0
fi
trap - EXIT
rm -rf "$BACKUP_DIR"
exit 0
