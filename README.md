<div align="center">

# ocs-winupdate-v3

**Windows Update inventory for [OCS Inventory NG 3.x](https://www.ocsinventory-ng.org/)**
Know the patch state of every Windows machine in your fleet — update history,
result codes, last scan, pending reboots — as a native v3 extension.

[![OCS Inventory 3.x](https://img.shields.io/badge/OCS%20Inventory-3.x-blueviolet)](https://github.com/OCSInventory-NG/OCSInventory-Server-Backend-Rework)
[![Version](https://img.shields.io/badge/version-1.0.3-blue)](#releases)
[![License: GPLv2](https://img.shields.io/badge/license-GPLv2-green)](LICENSE)
[![Backend](https://img.shields.io/badge/backend-Django%20%2B%20DRF-092e20)](https://www.django.com/)
[![Frontend](https://img.shields.io/badge/frontend-Vue%203-42b883)](https://vuejs.org/)
[![Tests](https://img.shields.io/badge/tests-25%20passing-brightgreen)](#testing)

*Django + DRF backend · Vue 3 console module · zero client-side staging · zero core modifications*

</div>

---

## Why

Windows Update reporting in OCS traditionally meant the old v2 plugin
mechanism: a Perl/PHP-era contraption with XML section parsing, a separate
PHP console page and hand-maintained hooks. **WinUpdate is that plugin,
rebuilt from scratch for the OCS v3 extension system** — same data, modern
architecture, none of the legacy machinery.

For every Windows machine in your fleet you get:

| What | Details |
|---|---|
| **Update history** | KB number, title, date, operation, human-readable *and* raw result code (1–5), support URL, description |
| **Machine state** | Last successful scan, last successful install, pending-reboot flag, `wuauserv` service state |
| **Hotfixes** | Installed hotfixes that never made it into the update history (`Get-HotFix` gap) |
| **Fleet dashboard** | Status distribution (succeeded / failed / in-progress…), machines pending reboot, recent failures |

And everything is queryable through a clean REST API.

## How it works

No scripts to stage on clients, no bootstrap deployment packages, no
scheduled tasks. The collector rides the v3 template system:

```
 Windows agent (Dart)                OCS server (Django)
┌───────────────────────────┐        ┌─────────────────────────────────┐
│ inventory cycle           │        │                                 │
│  └─ template section      │  PUT   │ asset.InventorySection rows     │
│      'WinUpd WIN' (PW/JSON)──────▶│        │                        │
│       └─ collector.ps1    │        │        ▼  ingestion.py          │
│          (embedded        │        │  WinupdState / WinupdItem      │
│           base64, runs    │        │   (extension's own tables)     │
│           update-history  │        │        │                        │
│           COM + Get-HotFix)       │        ▼                        │
└───────────────────────────┘        │  /api/winupdate/*   ▶ Vue UI   │
                                     └─────────────────────────────────┘
```

1. `winupdate_setup` embeds the PowerShell collector into the **`WinUpd WIN`**
   template section as a base64 payload — the agent decodes and runs it with
   `powershell.exe -Command` at every inventory cycle (120 s default timeout,
   no files written to the client).
2. The agent reports the rows through the normal template-inventory channel.
3. The extension ingests them into its own tables — transactionally,
   staleness-gated (a machine is re-ingested only when its inventory changed).
4. The console and API read from the extension tables. Nothing core is touched.

## Features

- 🖥️ **Console UI** — *Windows Update* menu entry with a dashboard
  (stat cards, status pie via apexcharts, recent failed updates), a machines
  table, and a full update-history view with KB / status / machine filters.
  A native "Windows Update" tab on Windows machines' asset detail pages
  (rendered by core from an extension-provided category, with content delivered
  through the extension slot and Vue Teleport - no core files modified;
  non-Windows machines keep their tab bar untouched).
- 🌍 **i18n** — English, French, German (easy to extend).
- 🔐 **Authorization done right** — every endpoint enforces OCS's per-asset
  scope (`AssetScopeMixin`): a permission-scoped operator only ever sees
  machines they may already see in the console. No existence oracles, scoped
  lazy sweeps, scoped dashboards.
- 🛡️ **Hardened ingest path** — agent-supplied support URLs are reduced to
  http(s) schemes (stored-XSS defense, mirrored in the frontend), field
  lengths capped, snapshot replacement atomic.
- ⚡ **Built for fleets** — pagination-following tables, staleness-gated
  ingestion (no per-request full-fleet sweeps), indexed queries.
- 📦 **Self-contained** — one folder, own migrations, own permission models;
  nothing outside the `winupdate` namespace is ever modified.

## Installation

Requirements: an OCS Inventory NG 3.x server (backend + console) with the
default Windows templates loaded, and the v3 Dart agent on Windows machines
(nothing to install on the clients).

### One-shot installer (recommended)

```bash
git clone https://github.com/devilAPI/ocs-winupdate-v3.git
cd ocs-winupdate-v3

# run in the OCS server's environment (the env your app server uses):
source /path/to/your/ocs-env.sh        # env file / venv activate / ...
./install.sh                           # or: ./install.sh --dry-run first
```

The installer is built for *existing, possibly non-standard* installations:

- **Auto-detects** the backend root, the OCS venv python, the `EXTENSIONS_DIR`
  (read live from Django settings) and the console's `public/extensions` —
  every one of them overridable: `--backend`, `--python`, `--console`,
  `--extensions-dir`, or the `OCS_BACKEND_DIR` / `OCS_CONSOLE_DIR` /
  `OCS_PYTHON` environment variables.
- **Fails safe**: DB-connection preflight before touching anything, timestamped
  backup of any previous installation, automatic **rollback on failure**,
  `.installed` marker preserved on upgrades, write-permission checks.
- **Idempotent**: re-running it is an in-place upgrade (`winupdate_setup` is
  idempotent; `extensions install` re-applies migrations cleanly).
- **`--restart`** restarts the detected app server (dev `runserver` with the
  same command line, or a systemd unit matching `ocs*`); without it you get
  clear instructions instead.
- **`--dry-run`** prints the full plan and changes nothing.
- Never touches anything outside the `winupdate` namespace.

### Manual install

```bash
# 1. backend: copy the extension app into the server's extensions dir
cp -r winupdate/backend/winupdate /opt/ocs-backend/extensions/winupdate

# 2. register, migrate, enable, provision the template section
cd /opt/ocs-backend
python manage.py extensions install winupdate
python manage.py extensions enable winupdate
python manage.py winupdate_setup

# 3. restart the app server so the new routes are mounted
#    (dev runserver: kill + start · production: restart WSGI/ASGI workers)

# 4. frontend: copy the module into the console's public extensions dir
cp -r winupdate/frontend/winupdate <console>/public/extensions/winupdate
```

Agents pick the section up on their **next inventory run** — nothing else to
do. `winupdate_setup` is idempotent and safe to re-run after every extension
upgrade (it refreshes the embedded collector).

<details>
<summary><strong>Upgrading / model changes</strong></summary>

The shipped migrations apply automatically on `extensions install`. If you
modified the models yourself, generate migrations **on the server** (it has
the DB environment) and commit them with the code as one atomic step:

```bash
python manage.py makemigrations winupdate
cp /opt/ocs-backend/extensions/winupdate/migrations/*.py <your-checkout>/winupdate/backend/winupdate/migrations/
```

Data migrations ship too: `0002` strips pre-1.0.1 non-http(s) support URLs
from stored rows.
</details>

## API

All endpoints live under `/api/winupdate/` (or your deployment's API prefix +
`winupdate/`), use the standard token auth, and require the extension's
model permissions (`winupdate_view_winupdstate` / `winupdate_view_winupditem`).

| Endpoint | Method | Purpose |
|---|---|---|
| `dashboard/` | GET | Aggregates: machines, reboot-pending count, status distribution, recent failed updates |
| `machines/` | GET | Per-machine state (filterable by `?asset=`, ordering) |
| `items/` | GET | Update history (filters: `?asset=`, `?kb=`, `?status=`, `?source=`, search, ordering) |
| `ingest/` | POST | Force re-ingestion of one asset's section data (admin/debug) |

**Per-asset authorization is enforced on every endpoint.** A user restricted
to a machine group receives empty results for everything outside their scope —
including filtered queries and the ingest endpoint (identical 404 for
"doesn't exist" and "not yours").

## Security notes

- All endpoints enforce the core per-asset authorization (`AssetScopeMixin` /
  `visible_asset_ids_for`) — scoped users see scoped data, scoped sweeps, no
  existence oracles.
- Agent-supplied URLs are scheme-filtered at ingestion (`http`/`https` only);
  the frontend additionally refuses to bind non-http(s) strings to `href`
  (two-layer stored-XSS defense).
- Ingestion is transactional: a machine's snapshot is replaced atomically or
  not at all.
- ⚠️ **Operational awareness:** the `WinUpd WIN` template section executes
  PowerShell on every Windows agent at inventory time. That is the OCS v3
  template system working as designed — but it means *anyone who can edit
  template sections has fleet code execution*. Restrict template-edit
  permissions accordingly and monitor section changes.

## Testing

25 tests cover ingestion semantics, setup idempotency, per-asset
authorization (scoped users, hidden-machine filters, ingest scoping),
URL-scheme hardening, the data migration, and malformed-input handling:

```bash
# inside the OCS server environment, with the extension installed:
python -m pytest extensions/winupdate -q
```

The extension was verified live against a Windows 11 machine on a real OCS 3.x
server (48 updates reported, mixed succeeded/failed history, hotfix gap
covered, scoped-operator authz probe).

## Compatibility

- OCS Inventory NG **3.x** (Django backend, Vue console, Dart agent) —
  not compatible with 2.x servers or the legacy Perl agent.
- Windows clients: anything the v3 agent supports (Windows 10/11, Server)
  with Windows PowerShell 5.1 (the section invokes `powershell.exe`).
- PostgreSQL / MySQL backends (no database-specific SQL used).

## Releases

| Tag | Highlights |
|---|---|
| `v1.0.0` | Initial production-ready release: collector, ingestion, API, Vue module, i18n |
| `v1.0.1` | Security hardening: per-asset authz on viewsets + dashboard, URL scheme filtering |
| `v1.0.2` | Scoped ingest endpoint & sweeps, data migration 0002 (URL strip) |
| `v1.0.3` | PR-review polish: malformed-param 500 fix, PageHeader props, locale keys, dead-code removal |
| `v1.0.4` | Failsafe installer for existing OCS v3 installations |
| `v1.0.5` | Asset-detail tab, Machines-tab fix, simplified update history |
| `v1.0.6` | Stable core-rendered asset tab using the pkgmgr pattern and Vue Teleport |

## Project layout

```
install.sh                       # failsafe installer/upgrade script
winupdate/
├── backend/winupdate/           # Django app (deployed as extensions/winupdate)
│   ├── collector.ps1            # the PowerShell collector (embedded base64)
│   ├── models.py                # WinupdState, WinupdItem
│   ├── ingestion.py             # template-section rows -> extension tables
│   ├── views.py / urls.py       # DRF endpoints (asset-scoped)
│   ├── serializers.py
│   ├── management/commands/winupdate_setup.py   # template provisioning
│   ├── migrations/              # 0001 initial + 0002 URL strip
│   └── tests/                   # 25 pytest tests
├── frontend/winupdate/          # Vue module (deployed to public/extensions/)
│   ├── plugin.js                # extension entry point
│   ├── components/              # page, dashboard, machines, history, asset tab
│   └── locales/                 # en / fr / de
└── v2-plugin/                   # the original v2 plugin, kept for reference
```

## Credits

Rewrite of the classic v2 `winupdate` plugin, originally written by
**Guillaume Priou** and **Gilles Dubois**, with contributions from
**Léa Droguet** and **Charlène Auger** — see `v2-plugin/` for the original
code and its history.

## License

[GPLv2](LICENSE) — same license as the original v2 plugin and OCS Inventory NG.
