#!/usr/bin/env bash
#
# run_self_tests.sh — self-tests for the WinUpdate installer (install.sh +
# installer/**). Two families of tests:
#
#   T1  fake-layout tests: argument parsing and explicit-target validation
#       against temporary fake directories (no Django needed).
#   T2  healthcheck tests: installer/healthcheck.py against local stub HTTP
#       servers - bounded retries, auth via env/file, no secret in argv/logs.
#   T3  isolated-testbed tests: a throwaway copy of an OCS v3 backend with a
#       SQLite database (never the shared rig) where the real install
#       lifecycle runs: dry-run, fresh install, upgrade failure with
#       coordinated recovery, fresh failure with coordinated recovery
#       (including the path where core removed the .installed marker),
#       flock serialization and snapshot/recover no-op behavior.
#
# Usage: installer/tests/run_self_tests.sh [--keep]
#
# Environment:
#   OCS_TESTBED_BACKEND_SRC  OCS backend code to copy into the testbeds
#                            (default: /home/felix/ocs-test/rootfs/opt/ocs-backend)
#   OCS_TESTBED_PYTHON       python interpreter (default: python3)
#   OCS_TESTBED_PYTHONPATH   PYTHONPATH providing Django & deps
#                            (default: the rig venv site-packages when present)
#
# Exit code: 0 when no test failed (skips are reported separately).

set -uo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
INSTALL_SH="$REPO_ROOT/install.sh"
INSTALLER_DIR="$REPO_ROOT/installer"
KEEP=0
[ "${1:-}" = "--keep" ] && KEEP=1

# Migration numbering of the extension under test is discovered dynamically:
# the backend ownership may add migrations at any time, and the sabotage
# migrations used below must extend the current leaf (two leaf nodes in one
# app make Django refuse to migrate at all).
MIG_DIR="$REPO_ROOT/winupdate/backend/winupdate/migrations"
MIG_COUNT="$(ls "$MIG_DIR"/*.py 2>/dev/null | grep -v '__init__' | wc -l | tr -d ' ')"
LEAF_MIG="$(ls "$MIG_DIR"/*.py 2>/dev/null | grep -v '__init__' | sort | tail -1 | xargs -r -n1 basename | sed 's/\.py$//')"
LEAF_NUM="${LEAF_MIG%%_*}"
NEXT_NUM="$(printf '%04d' $(( 10#$LEAF_NUM + 1 )))"
SAB_MIG_SETUP="${NEXT_NUM}_sabotage_column"
SAB_MIG_BOOM="${NEXT_NUM}_sabotage_boom"
echo "extension migrations: count=$MIG_COUNT leaf=$LEAF_MIG sabotage=$SAB_MIG_SETUP/$SAB_MIG_BOOM"

OCS_TESTBED_BACKEND_SRC="${OCS_TESTBED_BACKEND_SRC:-/home/felix/ocs-test/rootfs/opt/ocs-backend}"
OCS_TESTBED_PYTHON="${OCS_TESTBED_PYTHON:-python3}"
if [ -z "${OCS_TESTBED_PYTHONPATH:-}" ] && [ -d /home/felix/ocs-test/rootfs/opt/venv/lib/python3.13/site-packages ]; then
    OCS_TESTBED_PYTHONPATH="/home/felix/ocs-test/rootfs/opt/venv/lib/python3.13/site-packages"
fi
OCS_TESTBED_PYTHONPATH="${OCS_TESTBED_PYTHONPATH:-}"

PASS=0; FAIL=0; SKIP=0
ok()   { echo "PASS: $*"; PASS=$((PASS + 1)); }
bad()  { echo "FAIL: $*"; FAIL=$((FAIL + 1)); }
skip() { echo "SKIP: $*"; SKIP=$((SKIP + 1)); }

# check_rc <expected-rc> <description> <command...>
check_rc() {
    local want="$1" desc="$2"; shift 2
    local rc=0
    "$@" >/dev/null 2>&1 || rc=$?
    if [ "$rc" -eq "$want" ]; then ok "$desc"; else bad "$desc (want rc=$want, got rc=$rc)"; fi
}

# check_true <description> <command...>
check_true() {
    local desc="$1"; shift
    if "$@" >/dev/null 2>&1; then ok "$desc"; else bad "$desc"; fi
}

WORK="$(mktemp -d "${TMPDIR:-/tmp}/winupdate-installer-tests.XXXXXXXX")"
chmod 700 "$WORK"
cleanup() {
    # stop any dev servers started by T4 (they are setsid-detached); only
    # ever kill processes whose working directory is inside our work dir
    local p
    for p in $(pgrep -f "manage.py runserver" 2>/dev/null || true); do
        case "$(readlink -f "/proc/$p/cwd" 2>/dev/null)" in
            "$WORK"/*) kill "$p" 2>/dev/null || true ;;
        esac
    done
    [ "$KEEP" -eq 1 ] && { echo "work dir kept: $WORK"; return; }
    rm -rf "$WORK"
}
trap cleanup EXIT
echo "work dir: $WORK"

# ===========================================================================
# T1 — fake-layout tests (no Django required)
# ===========================================================================
echo "--- T1: fake-layout / argument validation"

check_rc 1 "T1.1 unknown option is rejected with usage" \
    timeout 60 bash "$INSTALL_SH" --bogus-option
check_rc 1 "T1.2 --backend without manage.py is rejected" \
    timeout 60 bash "$INSTALL_SH" --backend "$WORK/does-not-exist"
mkdir -p "$WORK/fake-backend"
check_rc 1 "T1.3 --backend dir without manage.py is rejected" \
    timeout 60 bash "$INSTALL_SH" --backend "$WORK/fake-backend"
check_rc 1 "T1.4 --help prints usage and exits 1" \
    timeout 60 bash "$INSTALL_SH" --help
help_out="$(timeout 60 bash "$INSTALL_SH" --help 2>&1)"
echo "$help_out" | grep -q -- "--systemd-unit" \
    && ok "T1.5 usage documents --systemd-unit" || bad "T1.5 usage documents --systemd-unit"
echo "$help_out" | grep -q "OCS_HEALTH_URL" \
    && ok "T1.6 usage documents the health-check env vars" || bad "T1.6 usage documents the health-check env vars"
echo "$help_out" | grep -q -- "--restart-unit" \
    && ok "T1.7 usage documents --restart-unit" || bad "T1.7 usage documents --restart-unit"
echo "$help_out" | grep -q -- "--yes" \
    && ok "T1.8 usage documents --yes" || bad "T1.8 usage documents --yes"
echo "$help_out" | grep -q -- "--probe-unit" \
    && ok "T1.9 usage documents --probe-unit" || bad "T1.9 usage documents --probe-unit"

# ===========================================================================
# T5 — fake-layout writer-fencing attestation tests. Minimal fake OCS
# backend (stub manage.py + tiny Django settings module, SQLite) so the
# installer's detection/preflight/probe path runs without any real OCS code.
# ===========================================================================
echo "--- T5: fake-layout upgrade refusal / attestation"
if ! ( PYTHONPATH="$OCS_TESTBED_PYTHONPATH" "$OCS_TESTBED_PYTHON" -c 'import django' ) >/dev/null 2>&1; then
    skip "T5 (python cannot import django; set OCS_TESTBED_PYTHONPATH)"
else
    FAKE="$WORK/fake-ocs"
    mkdir -p "$FAKE/backend/ocsinventory_backend" "$FAKE/ext/winupdate"
    printf '#!/usr/bin/env bash\nexit 0\n' > "$FAKE/backend/manage.py"
    chmod +x "$FAKE/backend/manage.py"
    touch "$FAKE/backend/ocsinventory_backend/__init__.py"
    cat > "$FAKE/backend/ocsinventory_backend/settings.py" <<EOF
SECRET_KEY = "fake-layout"
DATABASES = {"default": {"ENGINE": "django.db.backends.sqlite3", "NAME": "$FAKE/backend/fake.db"}}
INSTALLED_APPS = ["django.contrib.contenttypes", "django.contrib.auth"]
USE_TZ = True
EOF
    FAKE_PY="$(command -v "$OCS_TESTBED_PYTHON")"
    run_fake() {  # run_fake [installer args...] - every call bounded by timeout
        ( cd "$FAKE/backend" && PYTHONPATH="$OCS_TESTBED_PYTHONPATH" \
          timeout 60 bash "$INSTALL_SH" --backend "$FAKE/backend" \
            --extensions-dir "$FAKE/ext" --python "$FAKE_PY" --no-frontend "$@" 2>&1 )
    }
    # like run_fake but WITHOUT --no-frontend, so console detection runs
    # (dry-run only: nothing is ever deployed)
    run_fake_fe() {
        ( cd "$FAKE/backend" && PYTHONPATH="$OCS_TESTBED_PYTHONPATH" \
          timeout 60 bash "$INSTALL_SH" --backend "$FAKE/backend" \
            --extensions-dir "$FAKE/ext" --python "$FAKE_PY" "$@" 2>&1 )
    }
    # fresh layout: no marker, empty database
    out="$(run_fake --dry-run)"; rc=$?
    if [ "$rc" -eq 0 ] && echo "$out" | grep -q "fresh install: no prior WinUpdate state"; then
        ok "T5.1 fresh fake layout needs no attestation"
    else
        bad "T5.1 fresh fake layout needs no attestation (rc=$rc: $(echo "$out" | tail -3))"
    fi
    # upgrade layout: .installed marker present
    touch "$FAKE/ext/winupdate/.installed"
    out="$(run_fake)"; rc=$?
    if [ "$rc" -eq 1 ] && echo "$out" | grep -q -- "--maintenance-confirmed"; then
        ok "T5.2 upgrade without attestation is refused with a clear message"
    else
        bad "T5.2 upgrade without attestation is refused with a clear message (rc=$rc)"
    fi
    [ ! -e "$FAKE/ext/winupdate/extension.json" ] \
        && ok "T5.3 refusal happened before any deployment" || bad "T5.3 refusal happened before any deployment"
    out="$(run_fake --dry-run)"; rc=$?
    if [ "$rc" -eq 0 ] && echo "$out" | grep -q "would REFUSE"; then
        ok "T5.4 dry-run shows the fencing requirement"
    else
        bad "T5.4 dry-run shows the fencing requirement (rc=$rc)"
    fi
    out="$(run_fake --maintenance-confirmed --dry-run)"; rc=$?
    if [ "$rc" -eq 0 ] && echo "$out" | grep -q "attestation GIVEN"; then
        ok "T5.5 --maintenance-confirmed flag is accepted"
    else
        bad "T5.5 --maintenance-confirmed flag is accepted (rc=$rc)"
    fi
    out="$(OCS_MAINTENANCE_CONFIRMED=1 run_fake --dry-run)"; rc=$?
    if [ "$rc" -eq 0 ] && echo "$out" | grep -q "attestation GIVEN"; then
        ok "T5.6 OCS_MAINTENANCE_CONFIRMED env equivalent works"
    else
        bad "T5.6 OCS_MAINTENANCE_CONFIRMED env equivalent works (rc=$rc)"
    fi
    # A venv interpreter is commonly a symlink chain to the system Python.
    # The installer must preserve that path, not readlink -f it into the system
    # installation and silently lose the venv's packages/environment.
    mkdir -p "$FAKE/venv/bin"
    # pyvenv.cfg: every real virtualenv has it; unit ownership requires it
    # to distinguish a venv from a system interpreter (see T3.44)
    printf 'home = /usr/bin\n' > "$FAKE/venv/pyvenv.cfg"
    ln -s "$FAKE_PY" "$FAKE/venv/bin/python3"
    ln -s python3 "$FAKE/venv/bin/python"
    FAKE_VENV_PY="$FAKE/venv/bin/python"
    out="$(run_fake --dry-run --python "$FAKE_VENV_PY")"; rc=$?
    if [ "$rc" -eq 0 ] && echo "$out" | grep -Fq "python:  $FAKE_VENV_PY"; then
        ok "T5.7 symlinked venv python keeps its venv path"
    else
        bad "T5.7 symlinked venv python keeps its venv path (rc=$rc: $(echo "$out" | tail -3))"
    fi

    # T5.8: an explicit --env-file that does not exist is a clear fatal error
    out="$(run_fake --dry-run --env-file "$WORK/does-not-exist.env")"; rc=$?
    if [ "$rc" -eq 1 ] && echo "$out" | grep -q -- "--env-file '$WORK/does-not-exist.env' is not readable"; then
        ok "T5.8 explicit --env-file is required to be readable"
    else
        bad "T5.8 explicit --env-file is required to be readable (rc=$rc)"
    fi

    # T5.9: a backend-side .env is auto-probed and sourced (exported) before
    # settings discovery
    printf 'WINUPDATE_ENV_PROBE=from-env-file\n' > "$FAKE/backend/.env"
    out="$(run_fake --dry-run)"; rc=$?
    if [ "$rc" -eq 0 ] && echo "$out" | grep -q "env file: $FAKE/backend/.env"; then
        ok "T5.9 backend .env is auto-probed and sourced"
    else
        bad "T5.9 backend .env is auto-probed and sourced (rc=$rc: $(echo "$out" | tail -3))"
    fi
    rm -f "$FAKE/backend/.env"

    # T5.10: built-SPA console layout - extensions/ directly (no public/)
    mkdir -p "$FAKE/console/extensions"
    out="$(run_fake_fe --dry-run --console "$FAKE/console")"; rc=$?
    if [ "$rc" -eq 0 ] && echo "$out" | grep -q "extensions at $FAKE/console/extensions"; then
        ok "T5.10 built-SPA console layout (extensions/ without public/) is detected"
    else
        bad "T5.10 built-SPA console layout detected (rc=$rc: $(echo "$out" | tail -3))"
    fi

    # T5.11: --console accepts the extensions folder itself
    out="$(run_fake_fe --dry-run --console "$FAKE/console/extensions")"; rc=$?
    if [ "$rc" -eq 0 ] && echo "$out" | grep -q "extensions at $FAKE/console/extensions"; then
        ok "T5.11 --console accepts the extensions folder itself"
    else
        bad "T5.11 --console accepts the extensions folder itself (rc=$rc: $(echo "$out" | tail -3))"
    fi

    # T5.17/T5.18: the BACKEND dir has an extensions/ folder too (the Django
    # apps) - it must never be mistaken for the console.
    mkdir -p "$FAKE/backend/extensions"
    out="$(run_fake_fe --dry-run)"; rc=$?
    if [ "$rc" -eq 0 ] && echo "$out" | grep -q "extensions at $FAKE/console/extensions"; then
        ok "T5.17 the backend dir is never auto-detected as the console"
    else
        bad "T5.17 the backend dir is never auto-detected as the console (rc=$rc: $(echo "$out" | tail -3))"
    fi
    mv "$FAKE/console/extensions" "$FAKE/console/extensions.bak"
    out="$(run_fake_fe --dry-run)"; rc=$?
    if [ "$rc" -ne 0 ] && echo "$out" | grep -q "console not found"; then
        ok "T5.18 no console candidate left -> clear failure, never the backend"
    else
        bad "T5.18 no console candidate left -> clear failure (rc=$rc: $(echo "$out" | tail -3))"
    fi
    mv "$FAKE/console/extensions.bak" "$FAKE/console/extensions"

    # T5.14-16: uwsgi-style ownership - the backend/venv reference lives in
    # a config file (--ini), not in the unit properties themselves
    eval "$(sed -n '/^_exec_config_refs()/,/^}/p' "$INSTALL_SH"; \
            sed -n '/^unit_owned_by_refs()/,/^}/p' "$INSTALL_SH")"
    BACKEND_DIR="$FAKE/backend"; PY="$FAKE_VENV_PY"
    mkdir -p "$FAKE/uwsgi" "$FAKE/emperor"
    printf 'chdir = %s\nwsgi-file = %s/ocsinventory_backend/wsgi.py\n' \
        "$FAKE/backend" "$FAKE/backend" > "$FAKE/uwsgi/ocs.ini"
    refs="$(_exec_config_refs "/usr/bin/uwsgi --ini $FAKE/uwsgi/ocs.ini")"
    if unit_owned_by_refs "uwsgi $refs"; then
        ok "T5.14 uwsgi --ini with backend chdir is detected as owned"
    else
        bad "T5.14 uwsgi --ini with backend chdir is detected as owned"
    fi
    printf 'virtualenv = %s\n' "$FAKE/venv" > "$FAKE/emperor/ocs.ini"
    refs="$(_exec_config_refs "/usr/bin/uwsgi --emperor $FAKE/emperor")"
    if unit_owned_by_refs "uwsgi $refs"; then
        ok "T5.15 uwsgi emperor directory with venv ini is detected as owned"
    else
        bad "T5.15 uwsgi emperor directory with venv ini is detected as owned"
    fi
    mkdir -p "$FAKE/other"; printf 'socket = /tmp/x.sock\n' > "$FAKE/other/x.ini"
    refs="$(_exec_config_refs "/usr/bin/uwsgi --ini $FAKE/other/x.ini")"
    if unit_owned_by_refs "uwsgi $refs"; then
        bad "T5.16 a config referencing neither backend nor venv is NOT owned"
    else
        ok "T5.16 a config referencing neither backend nor venv is NOT owned"
    fi

    # T5.13: the --yes flag is accepted (unattended run)
    out="$(run_fake --dry-run --yes)"; rc=$?
    if [ "$rc" -eq 0 ]; then
        ok "T5.13 --yes is accepted for unattended runs"
    else
        bad "T5.13 --yes is accepted for unattended runs (rc=$rc)"
    fi

    # T5.12: a python discovery failure lists every candidate tried
    out="$(run_fake --dry-run --python "$WORK/not-a-python")"; rc=$?
    if [ "$rc" -eq 1 ] && echo "$out" | grep -q "tried:" \
        && echo "$out" | grep -q "explicit --python $WORK/not-a-python"; then
        ok "T5.12 python discovery failure lists the candidates tried"
    else
        bad "T5.12 python discovery failure lists the candidates tried (rc=$rc)"
    fi
fi

# ===========================================================================
# T2 — healthcheck tests (stdlib python only)
# ===========================================================================
echo "--- T2: bounded authenticated health checks"

HEALTH_PY="$OCS_TESTBED_PYTHON"
SECRET="s3cr3t-installer-test-token"

free_port() {
    "$HEALTH_PY" - <<'EOF'
import socket
s = socket.socket()
s.bind(("127.0.0.1", 0))
print(s.getsockname()[1])
s.close()
EOF
}

start_stub() {  # start_stub <port> <mode: auth|slow-auth>
    local port="$1" mode="$2"
    # stdout/stderr redirected so the background server does not hold the
    # caller's command-substitution pipe open
    "$HEALTH_PY" - "$port" "$mode" "$SECRET" >/dev/null 2>&1 <<'EOF' &
import http.server, sys, time
port, mode, secret = int(sys.argv[1]), sys.argv[2], sys.argv[3]

class H(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        if mode == "slow-auth":
            time.sleep(5)
        if self.headers.get("Authorization") == f"Token {secret}":
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b"ok")
        else:
            self.send_response(401)
            self.end_headers()
    def log_message(self, *args):
        pass

http.server.HTTPServer(("127.0.0.1", port), H).serve_forever()
EOF
    echo $!
}

PORT_AUTH="$(free_port)"
PORT_SLOW="$(free_port)"
STUB1="$(start_stub "$PORT_AUTH" auth)"
STUB2="$(start_stub "$PORT_SLOW" slow-auth)"
sleep 1

# T2.1 valid token via env -> 0
out="$(OCS_HEALTH_URL="http://127.0.0.1:$PORT_AUTH/" OCS_HEALTH_TOKEN="$SECRET" \
    OCS_HEALTH_TIMEOUT=10 "$HEALTH_PY" "$INSTALLER_DIR/healthcheck.py" 2>&1)"
rc=$?
[ "$rc" -eq 0 ] && ok "T2.1 health check passes with a valid token" || bad "T2.1 health check passes with a valid token (rc=$rc: $out)"

# T2.2 token must not appear in the output
echo "$out" | grep -q "$SECRET" \
    && bad "T2.2 credential leaked into healthcheck output" \
    || ok "T2.2 credential never appears in healthcheck output"

# T2.3 wrong token -> 401 -> fail fast (bounded)
start_ts=$(date +%s)
out="$(OCS_HEALTH_URL="http://127.0.0.1:$PORT_AUTH/" OCS_HEALTH_TOKEN="wrong" \
    OCS_HEALTH_TIMEOUT=30 "$HEALTH_PY" "$INSTALLER_DIR/healthcheck.py" 2>&1)"
rc=$?
end_ts=$(date +%s)
if [ "$rc" -eq 1 ] && [ $((end_ts - start_ts)) -lt 20 ]; then
    ok "T2.3 wrong token fails fast and bounded (rc=1, $((end_ts - start_ts))s)"
else
    bad "T2.3 wrong token fails fast and bounded (rc=$rc, $((end_ts - start_ts))s)"
fi
echo "$out" | grep -q "wrong" && bad "T2.4 wrong credential leaked into output" || ok "T2.4 wrong credential not leaked into output"

# T2.5 token via file
echo "$SECRET" > "$WORK/tokenfile"
chmod 600 "$WORK/tokenfile"
out="$(OCS_HEALTH_URL="http://127.0.0.1:$PORT_AUTH/" OCS_HEALTH_TOKEN_FILE="$WORK/tokenfile" \
    OCS_HEALTH_TIMEOUT=10 "$HEALTH_PY" "$INSTALLER_DIR/healthcheck.py" 2>&1)"
rc=$?
[ "$rc" -eq 0 ] && ok "T2.5 health check passes with OCS_HEALTH_TOKEN_FILE" || bad "T2.5 health check passes with OCS_HEALTH_TOKEN_FILE (rc=$rc: $out)"

# T2.6 userinfo URL refused
out="$(OCS_HEALTH_URL="http://user:pass@127.0.0.1:$PORT_AUTH/" OCS_HEALTH_TIMEOUT=5 \
    "$HEALTH_PY" "$INSTALLER_DIR/healthcheck.py" 2>&1)"
rc=$?
[ "$rc" -eq 2 ] && ok "T2.6 URL with embedded credentials is refused" || bad "T2.6 URL with embedded credentials is refused (rc=$rc)"

# T2.7 unreachable host -> bounded failure
start_ts=$(date +%s)
out="$(OCS_HEALTH_URL="http://127.0.0.1:1/" OCS_HEALTH_TOKEN="unreachable-test" OCS_HEALTH_TIMEOUT=3 OCS_HEALTH_INTERVAL=1 \
    "$HEALTH_PY" "$INSTALLER_DIR/healthcheck.py" 2>&1)"
rc=$?
end_ts=$(date +%s)
if [ "$rc" -eq 1 ] && [ $((end_ts - start_ts)) -le 15 ]; then
    ok "T2.7 unreachable host fails within the bound (rc=1, $((end_ts - start_ts))s)"
else
    bad "T2.7 unreachable host fails within the bound (rc=$rc, $((end_ts - start_ts))s)"
fi

# T2.8 no secret in the process argv while a slow check is in flight
OCS_HEALTH_URL="http://127.0.0.1:$PORT_SLOW/" OCS_HEALTH_TOKEN="$SECRET" OCS_HEALTH_TIMEOUT=30 \
    "$HEALTH_PY" "$INSTALLER_DIR/healthcheck.py" >"$WORK/hc.out" 2>&1 &
HC_PID=$!
sleep 2
argv="$(tr '\0' ' ' < "/proc/$HC_PID/cmdline" 2>/dev/null || true)"
echo "$argv" | grep -q "$SECRET" \
    && bad "T2.8 credential visible in process argv: $argv" \
    || ok "T2.8 credential never appears in process argv"
wait "$HC_PID" 2>/dev/null
kill "$STUB1" "$STUB2" 2>/dev/null || true

# ===========================================================================
# T3 — isolated testbed tests
# ===========================================================================
echo "--- T3: isolated testbed lifecycle tests"

if [ ! -f "$OCS_TESTBED_BACKEND_SRC/manage.py" ]; then
    skip "T3 (no OCS backend source at $OCS_TESTBED_BACKEND_SRC; set OCS_TESTBED_BACKEND_SRC)"
else
    if ! ( PYTHONPATH="$OCS_TESTBED_PYTHONPATH" "$OCS_TESTBED_PYTHON" -c 'import django' ) >/dev/null 2>&1; then
        skip "T3 (python '$OCS_TESTBED_PYTHON' cannot import django; set OCS_TESTBED_PYTHONPATH)"
    else

build_testbed() {  # build_testbed <dir>
    local dir="$1"
    mkdir -p "$dir"
    ( cd "$OCS_TESTBED_BACKEND_SRC" && tar cf - \
        --exclude='./.git' --exclude='./extensions' --exclude='__pycache__' \
        --exclude='*.pyc' --exclude='./logs' . ) | ( cd "$dir" && tar xf - )
    mkdir -p "$dir/extensions" "$dir/logs" "$dir/stubs/lxml"
    cat > "$dir/stubs/lxml/__init__.py" <<'EOF'
class _EtreeStub:
    def __getattr__(self, name):
        raise NotImplementedError("lxml is stubbed in the installer testbed")
etree = _EtreeStub()
EOF
    cat > "$dir/env.sh" <<EOF
export PYTHONPATH="$dir/stubs:$OCS_TESTBED_PYTHONPATH"
export DJANGO_SETTINGS_MODULE=ocsinventory_backend.settings
export SECRET_KEY=installer-self-test-secret
export FIELD_ENCRYPTION_KEY=
export DB_ENGINE=django.db.backends.sqlite3
export DB_NAME="$dir/testbed.db"
export DB_USER=
export DB_PASSWORD=
export DB_HOST=
export DB_PORT=
export DEBUG=False
export WINUPDATE_TESTBED_DIR="$dir"
EOF
    ( source "$dir/env.sh" && cd "$dir" && \
      timeout 280 "$OCS_TESTBED_PYTHON" manage.py migrate --run-syncdb >"$dir/migrate.log" 2>&1 )
}

run_installer() {  # run_installer <testbed-dir> <installer-script> [extra args...]
    # Output goes to a LOG FILE, never a pipe/command substitution: a
    # detached grandchild (e.g. a restarted dev server) can hold a pipe open
    # and hang the caller forever, but it cannot block a file redirect.
    # Every invocation is wrapped in `timeout` so a hang is bounded.
    local dir="$1" script="$2"; shift 2
    local pybin log rc
    pybin="$(command -v "$OCS_TESTBED_PYTHON")"
    log="$dir/installer-last.log"
    ( source "$dir/env.sh" && cd "$dir" && \
      timeout "${INSTALLER_TIMEOUT:-280}" bash "$script" --backend "$dir" --python "$pybin" \
        --extensions-dir "$dir/extensions" --no-frontend "$@" >"$log" 2>&1 )
    rc=$?
    cat "$log"
    return "$rc"
}

sql() {  # sql <testbed-dir> <query>
    sqlite3 "$1/testbed.db" "$2"
}

TB_A="$WORK/testbed-a"
TB_B="$WORK/testbed-b"

echo "building testbed A (this runs the core migrations, may take a minute)..."
if build_testbed "$TB_A"; then ok "T3.0a testbed A built"; else bad "T3.0a testbed A built (see $TB_A/migrate.log)"; fi
echo "building testbed B..."
if build_testbed "$TB_B"; then ok "T3.0b testbed B built"; else bad "T3.0b testbed B built (see $TB_B/migrate.log)"; fi

# --- T3.1 dry-run on the fresh testbed B: no changes at all
out="$(run_installer "$TB_B" "$INSTALL_SH" --dry-run 2>&1)"; rc=$?
[ "$rc" -eq 0 ] && ok "T3.1 dry-run exits 0" || bad "T3.1 dry-run exits 0 (rc=$rc: $out)"
[ ! -e "$TB_B/extensions/winupdate" ] \
    && ok "T3.2 dry-run created no extension folder" || bad "T3.2 dry-run created no extension folder"
[ "$(sql "$TB_B" "SELECT COUNT(*) FROM extension_extension WHERE django_app='winupdate';")" = "0" ] \
    && ok "T3.3 dry-run created no registry row" || bad "T3.3 dry-run created no registry row"
[ "$(sql "$TB_B" "SELECT COUNT(*) FROM section_section WHERE name='WinUpd WIN';")" = "0" ] \
    && ok "T3.4 dry-run provisioned no template section" || bad "T3.4 dry-run provisioned no template section"

# --- T3.5 fresh install success on testbed A
out="$(run_installer "$TB_A" "$INSTALL_SH" 2>&1)"; rc=$?
[ "$rc" -eq 0 ] && ok "T3.5 fresh install succeeds" || bad "T3.5 fresh install succeeds (rc=$rc: $(echo "$out" | tail -20))"
[ -f "$TB_A/extensions/winupdate/.installed" ] \
    && ok "T3.6 fresh install writes the .installed marker" || bad "T3.6 fresh install writes the .installed marker"
[ "$(sql "$TB_A" "SELECT enabled FROM extension_extension WHERE django_app='winupdate';")" = "1" ] \
    && ok "T3.7 fresh install registers+enables the extension" || bad "T3.7 fresh install registers+enables the extension"
[ "$(sql "$TB_A" "SELECT COUNT(*) FROM django_migrations WHERE app='winupdate';")" = "$MIG_COUNT" ] \
    && ok "T3.8 fresh install applies all $MIG_COUNT winupdate migrations" || bad "T3.8 fresh install applies all $MIG_COUNT winupdate migrations"
[ "$(sql "$TB_A" "SELECT COUNT(*) FROM section_section WHERE name='WinUpd WIN';")" -ge 1 ] \
    && ok "T3.9 fresh install provisions the WinUpd WIN section" || bad "T3.9 fresh install provisions the WinUpd WIN section"

# --- T3.9b-d writer-fencing attestation on a real upgrade (testbed A is
#     now an EXISTING installation, so upgrades require attestation)
out="$(run_installer "$TB_A" "$INSTALL_SH" 2>&1)"; rc=$?
if [ "$rc" -eq 1 ] && echo "$out" | grep -q -- "--maintenance-confirmed"; then
    ok "T3.9b upgrade without attestation is refused with a clear message"
else
    bad "T3.9b upgrade without attestation is refused with a clear message (rc=$rc)"
fi
[ "$(sql "$TB_A" "SELECT enabled FROM extension_extension WHERE django_app='winupdate';")" = "1" ] \
    && ok "T3.9c refusal modified nothing (extension still installed+enabled)" \
    || bad "T3.9c refusal modified nothing"
out="$(run_installer "$TB_A" "$INSTALL_SH" --maintenance-confirmed --dry-run 2>&1)"; rc=$?
if [ "$rc" -eq 0 ] && echo "$out" | grep -q "attestation GIVEN"; then
    ok "T3.9d attested upgrade dry-run shows the fencing requirement"
else
    bad "T3.9d attested upgrade dry-run shows the fencing requirement (rc=$rc)"
fi

# fingerprints of the prior state (for the upgrade-recovery comparison)
PRIOR_VERSION="$(sql "$TB_A" "SELECT version FROM extension_extension WHERE django_app='winupdate';")"
PRIOR_SECTION_HASH="$(sql "$TB_A" "SELECT target FROM section_section WHERE name='WinUpd WIN' ORDER BY id;" | sha256sum | cut -d' ' -f1)"
PRIOR_FIELD_COUNT="$(sql "$TB_A" "SELECT COUNT(*) FROM field_field f JOIN section_section s ON f.section_id=s.id WHERE s.name='WinUpd WIN';")"
PRIOR_TS="$(sql "$TB_A" "SELECT last_update FROM template_template WHERE id=5;")"
PRIOR_CT_COUNT="$(sql "$TB_A" "SELECT COUNT(*) FROM django_content_type WHERE app_label='winupdate';")"

# seed prior data: asset + state + item + scheduler row
( source "$TB_A/env.sh" && timeout 120 "$OCS_TESTBED_PYTHON" "$INSTALLER_DIR/tests/testbed_tool.py" seed ) >"$WORK/seed.log" 2>&1 \
    && ok "T3.10 prior state seeded (asset/state/item/scheduler)" \
    || bad "T3.10 prior state seeded (see $WORK/seed.log)"
PRIOR_ITEM_COUNT="$(sql "$TB_A" "SELECT COUNT(*) FROM winupdate_winupditem;")"
PRIOR_STATE_COUNT="$(sql "$TB_A" "SELECT COUNT(*) FROM winupdate_winupdstate;")"

# --- T3.11 upgrade failure with coordinated recovery (testbed A)
SAB_REPO="$WORK/sabotage-repo-setup"
mkdir -p "$SAB_REPO"
( cd "$REPO_ROOT" && tar cf - --exclude='./.git' --exclude='__pycache__' --exclude='*.pyc' . ) | ( cd "$SAB_REPO" && tar xf - )
SAB_APP="$SAB_REPO/winupdate/backend/winupdate"
cat > "$SAB_APP/migrations/$SAB_MIG_SETUP.py" <<'EOF'
from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("winupdate", "__LEAF__")]
    operations = [
        migrations.AddField(
            model_name="winupditem",
            name="sabotage_column",
            field=models.CharField(max_length=32, blank=True, default=""),
        ),
    ]
EOF
sed -i "s/__LEAF__/$LEAF_MIG/" "$SAB_APP/migrations/$SAB_MIG_SETUP.py"
"$OCS_TESTBED_PYTHON" - "$SAB_APP" <<'EOF'
import json, pathlib, sys
app = pathlib.Path(sys.argv[1])
manifest = app / "extension.json"
data = json.loads(manifest.read_text())
data["version"] = "9.9.9-sabotage"
manifest.write_text(json.dumps(data, indent=4))
setup = app / "management" / "commands" / "winupdate_setup.py"
src = setup.read_text()
src = src.replace("@transaction.atomic\n", "")  # let the sabotage writes persist
marker = 'self.stdout.write(self.style.SUCCESS("winupdate setup done."))'
assert marker in src, "setup success marker not found"
sabotage = '''
        # --- installer self-test sabotage: modify state, then fail ---
        from django.core.management.base import CommandError as _CE
        from inventory.section.models import Section as _Section
        from inventory.field.models import Field as _Field
        from automation.scheduler.models import Scheduler as _Scheduler
        _Section.objects.filter(name="WinUpd WIN").update(target="SABOTAGED-TARGET")
        _first = _Section.objects.filter(name="WinUpd WIN").first()
        if _first is not None:
            _Field.objects.create(section=_first, name="SABOTAGE_FIELD", retrieval_value="X", order=99)
        _Scheduler.objects.filter(name="winupdateIngest").update(description="SABOTAGED")
        raise _CE("sabotaged failure for installer self-test")
'''
src = src.replace(marker, sabotage + marker)
setup.write_text(src)
EOF

out="$(run_installer "$TB_A" "$SAB_REPO/install.sh" --maintenance-confirmed 2>&1)"; rc=$?
[ "$rc" -eq 2 ] && ok "T3.11 sabotaged upgrade fails with rc=2" || bad "T3.11 sabotaged upgrade fails with rc=2 (rc=$rc)"
echo "$out" | grep -q "recovery completed and verified" \
    && ok "T3.12 upgrade recovery ran and verified" \
    || bad "T3.12 upgrade recovery ran and verified (output tail: $(echo "$out" | tail -15))"
[ "$(sql "$TB_A" "SELECT version FROM extension_extension WHERE django_app='winupdate';")" = "$PRIOR_VERSION" ] \
    && ok "T3.13 registry version restored to $PRIOR_VERSION" \
    || bad "T3.13 registry version restored (got $(sql "$TB_A" "SELECT version FROM extension_extension WHERE django_app='winupdate';"))"
[ "$(sql "$TB_A" "SELECT COUNT(*) FROM django_migrations WHERE app='winupdate' AND name='$SAB_MIG_SETUP';")" = "0" ] \
    && ok "T3.14 sabotage migration reversed out of the history" || bad "T3.14 sabotage migration reversed out of the history"
[ "$(sql "$TB_A" "SELECT COUNT(*) FROM pragma_table_info('winupdate_winupditem') WHERE name='sabotage_column';")" = "0" ] \
    && ok "T3.15 sabotage column dropped by the reversal" || bad "T3.15 sabotage column dropped by the reversal"
[ "$(sql "$TB_A" "SELECT COUNT(*) FROM winupdate_winupditem;")" = "$PRIOR_ITEM_COUNT" ] \
    && ok "T3.16 winupdate item data restored ($PRIOR_ITEM_COUNT row(s))" || bad "T3.16 winupdate item data restored"
[ "$(sql "$TB_A" "SELECT support_url FROM winupdate_winupditem WHERE kb='KB5001234';")" = "https://example.com/kb5001234" ] \
    && ok "T3.17 seeded item values restored verbatim" || bad "T3.17 seeded item values restored verbatim"
[ "$(sql "$TB_A" "SELECT COUNT(*) FROM winupdate_winupdstate;")" = "$PRIOR_STATE_COUNT" ] \
    && ok "T3.18 winupdate state data restored" || bad "T3.18 winupdate state data restored"
[ "$(sql "$TB_A" "SELECT description FROM scheduler_scheduler WHERE name='winupdateIngest';")" = "prior scheduler description" ] \
    && ok "T3.19 scheduler row restored" || bad "T3.19 scheduler row restored (got $(sql "$TB_A" "SELECT description FROM scheduler_scheduler WHERE name='winupdateIngest';"))"
[ "$(sql "$TB_A" "SELECT COUNT(*) FROM section_section WHERE name='WinUpd WIN' AND target='SABOTAGED-TARGET';")" = "0" ] \
    && ok "T3.20 sabotaged section target removed" || bad "T3.20 sabotaged section target removed"
NOW_SECTION_HASH="$(sql "$TB_A" "SELECT target FROM section_section WHERE name='WinUpd WIN' ORDER BY id;" | sha256sum | cut -d' ' -f1)"
[ "$NOW_SECTION_HASH" = "$PRIOR_SECTION_HASH" ] \
    && ok "T3.21 section targets restored byte-identical" || bad "T3.21 section targets restored byte-identical"
[ "$(sql "$TB_A" "SELECT COUNT(*) FROM field_field WHERE name='SABOTAGE_FIELD';")" = "0" ] \
    && ok "T3.22 sabotage field removed" || bad "T3.22 sabotage field removed"
[ "$(sql "$TB_A" "SELECT COUNT(*) FROM field_field f JOIN section_section s ON f.section_id=s.id WHERE s.name='WinUpd WIN';")" = "$PRIOR_FIELD_COUNT" ] \
    && ok "T3.23 field count restored ($PRIOR_FIELD_COUNT)" || bad "T3.23 field count restored"
[ "$(sql "$TB_A" "SELECT last_update FROM template_template WHERE id=5;")" = "$PRIOR_TS" ] \
    && ok "T3.24 template last_update restored" \
    || bad "T3.24 template last_update restored (want $PRIOR_TS, got $(sql "$TB_A" "SELECT last_update FROM template_template WHERE id=5;"))"
grep -q '"version": "'"$PRIOR_VERSION"'"' "$TB_A/extensions/winupdate/extension.json" \
    && ok "T3.25 deployed files restored to the prior version" || bad "T3.25 deployed files restored to the prior version"
[ -f "$TB_A/extensions/winupdate/.installed" ] \
    && ok "T3.26 .installed marker preserved through recovery" || bad "T3.26 .installed marker preserved through recovery"
[ "$(sql "$TB_A" "SELECT COUNT(*) FROM django_content_type WHERE app_label='winupdate';")" = "$PRIOR_CT_COUNT" ] \
    && ok "T3.27 content types match the prior state" || bad "T3.27 content types match the prior state"

# --- T3.28 flock serialization on testbed A
( exec 9<"$TB_A/extensions"; flock 9; sleep 25 ) &
LOCKER=$!
sleep 1
out="$(run_installer "$TB_A" "$INSTALL_SH" 2>&1)"; rc=$?
kill "$LOCKER" 2>/dev/null || true
wait "$LOCKER" 2>/dev/null
if [ "$rc" -eq 2 ] && echo "$out" | grep -q "another WinUpdate installer is already running"; then
    ok "T3.28 concurrent installer is refused via flock"
else
    bad "T3.28 concurrent installer is refused via flock (rc=$rc)"
fi

# --- T3.28b an unowned --restart-unit is refused (ownership verification):
# a unit whose ExecStart/WorkingDirectory/Environment reference neither the
# backend nor its venv must never be restarted, explicitly requested or not.
# Contract since the restart-failure redesign: an unowned unit is NEVER
# restarted (that refusal is absolute), but the completed install is kept
# (rc=0) with a manual-restart ACTION REQUIRED note instead of a rollback.
out="$(run_installer "$TB_A" "$INSTALL_SH" --maintenance-confirmed \
    --restart-unit definitely-not-ours.service 2>&1)"; rc=$?
if [ "$rc" -eq 0 ] \
   && echo "$out" | grep -q "not verifiably owned by $TB_A" \
   && echo "$out" | grep -q "ACTION REQUIRED"; then
    ok "T3.28b unowned --restart-unit is never restarted; install kept (restart pending)"
else
    bad "T3.28b unowned --restart-unit is never restarted; install kept (rc=$rc: $(echo "$out" | tail -3))"
fi

# --- T3.29 fresh-install failure with coordinated recovery (testbed B,
#     sabotage migration makes `extensions install` fail after core removed
#     the .installed marker - the hardest recovery path)
SAB_REPO2="$WORK/sabotage-repo-migrate"
mkdir -p "$SAB_REPO2"
( cd "$REPO_ROOT" && tar cf - --exclude='./.git' --exclude='__pycache__' --exclude='*.pyc' . ) | ( cd "$SAB_REPO2" && tar xf - )
SAB_APP2="$SAB_REPO2/winupdate/backend/winupdate"
cat > "$SAB_APP2/migrations/$SAB_MIG_BOOM.py" <<'EOF'
from django.db import migrations


def boom(apps, schema_editor):
    raise RuntimeError("sabotaged migration for installer self-test")


class Migration(migrations.Migration):
    dependencies = [("winupdate", "__LEAF__")]
    operations = [migrations.RunPython(boom, migrations.RunPython.noop)]
EOF
sed -i "s/__LEAF__/$LEAF_MIG/" "$SAB_APP2/migrations/$SAB_MIG_BOOM.py"
"$OCS_TESTBED_PYTHON" - "$SAB_APP2" <<'EOF'
import json, pathlib, sys
app = pathlib.Path(sys.argv[1])
manifest = app / "extension.json"
data = json.loads(manifest.read_text())
data["version"] = "9.9.9-sabotage"
manifest.write_text(json.dumps(data, indent=4))
EOF

out="$(run_installer "$TB_B" "$SAB_REPO2/install.sh" 2>&1)"; rc=$?
[ "$rc" -eq 2 ] && ok "T3.29 sabotaged fresh install fails with rc=2" || bad "T3.29 sabotaged fresh install fails with rc=2 (rc=$rc)"
echo "$out" | grep -q "recovery completed and verified" \
    && ok "T3.30 fresh recovery ran and verified" \
    || bad "T3.30 fresh recovery ran and verified (output tail: $(echo "$out" | tail -15))"
[ ! -e "$TB_B/extensions/winupdate" ] \
    && ok "T3.31 fresh recovery removed the extension folder" || bad "T3.31 fresh recovery removed the extension folder"
[ "$(sql "$TB_B" "SELECT COUNT(*) FROM extension_extension WHERE django_app='winupdate';")" = "0" ] \
    && ok "T3.32 fresh recovery removed the registry row" || bad "T3.32 fresh recovery removed the registry row"
[ "$(sql "$TB_B" "SELECT COUNT(*) FROM django_migrations WHERE app='winupdate';")" = "0" ] \
    && ok "T3.33 fresh recovery removed the migration rows" || bad "T3.33 fresh recovery removed the migration rows"
[ "$(sql "$TB_B" "SELECT COUNT(*) FROM sqlite_master WHERE type='table' AND name LIKE 'winupdate%';")" = "0" ] \
    && ok "T3.34 fresh recovery dropped the extension tables" || bad "T3.34 fresh recovery dropped the extension tables"
[ "$(sql "$TB_B" "SELECT COUNT(*) FROM section_section WHERE name='WinUpd WIN';")" = "0" ] \
    && ok "T3.35 fresh recovery left no WinUpd WIN section" || bad "T3.35 fresh recovery left no WinUpd WIN section"
[ "$(sql "$TB_B" "SELECT COUNT(*) FROM scheduler_scheduler WHERE name='winupdateIngest';")" = "0" ] \
    && ok "T3.36 fresh recovery left no scheduler row" || bad "T3.36 fresh recovery left no scheduler row"
[ "$(sql "$TB_B" "SELECT COUNT(*) FROM django_content_type WHERE app_label='winupdate';")" = "0" ] \
    && ok "T3.37 fresh recovery removed the extension content types" || bad "T3.37 fresh recovery removed the extension content types"

# --- T3.38 snapshot on a clean env + recover no-op (testbed B, post-recovery)
mkdir -p "$WORK/snap-only"
( source "$TB_B/env.sh" && cd "$TB_B" && timeout 120 "$OCS_TESTBED_PYTHON" "$INSTALLER_DIR/snapshot.py" \
    --backend-dir "$TB_B" --backup-dir "$WORK/snap-only" --extensions-dir "$TB_B/extensions" ) >"$WORK/snap.log" 2>&1 \
    && ok "T3.38 snapshot works on a clean environment" || bad "T3.38 snapshot works on a clean environment (see $WORK/snap.log)"
"$OCS_TESTBED_PYTHON" - "$WORK/snap-only/db-snapshot.json" <<'EOF' && ok "T3.39 clean snapshot content is empty/prior-less" || bad "T3.39 clean snapshot content is empty/prior-less"
import json, sys
snap = json.load(open(sys.argv[1]))
assert snap["registry_row"] is None, "registry row should be null"
assert snap["migration_rows"] == [], "migration rows should be empty"
assert snap["prior_migration_target"] is None, "prior target should be null"
assert snap["tables"] == {}, "tables should be empty"
assert snap["scheduler_rows"] == [], "scheduler rows should be empty"
assert snap["sections"] == [] and snap["fields"] == [], "sections/fields should be empty"
assert snap["marker_present"] is False and snap["folder_present"] is False
EOF
out="$( source "$TB_B/env.sh" && cd "$TB_B" && timeout 120 "$OCS_TESTBED_PYTHON" "$INSTALLER_DIR/recover.py" \
    --backend-dir "$TB_B" --backup-dir "$WORK/snap-only" 2>&1 )"; rc=$?
if [ "$rc" -eq 0 ] && echo "$out" | grep -q "no database changes detected"; then
    ok "T3.40 recover on an unchanged environment is a verified no-op"
else
    bad "T3.40 recover on an unchanged environment is a verified no-op (rc=$rc: $out)"
fi

# --- T3.41: dump_table is deterministic (ORDER BY id) and round-trips JSON
#     columns through replace_table_rows. Regression test for two production
#     incidents: (a) an unordered dump made recovery verification report a
#     false "content differs" after a DELETE+INSERT restore (physical row
#     order changes); (b) JSON columns (winupdate_winupdaction.asset_ids)
#     were refused by the raw dumper, which would have broken the NEXT
#     upgrade's snapshot.
#     The sqlite testbed cannot host a jsonb column, so the JSON-column part
#     is covered by the pure-python envelope round trip below; the live
#     Postgres path is verified on the rig.
if ( source "$TB_B/env.sh" && cd "$TB_B" && INSTALLER_DIR="$INSTALLER_DIR" "$OCS_TESTBED_PYTHON" - <<'EOF'
import django, os, sys
os.environ.setdefault("DJANGO_SETTINGS_MODULE", os.environ["DJANGO_SETTINGS_MODULE"])
# the installer helpers are scripts (no package): put the installer dir on
# sys.path and import the module directly
sys.path.insert(0, os.environ["INSTALLER_DIR"])
django.setup()
from django.db import connection
from installer_common import (
    dump_table, replace_table_rows, serialize_value, deserialize_value,
    adapt_raw_value,
)

with connection.cursor() as cur:
    cur.execute("DROP TABLE IF EXISTS winupdate_jsonprobe")
    cur.execute(
        "CREATE TABLE winupdate_jsonprobe ("
        " id bigint PRIMARY KEY, payload text, note text)"
    )
    # insert in shuffled order so physical order differs from id order
    for i in (3, 1, 2):
        cur.execute(
            "INSERT INTO winupdate_jsonprobe (id, payload, note) "
            "VALUES (%s, %s, %s)",
            [i, '{"asset_ids": [%s, %s]}' % (i, i * 10), "row %s" % i],
        )
dump1 = dump_table("winupdate_jsonprobe")
ids = [r[0] for r in dump1["rows"]]
assert ids == sorted(ids), "dump must be deterministically ordered, got %r" % ids

# restore with the rows in REVERSED order: physical order changes, but the
# next deterministic dump must compare exactly equal (this is what recovery
# verification does)
replace_table_rows("winupdate_jsonprobe", dump1["columns"], list(reversed(dump1["rows"])))
dump2 = dump_table("winupdate_jsonprobe")
assert dump2 == dump1, "round trip must be byte-identical after a reversed-order restore"

with connection.cursor() as cur:
    cur.execute("DROP TABLE winupdate_jsonprobe")

# JSON envelope round trip (the winupdate_winupdaction.asset_ids path):
# serialize -> deserialize -> adapt must reproduce the original JSON value
for value in ({"asset_ids": [3, 5]}, [1, "x", None]):
    env = serialize_value(value)
    assert env["__type__"] == "json", env
    back = deserialize_value(env)
    assert back == value, (back, value)
    assert adapt_raw_value(back) == __import__("json").dumps(value)
print("JSON-ROUNDTRIP-OK")
EOF
) 2>"$WORK/t341.log" | grep -q JSON-ROUNDTRIP-OK; then
    ok "T3.41 dump_table: deterministic order + JSON column round trip"
else
    bad "T3.41 dump_table: deterministic order + JSON column round trip (see $WORK/t341.log)"
fi

# --- T3.42: wait_for_unit accepts SysV-generated forking units that never
#     expose a MainPID (Type=forking, GuessMainPID=no, RemainAfterExit=yes -
#     e.g. Debian's uwsgi SysV wrapper), while still requiring a NEW pid for
#     units that do expose one. Production incident: a healthy uwsgi restart
#     was reported as failed and rolled back a good install.
wait_stub_dir="$WORK/wait-stub"
mkdir -p "$wait_stub_dir"
cat > "$wait_stub_dir/systemctl" <<'EOF'
#!/usr/bin/env bash
# stub systemctl: a SysV-style forking unit with MainPID=0, always active
case "$*" in
  *is-active*) exit 0 ;;
  *-p\ MainPID*) echo 0 ;;
  *-p\ Type*) echo forking ;;
  *) exit 0 ;;
esac
EOF
chmod +x "$wait_stub_dir/systemctl"
# extract wait_for_unit from install.sh and test it against the stub
if sed -n '/^wait_for_unit() {/,/^}/p' "$INSTALL_SH" > "$wait_stub_dir/unit-func.sh"    && grep -q "wait_for_unit() {" "$wait_stub_dir/unit-func.sh"; then
    if ( PATH="$wait_stub_dir:$PATH"
         systemctl() { "$wait_stub_dir/systemctl" "$@"; }
         sleep() { :; }
         . "$wait_stub_dir/unit-func.sh"
         wait_for_unit uwsgi.service 0 ) >/dev/null 2>&1; then
        ok "T3.42 wait_for_unit accepts a forking unit with no MainPID (SysV uwsgi)"
    else
        bad "T3.42 wait_for_unit accepts a forking unit with no MainPID (SysV uwsgi)"
    fi
    # negative: a unit that DOES expose a pid must not accept the unchanged old pid
    cat > "$wait_stub_dir/systemctl" <<'EOF'
#!/usr/bin/env bash
case "$*" in
  *is-active*) exit 0 ;;
  *-p\ MainPID*) echo 4242 ;;
  *-p\ Type*) echo simple ;;
  *) exit 0 ;;
esac
EOF
    chmod +x "$wait_stub_dir/systemctl"
    if ( PATH="$wait_stub_dir:$PATH"
         systemctl() { "$wait_stub_dir/systemctl" "$@"; }
         sleep() { :; }
         . "$wait_stub_dir/unit-func.sh"
         wait_for_unit native.service 4242 ) >/dev/null 2>&1; then
        bad "T3.43 wait_for_unit must reject an unchanged MainPID (native unit)"
    else
        ok "T3.43 wait_for_unit must reject an unchanged MainPID (native unit)"
    fi
else
    bad "T3.42 could not extract wait_for_unit from install.sh"
fi

# --- T3.44: unit ownership must not overmatch when the backend uses the
#     SYSTEM python. dirname(dirname /usr/bin/python3) = /usr, and a plain
#     *"/usr"* pattern would mark docker/ssh/... as "owned" by this backend -
#     the interactive restart prompt would then offer to restart unrelated
#     services. The venv branch only applies to real virtualenvs (pyvenv.cfg).
owned_stub="$WORK/owned-func"
sed -n '/^unit_owned_by_refs() {/,/^}/p' "$INSTALL_SH" > "$owned_stub"
if grep -q "unit_owned_by_refs() {" "$owned_stub"; then
    # system python: a /usr ExecStart must NOT prove ownership
    if ( PY="/usr/bin/python3"; BACKEND_DIR="/srv/other-backend"
         . "$owned_stub"
         unit_owned_by_refs "/usr/bin/dockerd -H fd:// --containerd=/run/containerd/containerd.sock" ) >/dev/null 2>&1; then
        bad "T3.44 system-python backend must not own /usr units (docker overmatch)"
    else
        ok "T3.44 system-python backend must not own /usr units (docker overmatch)"
    fi
    # real venv: ExecStart inside the venv proves ownership
    FAKEVENV="$WORK/fake-venv"
    mkdir -p "$FAKEVENV/bin"
    echo "home = /usr/bin" > "$FAKEVENV/pyvenv.cfg"
    if ( PY="$FAKEVENV/bin/python"; BACKEND_DIR="/srv/other-backend"
         . "$owned_stub"
         unit_owned_by_refs "$FAKEVENV/bin/python /srv/ocs/manage.py runserver" ) >/dev/null 2>&1; then
        ok "T3.45 a real virtualenv path proves ownership"
    else
        bad "T3.45 a real virtualenv path proves ownership"
    fi
    # backend dir always proves ownership
    if ( PY="/usr/bin/python3"; BACKEND_DIR="/srv/ocs-backend"
         . "$owned_stub"
         unit_owned_by_refs "/usr/bin/python /srv/ocs-backend/manage.py runserver 0.0.0.0:8000" ) >/dev/null 2>&1; then
        ok "T3.46 a backend-dir reference proves ownership"
    else
        bad "T3.46 a backend-dir reference proves ownership"
    fi
else
    bad "T3.44 could not extract unit_owned_by_refs from install.sh"
fi

# --- T4: scoped restart + bounded process/HTTP health checks, the
#     detachment regression (installer must return within a bound even when
#     invoked through a pipe/command substitution, while the new server
#     survives and stays healthy), and health-check failure triggering the
#     coordinated recovery. Uses a real Django dev server of the isolated
#     testbed (--noreload so the pid stays stable); never touches any shared
#     server.
TB_C="$WORK/testbed-c"
runserver_pids() {  # runserver_pids <dir>: pids of runservers with this cwd
    local p
    for p in $(pgrep -f "manage.py runserver" 2>/dev/null || true); do
        [ "$(readlink -f "/proc/$p/cwd" 2>/dev/null)" = "$1" ] && echo "$p"
    done
}

echo "building testbed C (for the restart/health tests)..."
if build_testbed "$TB_C"; then
    ok "T4.0 testbed C built"
    PORT_C="$(free_port)"
    PYBIN="$(command -v "$OCS_TESTBED_PYTHON")"
    ( source "$TB_C/env.sh" && cd "$TB_C" && \
      setsid nohup "$PYBIN" manage.py runserver --noreload "127.0.0.1:$PORT_C" \
        >"$TB_C/runserver.log" 2>&1 < /dev/null & )
    PROBE_STATUS="000"
    for _ in $(seq 1 60); do
        # curl prints 000 itself on connection failure; do not append another
        PROBE_STATUS="$(curl -s -o /dev/null -w '%{http_code}' --max-time 5 "http://127.0.0.1:$PORT_C/" 2>/dev/null || true)"
        [ -n "$PROBE_STATUS" ] || PROBE_STATUS="000"
        [ "$PROBE_STATUS" != "000" ] && break
        sleep 1
    done
    if [ "$PROBE_STATUS" = "000" ]; then
        skip "T4 (dev server of testbed C did not come up; see $TB_C/runserver.log)"
    else
        OLD_PID="$(runserver_pids "$TB_C" | head -1)"
        # T4.1: install with --restart through a PIPE (command substitution) -
        # the exact context that hung before the detachment fix - wrapped in
        # an outer timeout and a measured time bound.
        start_ts=$(date +%s)
        out="$( source "$TB_C/env.sh" && cd "$TB_C" && \
            OCS_HEALTH_URL="http://127.0.0.1:$PORT_C/" \
            OCS_HEALTH_TOKEN="installer-test-token" \
            OCS_HEALTH_EXPECT="$PROBE_STATUS" \
            OCS_HEALTH_TIMEOUT=90 \
            timeout "${INSTALLER_TIMEOUT:-280}" bash "$INSTALL_SH" --backend "$TB_C" --python "$PYBIN" \
              --extensions-dir "$TB_C/extensions" --no-frontend --restart 2>&1 )"; rc=$?
        end_ts=$(date +%s)
        elapsed=$((end_ts - start_ts))
        if [ "$rc" -eq 0 ] && [ "$elapsed" -lt 240 ]; then
            ok "T4.1 installer through a pipe returns within bound (rc=0, ${elapsed}s)"
        else
            bad "T4.1 installer through a pipe returns within bound (rc=$rc, ${elapsed}s; output: $(echo "$out" | tail -8))"
        fi
        echo "$out" | grep -q "process health check passed" \
            && ok "T4.2 bounded process health check ran" || bad "T4.2 bounded process health check ran"
        echo "$out" | grep -q "HTTP health check passed" \
            && ok "T4.3 bounded authenticated HTTP health check passed" || bad "T4.3 bounded authenticated HTTP health check passed"
        NEW_PID="$(runserver_pids "$TB_C" | head -1)"
        if [ -n "$NEW_PID" ] && [ "$NEW_PID" != "$OLD_PID" ]; then
            ok "T4.4 dev server was restarted and survives detached (pid $OLD_PID -> $NEW_PID)"
        else
            bad "T4.4 dev server was restarted and survives detached (old=$OLD_PID new=$NEW_PID)"
        fi
        # the detached server must remain healthy after the installer returned
        AFTER_STATUS="$(curl -s -o /dev/null -w '%{http_code}' --max-time 10 "http://127.0.0.1:$PORT_C/" 2>/dev/null || true)"
        [ -n "$AFTER_STATUS" ] || AFTER_STATUS="000"
        [ "$AFTER_STATUS" = "$PROBE_STATUS" ] \
            && ok "T4.5 detached server remains healthy after installer returned (HTTP $AFTER_STATUS)" \
            || bad "T4.5 detached server remains healthy after installer returned (want $PROBE_STATUS, got $AFTER_STATUS)"
        [ "$(sql "$TB_C" "SELECT enabled FROM extension_extension WHERE django_app='winupdate';")" = "1" ] \
            && ok "T4.6 extension installed and enabled after restart" || bad "T4.6 extension installed and enabled after restart"

        # T4.7: a failing health check must trigger the coordinated recovery
        DEAD_PORT="$(free_port)"
        start_ts=$(date +%s)
        out="$( source "$TB_C/env.sh" && cd "$TB_C" && \
            OCS_HEALTH_URL="http://127.0.0.1:$DEAD_PORT/" \
            OCS_HEALTH_TOKEN="installer-test-token" \
            OCS_HEALTH_TIMEOUT=5 OCS_HEALTH_INTERVAL=1 \
            timeout "${INSTALLER_TIMEOUT:-280}" bash "$INSTALL_SH" --backend "$TB_C" --python "$PYBIN" \
              --extensions-dir "$TB_C/extensions" --no-frontend --restart \
              --maintenance-confirmed 2>&1 )"; rc=$?
        end_ts=$(date +%s)
        [ "$rc" -eq 2 ] && [ $((end_ts - start_ts)) -lt 240 ] \
            && ok "T4.7 failing health check fails the install, bounded (rc=2, $((end_ts - start_ts))s)" \
            || bad "T4.7 failing health check fails the install, bounded (rc=$rc, $((end_ts - start_ts))s)"
        echo "$out" | grep -q "HTTP health check failed" \
            && ok "T4.8 health failure is reported honestly" || bad "T4.8 health failure is reported honestly"
        echo "$out" | grep -q "recovery completed and verified" \
            && ok "T4.9 health failure triggered the coordinated recovery" \
            || bad "T4.9 health failure triggered the coordinated recovery (tail: $(echo "$out" | tail -40))"
        [ "$(sql "$TB_C" "SELECT enabled FROM extension_extension WHERE django_app='winupdate';")" = "1" ] \
            && ok "T4.10 recovery restored the prior (installed) state" || bad "T4.10 recovery restored the prior (installed) state"
        [ -n "$(runserver_pids "$TB_C")" ] \
            && ok "T4.11 dev server still running after the recovered run" || bad "T4.11 dev server still running after the recovered run"
    fi
    # stop the testbed dev server (setsid-detached, so explicit kill)
    for p in $(runserver_pids "$TB_C"); do kill "$p" 2>/dev/null || true; done
else
    bad "T4.0 testbed C built (see $TB_C/migrate.log)"
fi

    fi
fi

# ===========================================================================
echo
echo "======================================"
echo "self-test summary: $PASS passed, $FAIL failed, $SKIP skipped"
echo "======================================"
[ "$FAIL" -eq 0 ]
