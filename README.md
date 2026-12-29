<div align="center">

# ocs-winupdate-v3

**Windows Update inventory + on-demand actions for [OCS Inventory NG 3.x](https://www.ocsinventory-ng.org/)**

Update history, result codes, last scan/install, pending reboots and WU service
state — plus operator-triggered scan and install actions deployed through the
core v3 deployment system — as a native Django + DRF + Vue extension, without
core modifications.

[![OCS Inventory 3.x](https://img.shields.io/badge/OCS%20Inventory-3.x-blueviolet)](https://github.com/OCSInventory-NG/OCSInventory-Server-Backend-Rework)
[![Version](https://img.shields.io/badge/version-1.6.1-blue)](#releases)
[![License: GPLv2](https://img.shields.io/badge/license-GPLv2-green)](LICENSE)
[![Backend](https://img.shields.io/badge/backend-Django%20%2B%20DRF-092e20)](https://www.django.com/)
[![Frontend](https://img.shields.io/badge/frontend-Vue%203-42b883)](https://vuejs.org/)
[![Tests](https://img.shields.io/badge/tests-149%20backend%20%2B%20146%20frontend%20%2B%2099%20installer-brightgreen)](#testing)

*Django + DRF backend · Vue 3 console module · PowerShell collector · zero core modifications*

</div>

---

## Why

The classic v2 WinUpdate plugin depended on legacy Perl/PHP plugin mechanisms.
This project rebuilds it for the OCS v3 extension system: the agent reports
through a template section, the backend keeps extension-owned tables, and the
console uses native extension pages and an asset-detail tab.

| Capability | Details |
|---|---|
| Update history | KB, title, UTC date, operation, status, raw result code, support URL and description |
| Machine state | Last successful scan/install, pending reboot, `wuauserv` state and collector errors |
| Hotfix supplement | Installed hotfixes missing from WUA history, without dropping entries that have no usable KB |
| Fleet views | Dashboard, server-side Machines/History tables, filters and complete CSV exports |
| On-demand actions | Trigger a WU **scan** or **install** on selected machines from the Actions tab: the extension creates a namespaced core deployment package (`WinUpd `), the agent runs `winupd-action.ps1` on its next contact, and per-machine success/pending/error results are tracked |
| Asset detail | A native **Windows Update** tab on Windows assets; non-Windows assets get no tab and zero WinUpdate API calls |
| Localization | English, French and German |

## Architecture

```text
Windows agent                         OCS backend                         Console
├─ WinUpd WIN template section        ├─ complete-report validation       ├─ Dashboard
├─ paged WUA history + Get-HotFix ───▶├─ stable EVENT_ID upsert/tombstones├─ Machines / History
├─ REPORT_ID + REPORT_ROWS + EVENT_ID │  in extension-owned tables        ├─ complete CSV exports
└─ 17 fields per row                  └─ hourly worker / manual ingest ───▶└─ Windows asset tab
```

1. `winupdate_setup` embeds `collector.ps1` in the **WinUpd WIN** template
   section. No client-side staging or deployment package is required.
2. The collector reads history in bounded pages, uses linear `List[object]`
   collection and emits a complete report with a UUID, row count and stable
   event identities.
3. The backend rejects legacy, partial, mixed, duplicate, oversized or failed
   reports without destroying the last good snapshot.
4. The hourly `winupdateIngest` automation applies valid reports. A scoped,
   strongly permissioned and throttled manual ingest endpoint is also available.
5. GET endpoints are read-only: they never trigger fleet ingestion sweeps.

New data appears after the next agent inventory **and** the next hourly worker
pass, or immediately after an authorized manual ingest.

## Production hardening

- Complete 17-field validation, canonical UUID/decimal/hex values and real
  UTF-8 byte budgets; oversized values are rejected, never silently truncated.
- Stable `(asset, event_id)` upserts, tombstones, first-seen preservation and
  bounded retention cleanup. Identical report + inventory timestamp is a
  zero-write no-op.
- Section-generation tracking closes the timestamp-first collection race in
  which an old report could otherwise be marked fresh. Core’s non-atomic
  section replacement remains an upstream limitation; mixed reports are
  rejected, but no extension can make that core operation fully atomic.
- Per-asset row locking, keyset reads/writes, bounded batches and an
  extension-owned owner-token/heartbeat worker claim. Contention never uses or
  overwrites core `Scheduler.last_execution` as a mutex.
- Asset-scoped authorization on every endpoint and export, present-only item
  reads, deterministic ordering and pagination validated before data queries.
- Streaming CSV exports with spreadsheet-formula protection (`=`, `+`, `@`
  and leading tab/CR/LF are neutralized; a bare leading `-` is legitimate data
  and stays untouched). Support URLs are restricted to HTTP(S).
- Server-side Datatables, request abort/generation handling, bounded retries,
  complete filtered exports and a fail-closed synthetic asset tab that
  composes with other extensions such as pkgmgr.
- The dashboard shows a dismissible update notice when a newer release
  exists on GitHub, linking straight to it (installed version from the
  extension registry; GitHub check is cached for an hour and fails
  silently when offline).
- A **Settings** tab (version + deployment diagnostics + links). Its
  **Version & updates** card reports the backend version
  (what the application server actually loaded), the console version of the
  bundle in the browser (`lib/version.js`, kept in step with `extension.json`
  by a test) and the latest GitHub release, with a **Check for updates**
  button that bypasses the one-hour cache. The card names the failure
  modes that a version number alone cannot, direction-aware: *backend reports
  nothing* (files updated, server not restarted), *console newer than
  backend* (same cause, caught earlier) and *backend newer than console*
  (stale frontend bundle in the browser - redeploy the frontend files and
  hard-refresh, restarting the app server cannot help) - which is how a
  half-finished deployment becomes visible instead of silently serving stale
  code.
- The same tab shows the three core knobs that decide whether an on-demand
  action ever runs (deployment enabled, agent inventory frequency, command
  execution timeout) and warns when a value is set so low that a Windows
  Update install will be aborted by the agent — the exact situation that
  leaves an action sitting at "pending" with no explanation.
- The asset-detail tab is injected only for users holding the winupdate view
  permissions (sync cache fast path, authoritative `myaccount` recheck on a
  cache miss, fail closed) and survives out-of-order base/categories
  responses: a categories response that arrives before the asset-base
  response waits for it (bounded) instead of losing the tab.
- The worker evaluates its candidate asset list once per pass instead of
  re-running the section/state subqueries per chunk.
- Re-running `winupdate_setup` never resets an administrator's scheduler-row
  changes (active/recurrence); schedule fields are set only on creation.
- Console locale loading retries once per locale so a transient fetch failure
  does not leave raw i18n keys in the menu for the whole session.

## Installation

Requirements: an OCS Inventory NG 3.x backend and console, default Windows
templates, and the v3 Dart agent on Windows machines. The collector targets
Windows PowerShell 5.1; nothing is installed on the client.

### Installer (recommended)

```bash
git clone https://github.com/devilAPI/ocs-winupdate-v3.git
cd ocs-winupdate-v3
source /path/to/your/ocs-env.sh
./install.sh --dry-run
./install.sh
```

The installer auto-detects non-standard layouts and supports explicit
`--backend`, `--python`, `--console`, `--extensions-dir`, `--env-file` and
`--systemd-unit` overrides (or their `OCS_*` environment equivalents).

**APT/distro layouts** are supported: venvs under
`/usr/lib/ocsinventory-backend/venv` (and siblings) are probed, env-style
shebangs (`#!/usr/bin/env python3`) in wrapper scripts resolve through
`PATH`, the console may be a built SPA with `extensions/` directly (no
`public/` — `--console` accepts the root or the extensions folder itself),
and `--env-file /usr/share/ocsinventory-backend/.env` (auto-probed in common
locations) supplies the DB credentials before any Django settings are
loaded. Python discovery failures print every candidate tried.

**Post-install restart prompt.** On interactive runs the installer lists every
systemd unit that verifiably belongs to this backend and asks `Restart these
services now so the new code is loaded? [y/N]`. Ownership means `ExecStart`/
`WorkingDirectory`/`Environment` references the backend or its venv — or a
config file referenced by `ExecStart` does (uwsgi `--ini` with
`chdir =`/`virtualenv =`, uwsgi emperor directories, gunicorn configs). This
covers `manage.py runserver` units and WSGI servers such as uwsgi/gunicorn.
`--probe-unit UNIT` prints whether a unit is detected and which source
matched (diagnostic, changes nothing).
`y` restarts only those verified units; anything else prints the usual manual
restart note. Unattended runs (`--yes` or no TTY) never restart anything that
was not explicitly requested via `--restart` / `--restart-unit UNIT` — and
units that cannot be proven to belong to this backend are never touched.

**Upgrades require a maintenance window.** Stop application writers, then run:

```bash
./install.sh --maintenance-confirmed
```

`OCS_MAINTENANCE_CONFIRMED=1` is the environment equivalent. This attestation
is required because the identity backfill and unique constraint must not run
against concurrent old/new writers. Fresh installations do not need it.

Safety properties:

- Private `mktemp` backups, verified file copies, streamed database snapshots,
  schema signatures, migration targets, registry/enablement, permissions,
  scheduler row and only the WinUpd-owned Section/Field rows.
- Recovery reverses only WinUpdate migrations, restores data and files, and
  verifies the result. It refuses unknown schemas, incomplete backups and
  non-transactional-DDL upgrades instead of guessing.
- Core manifest sync is emulated read-only; a run that would create/update
  another extension’s registry row is refused.
- Recovery never intentionally cascades through shared inventory/history:
  if dependent records exist, automated deletion stops for manual recovery.
- Automated recovery is refused for snapshots over 256 MiB to avoid unbounded
  memory use; the preserved snapshot remains available for manual recovery.
- `--restart` accepts only a verified backend runserver or an explicit,
  ownership-checked systemd unit. Failed kills are fatal and a new process is
  required. Post-restart failure stops that exact target before DB recovery.
- `OCS_HEALTH_URL` enables a hard-bounded HTTP check. Configure
  `OCS_HEALTH_TOKEN` or `OCS_HEALTH_TOKEN_FILE`; credentials never appear in
  argv/logs, redirects are not followed and URL query/fragment data is redacted.
  `OCS_HEALTH_ALLOW_UNAUTHENTICATED=1` is an explicit opt-out.

Only runtime frontend files (`plugin.js`, `components/`, `lib/`, `locales/`)
are deployed; repository tests and Node metadata are not published into the
console’s public directory.

### Manual installation

```bash
cp -r winupdate/backend/winupdate /opt/ocs-backend/extensions/winupdate
cd /opt/ocs-backend
python manage.py extensions install winupdate --noinput --enable
python manage.py winupdate_setup
# Restart the application workers to mount routes, then deploy the frontend:
cp -r winupdate/frontend/winupdate/plugin.js <console>/public/extensions/winupdate/
cp -r winupdate/frontend/winupdate/{components,lib,locales} <console>/public/extensions/winupdate/
```

Ensure the core automation runner is operating so the hourly scheduler row
created by `winupdate_setup` executes.

### Upgrade identity note

Version 1.0.6 stored local timestamp strings; the current collector emits UTC
ISO timestamps. `EVENT_ID` includes the date, so the **first** valid new report
is a one-time identity-epoch boundary: old-identity rows are replaced and
`first_seen` can reset once. Subsequent reports have stable identities and
preserve `first_seen`. Legacy/partial reports are rejected without deleting
the last good snapshot.

## Usage

- **Console page** `/winupdate` (menu entry *WinUpdate*): tabs **Dashboard →
  Machines → History → Actions → Settings**, permission-filtered and
  deep-linkable via `?tab=`.
- **Dashboard**: fleet counts, status distribution pie, top missing updates,
  recent failures, and a dismissible notice when a newer GitHub release
  exists.
- **Machines / History**: server-side tables with sorting, filters and
  complete filtered CSV exports; machine names link to the asset detail page.
- **Actions**: pick machines, choose *scan* or *install*, confirm — the
  extension creates a namespaced core deployment package and tracks
  per-machine results. Actions execute on the agent's next contact.
- **Settings**: the shared **Version & updates** card (backend / console /
  latest release, *Check for updates*), read-only core deployment diagnostics
  that explain pending actions, and project links.
- **Asset detail**: Windows assets get a native **Windows Update** tab.

## API

Endpoints live under `/winupdate/` at the backend root (the extension’s
`django_app` name; a deployment may add its own outer prefix):

| Endpoint | Method | Purpose |
|---|---|---|
| `dashboard/` | GET | Counts, status distribution, recent failures and a bounded machine page |
| `machines/` | GET | Machine state with asset filter, search, ordering and limit/offset pagination |
| `items/` | GET | Present update history with asset/KB/status/source filters, search and ordering |
| `machines/export/` | GET | Complete filtered machine CSV |
| `items/export/` | GET | Complete filtered history CSV |
| `ingest/` | POST | Immediate scoped ingestion of one asset; expected report errors return 409 |
| `actions/` | GET | Action history with per-action success/pending/error result summary |
| `actions/` | POST | Create a scan/install action: `{kind, asset_ids}` (max 50 visible assets, throttled) |
| `actions/{id}/` | GET | Single action with its result summary |
| `settings/` | GET | Read-only diagnostics: extension version, core deployment knobs, agent frequency (any authenticated user; no inventory data) |
| `actions/{id}/` | DELETE | Delete the action and only the `WinUpd ` deployment package it created |

List pages default to 100 rows and are capped at 1000. Dashboard machines have
next/previous links. Pagination is capped at 1000 rows; offsets above
1,000,000 and malformed dashboard pagination are rejected before data queries.
Machines requires the state view permission, History the item view permission,
and Dashboard both. Ingest additionally requires the appropriate add/change/
delete permissions and is throttled.

## Performance evidence

Measured on the isolated test database; see
[`tests/performance/README.md`](tests/performance/README.md) for tables,
benchmarks and limitations.

- At 10, 100 and 500 assets, reads stayed at **2 Machines queries, 2 Items
  queries and 4 Dashboard queries**. The legacy 500-asset path used 504/505
  queries for Machines/Dashboard.
- At 5,000 rows, the largest create statement fell from **2.08 MB to 31.95 KB**.
  Peak traced allocation fell from 24.21 MB to 12.06 MB. Total O(N) write time
  did **not** improve; the documentation does not claim otherwise.
- The collector’s isolated 6,000-row copy improved from 506.63 ms to 9.87 ms,
  but real Win11 runtime is dominated by required `Get-HotFix` and AutoUpdate
  COM I/O. No end-to-end “50×” claim is made.

Request throttles use Django’s cache. With the default `LocMemCache`, limits
are per process; configure a shared cache when fleet-global limits are required.
Driver cursor buffering and deep-OFFSET plans must be checked on the production
database rather than inferred from SQLite.

## Testing

```bash
# Backend: 128 tests (run in an isolated OCS environment)
python -m pytest extensions/winupdate -q

# Frontend: 146 tests
cd winupdate/frontend/winupdate && npm test

# Collector: 109 function checks + 172 full-script checks + independent output verification
pwsh -File tests/collector/test_functions.ps1
pwsh -File tests/collector/test_script.ps1 -OutDir /tmp/winupdate-collector-out
python tests/collector/verify_outputs.py /tmp/winupdate-collector-out

# Installer: 93 lifecycle/security tests + 4 adversarial health checks
bash installer/tests/run_self_tests.sh
python installer/tests/health_security_tests.py

# Optional current performance benchmark (isolated DB only)
pytest -s tests/performance/current_scaling.py
```

The exact final collector was also executed twice on the Windows 11 test
machine: both runs emitted 80 valid rows (78 history + 2 hotfix), empty
`ERROR`, independently recomputed event IDs and 80/80 stable identities across
reports. Collector tests use mocked COM/registry probes; the real Windows run
is separate.

### Shared-rig verification

The release was deployed through `install.sh` on the shared PostgreSQL rig and
checked end to end:

- A fresh isolated LXC testbed passed **127/127 backend tests** with no
  migration diff; the deployed backend also passed Django’s system check.
- Two distinct real Win11 agent reports each contained 80 valid rows with empty
  `ERROR`. Independent recomputation matched **80/80 event IDs**, all 80 IDs
  were stable across reports, and the second ingestion preserved **80/80
  `first_seen` values** without duplicates or tombstone growth.
- The claimed worker processed the first report, processed zero assets on an
  immediate fresh rerun, and released its claim. Manual ingest returned HTTP
  200 with 80 present rows.
- Real browser checks passed **17/17 asset-tab switches**, including repeated
  Windows Update ↔ Package managers switches, with no white screen or page
  errors. Dashboard, Machines, History, filters and both CSV downloads passed;
  the final history export contained all 80 rows.
- Linux asset 4 rendered no WinUpdate tab or mount and made **zero WinUpdate
  backend API calls**. Only asset 3 has WinUpdate state/items. pkgmgr and the
  pre-existing winget folders remained intact, and both enabled extensions
  stayed healthy.

The rig has no core automation daemon, so the active hourly scheduler row and
direct worker execution were verified, but **wall-clock hourly triggering was
not**. PostgreSQL `EXPLAIN` plans and production-driver fetch/buffering behavior
also remain deployment-specific measurements, not claims made by this project.

The v1.1.1 review fixes were verified with the in-repo suites (frontend
110/110 Node tests, collector/report contract checks, Python/JS syntax and
compile checks); the rig was unreachable during that pass, so the backend
pytest suite and live browser verification for v1.1.1 specifically were not
re-run. All v1.1.0 rig evidence below applies to the unchanged ingestion,
worker-claim and export architecture.

## Compatibility and limits

- OCS Inventory NG **3.x**, Django/DRF backend and Vue console; not OCS 2.x or
  the legacy Perl agent.
- Windows clients supported by the v3 agent with Windows PowerShell 5.1.
- The installer upgrade and runtime flows were verified on PostgreSQL.
  Installation on backends without transactional DDL (for example MySQL) is
  refused for upgrades; fresh installation remains available. MySQL cursor
  buffering and production query plans are not claimed as verified.
- Non-standard paths are supported through explicit installer overrides.
  Unsupported core models, uncertain registry state or uncertain schema state
  fail closed with a manual-recovery message.
- The history KB filter uses a case-insensitive match (`kb__iexact`), which
  cannot use the plain btree index on very large tables. Accepted at current
  scale; re-evaluate (normalized column or trigram index) if item tables grow
  past the millions of rows.
- Actions (scan/install) execute on the agent's **next contact** — there is no
  instant push. Each action is bounded to 50 machines; the install mode
  installs **all** applicable updates (no per-KB selection in v1.3.0). A
  required reboot after an install is reported in the action log; the machine
  shows `pending reboot` at its next inventory. The action runner needs
  reachability of the machine's configured Windows Update service (or
  Microsoft Update endpoints); on isolated networks point the machines at a
  WSUS first.

## Localization

- Console locales: **English, French, German** (`locales/{en,fr,de}.json`),
  complete and parity-checked by a test; the collector/agent side reports
  language-neutral data.
- Keys live under one root namespace (`winupdate.*`), descriptive
  `snake_case`, `{name}` interpolation — the suite-wide convention recorded
  in [`STYLEGUIDE.md`](STYLEGUIDE.md). Shared strings ("Check for updates",
  "Settings", "Version & updates") use identical wording across the suite.
- To add a language: copy `locales/en.json`, translate, register the code in
  `plugin.js`'s locale list.

## Extension suite

This extension is part of a three-extension suite for OCS Inventory v3 that
shares one design system, one Settings/Version-&-updates experience and one
backend architecture (see [`STYLEGUIDE.md`](STYLEGUIDE.md)):

- [**ocs-runschedules**](https://github.com/devilAPI/ocs-runschedules) —
  manual triggering of automated actions (schedules) with run audit.
- [**ocs-pkgmgr**](https://github.com/devilAPI/ocs-pkgmgr) — package manager
  inventory, deployment and update management for all package managers.

## Releases

| Tag | Highlights |
|---|---|
| `v1.6.1` | Version card: the backend/console mismatch hint is now direction-aware — a backend newer than the console (stale frontend bundle in the browser) tells the operator to redeploy the frontend files and hard-refresh instead of wrongly blaming the application server |
| `v1.6.0` | Suite unification: shared `VersionUpdatesCard` component extracted from the Settings tab (vendored identically across the suite, `STYLEGUIDE.md` §4.2), `STYLEGUIDE.md` added, README aligned to the suite skeleton (Usage, Localization, Extension suite), Machines tab gains sorting on pending reboot / service state / updates known / failed updates |
| `v1.0.0` | Initial v3 collector, ingestion, API and Vue module |
| `v1.0.1` | Per-asset authorization and URL hardening |
| `v1.0.2` | Scoped ingest and data migration |
| `v1.0.3` | PR-review correctness polish |
| `v1.0.4` | Failsafe installer |
| `v1.0.5` | Asset-detail tab and Machines-tab fixes |
| `v1.0.6` | Stable core-rendered asset tab |
| `v1.1.0` | Complete-report upserts, hourly worker, server-side tables/exports, race fixes, measured scaling and hardened recovery |
| `v1.1.1` | Whole-repo review fixes: asset-tab permission gating, base/categories response-order race, single-pass worker candidates, scheduler-row preservation, CSV `-` policy, locale retry |
| `v1.2.0` | Dashboard redesign + Top 10 missing updates chart; installer: apt/distro layout support (env-file, distro venvs, built-SPA console), verified restart prompt + uwsgi/gunicorn unit detection, route smoke check |
| `v1.3.0` | On-demand actions: scan/install selected machines via core deployment packages (new Actions tab, `WinupdAction` model + throttled action API, `winupd-action.ps1` runner, update-notice banner on the dashboard) |
| `v1.3.1` | Installer hardening: restarts that cannot be performed/verified no longer roll back a completed install (SysV/forking units like the Debian uwsgi wrapper are accepted); deterministic snapshot ordering (no more false "content differs" in recovery) + JSON-column snapshot support; systemd unit ownership no longer overmatches `/usr` units on system-python backends; bounded interactive restart prompt. Frontend: the core "No inventory data available" fallback is hidden in the asset tab at any wrapper depth (Vue rewrites the pane class; the rule now keys on the data attribute) |
| `v1.4.0` | Update-check logic aligned with the sibling pkgmgr extension: shared `fetchLatestRelease({ force })` lookup, a Version & updates card on the dashboard (backend / console / latest release, manual cache-bypassing check) and a console-version test that keeps `lib/version.js` in step with `extension.json` |
| `v1.5.0` | Settings tab: version/update card moved there from the dashboard (backend/console/latest + manual check), plus read-only core deployment diagnostics (`GET /winupdate/settings/`) that explain pending actions — deployment disabled, agent frequency, execution timeout too short for installs — and a links card |

## Project layout

```text
install.sh                         # detected-layout installer and recovery
installer/                         # snapshot, recovery, health and probes
winupdate/
├── backend/winupdate/             # Django app, worker, migrations and tests
│   ├── collector.ps1
│   ├── ingestion.py / worker.py
│   ├── models.py / views.py / urls.py
│   └── management/commands/winupdate_setup.py
├── frontend/winupdate/            # Vue module and Node tests
│   ├── plugin.js
│   ├── components/ / lib/ / locales/
│   └── tests/
tests/
├── collector/                     # real-collector mocked and identity tests
├── contract/                      # cross-language EVENT_ID references
└── performance/                   # baseline + current measured benchmarks
v2-plugin/                         # original plugin, kept for reference
```

## Credits

Rewrite of the classic v2 `winupdate` plugin, originally written by
**Guillaume Priou** and **Gilles Dubois**, with contributions from
**Léa Droguet** and **Charlène Auger**. See `v2-plugin/` for the original code.

## License

[GPLv2](LICENSE) — same license as the original v2 plugin and OCS Inventory NG.
