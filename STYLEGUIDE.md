# OCS v3 Extension Suite — Shared Style Guide

> **Status: v1 — decisions resolved (2026-12-29).** Prepared from a read-only
> survey of all three extensions; the open decisions of the draft (§9) were
> resolved by adopting the recommended option in each case. The identical file
> must be committed to all three repos; the runschedules and pkgmgr agents
> apply §9's decisions on their side (pkgmgr's winget-leftover cleanup, D11,
> remains a prerequisite per the unification prompt §1). Any future change to
> a shared convention lands in all three repos in the same change set (§10).

Surveyed baselines:

| Extension | Repo | Version surveyed | Notes |
|---|---|---|---|
| WinUpdate | `devilAPI/ocs-winupdate-v3` | 1.5.0 | Reference for Settings tab, Version & updates card, hardening conventions |
| RunSchedules | `devilAPI/ocs-runschedules` | 1.0.2 | No Settings tab; custom tables; core-page DOM injection |
| PkgMgr | `devilAPI/ocs-pkgmgr` (master) | 1.5.0 | Design baseline in intent; winget-only leftovers still present (see §9) |

---

## 1. Suite identity

- Three independent, separately installable/removable native OCS v3 extensions.
  Never merge them; never modify OCS core.
- Each extension keeps its own Django app name, URL namespace, table prefix,
  frontend global (`window.OCS_EXTENSIONS["<app>"]`), i18n root key, and
  `Extension <Name>` package namespace. Shared conventions live in this
  document and in identically vendored `lib/` files, not in shared code
  dependencies between repos.
- Cross-links: each README gains an **"Extension suite"** section naming and
  linking the other two repositories.

## 2. Native OCS integration (hard rules)

**[CONVENTION]** All three already comply; keep it that way.

- Pages, menu entries and asset-detail tabs register through the official
  extension frontend API (`api.addRoute`, `api.addMenuItem`,
  `api.registerSlot`, core `AppLayout`, `requireAuth`). No parallel UI shells,
  no own side navigation, no custom frames.
- Data stores against core models via documented FK patterns
  (`InventoryBase`, core `Package`/`Result`/`DeploymentAction`/`Scheduler`/
  `History`, template sections). No extension-owned clones of core entities.
- Everything that executes on machines goes through the core deployment
  engine; everything scheduled goes through core automated actions and the
  `automation` management command; ingestion arrives through the
  Template/custom-data (inventory section) system.
- Permissions: core profile/permission system on every route and endpoint
  (`DefaultModelPermissions` + explicit permission checks +
  `AssetScopeMixin`/`visible_asset_ids_for()` for per-asset scope). No
  extension-local user/role concepts.
- Look and feel: copy core patterns exactly (page headers, tab bars
  (`nav nav-tabs`), status badges, empty states, pagination, toasts). Where
  this guide and core conflict, **core wins** and the conflict is recorded
  here.
- Known fragile integrations (all three currently have one; minimize and
  document): asset-detail tab injection and core-page button injection rely
  on HTTP interceptors / DOM observation because core exposes no slot there.
  Any new such integration requires a written justification in the repo's
  `docs/FINDINGS.md`.

## 3. Frontend design system

### 3.1 Entry point and registration **[CONVENTION]**

All three already follow this pattern (`plugin.js`):

- Classic-script IIFE, no static imports; modules loaded via
  `api.importModule()`; complete every failure-prone import **before**
  touching core registries.
- Locales `en`, `fr`, `de` loaded via `api.mergeI18n()`; one failed locale
  must not disable the extension (bounded retry, then log-and-continue).
- One route `/<app>` with `meta: { layout: AppLayout, requireAuth: true }`,
  one header menu item, optional `inventory.asset.detail.afterAccountInfo`
  slot registration.

### 3.2 Page layout and tabs **[CONVENTION]**

- Page shell component (`<Ext>Page.js`): permission-gated tabs as local
  component state, deep-linkable via `?tab=`, unauthorized tabs filtered out,
  first authorized tab activated. All three already do this.
- Tab order convention: **Dashboard → data tables → actions/jobs → Settings**.
  - WinUpdate: Dashboard, Machines, History, Actions, Settings ✔
  - PkgMgr: Dashboard, Machines, Installed packages, Search & deploy, Jobs,
    Schedule, Repositories, Settings ✔
  - RunSchedules: Schedules, History — **gap: no Dashboard, no Settings tab**
    (decision D9 adds the Settings tab).
- Every extension has a **Settings tab** as the last tab.

### 3.3 Tables **[DECIDED — §9 D1]**

Current state: WinUpdate uses the core `Datatable` in true server-side mode
(`server-side`, `server-total-rows`, `change-query`, abort/generation gates,
one request per page). PkgMgr uses core `Datatable` only in client-side
accumulation mode plus hand-written HTML tables elsewhere. RunSchedules uses
hand-written Bootstrap tables with custom pagination everywhere.

Baseline (decision D1): one shared table approach built on
the **core `Datatable` in server-side mode** for every fleet-sized list:
identical column-header styling, sort indicators, row hover, action-button
placement (`cell(firstActions)` slots, never shadowed `cell(actions)`),
pagination, loading and empty states. Small bounded lists (single-asset
detail panes) may use plain tables.

Shared table query_state helpers (vendored identically in each extension's
`lib/tableQuery.js`): deterministic query state, `sameQuery` dedup, page
reset on filter change, stable param key order, `LatestRequestGate`
abort/generation protection and bounded retry for transient 429/5xx
(`lib/request.js`).

### 3.4 Asset links **[DECIDED — §9 D2]**

Current state: WinUpdate renders a `router-link` to `/inventory/asset/<id>`
(`btn btn-sm btn-outline-primary`). PkgMgr has three different behaviors
($router.push, filter-only anchors, plain text). RunSchedules has none.

Baseline (decision D2): one shared link component/pattern per extension,
vendored identically: every clickable asset (name, ID) navigates to
`/inventory/asset/<id>` with identical styling, hover/focus state and context
preservation, on dashboards, tables, drill-downs and detail panes alike.

### 3.5 Buttons, modals, drawers, toasts, empty states **[DECIDED — §9 D3]**

- Primary/secondary/destructive buttons, icon buttons and row-action menus:
  one shared pattern per extension with identical sizing, spacing, icons and
  disabled/loading states. Use core Bootstrap classes; no per-extension CSS
  islands, no external CDNs.
- Confirmation modals: one Vue implementation per extension, vendored
  identically. RunSchedules currently carries a second plain-DOM duplicate
  (`lib/corePageModal.js`) for its core-page injection — to be consolidated
  (decision D3).
- Destructive actions use typed confirmation where the target is
  security-relevant (RunSchedules pattern).
- Empty states and toasts copy core wording/styling exactly.

### 3.6 Charts **[DECIDED — §9 D4]**

- Charting library: **ApexCharts / vue3-apexcharts** (core-global
  `<apexchart>`), as used by WinUpdate (status pie, top-missing bar) and
  PkgMgr (provider pies, top-20 bar). RunSchedules has no charts.
- Same pie/bar styling and palette across dashboards; drill-down behavior
  (click slice → filtered detail view) identical where charts exist.
- Open detail: exact palette tokens and drill-down targets (decision D4).

### 3.7 Localization **[CONVENTION]**

- `locales/{en,fr,de}.json`, complete in all three languages; parity enforced
  by a test.
- One nested root key named after the Django app (`winupdate.`, `pkgmgr.`,
  `runschedules.`), descriptive **snake_case** keys, `{name}` interpolation.
- No flat keys outside the root namespace (PkgMgr's
  `"category.Package managers"` is a violation to fix).
- Shared strings ("Check for updates", "Run now", "Settings", "Version &
  updates", …) use identical wording in all three extensions; keep a shared
  string table in this guide as wording evolves.
- Core Datatable integration uses `translationkey="<app>."` so column
  headers resolve from the extension's own locale files.

## 4. Settings & updater experience

### 4.1 Settings tab **[CONVENTION]**

Every extension has a Settings tab as the last tab, same card layout:
extension-specific settings cards first, then the **Version & updates**
card, then diagnostics/links cards.

### 4.2 Version & updates card contract **[RESOLVED — single shared implementation]**

The card is one shared implementation, **`components/VersionUpdatesCard.js`**,
vendored identically in all three extensions together with `lib/updateCheck.js`,
`lib/version.js` and `lib/request.js`. It differs between extensions only
through its props and locale strings:

| Prop | Meaning |
|---|---|
| `settings-url` | backend diagnostics endpoint returning `{ installed_version }` (self-fetch mode) |
| `installed-version` | optional; when provided (string, possibly `""`), the card skips its own fetch — the parent already loaded it (single-request mode) |
| `repo-url` | project repository URL (release links) |
| `i18n` | locale key prefix, e.g. `winupdate` (keys `<i18n>.version_*`, `<i18n>.update_available`, `<i18n>.view_on_github`) |
| `extension-name` | display name composed into the card title: "`<extensionName>` — Version & updates" |

Behavior contract (identical in all three):

- `lib/version.js`: `CONSOLE_VERSION` constant, kept in step with
  `backend/<app>/extension.json` **by a test** (all three already have this).
- `lib/updateCheck.js`: browser-side GitHub `releases/latest` lookup;
  numeric `x.y.z` comparison (malformed tags fail closed, no banner);
  **one-hour localStorage cache**; every failure (offline, rate limit,
  timeout, unavailable storage) resolves to `null` silently; manual
  "Check for updates" bypasses the cache and primes it. The check runs in the
  browser on purpose (no server outbound policy; fleet multipliers).
- Backend `settings/` endpoint reports the **actually loaded** backend
  version (deployed `extension.json` first, core extension registry as
  fallback) plus deployment/agent diagnostics.
- Card shows: installed (backend), console, latest versions; **"Check for
  updates"** button; and the failure-mode hints, which are **direction-aware**:
  - *backend reports nothing* (`version_backend_missing`),
  - *console newer than backend* (`version_mismatch`) — files updated, app
    server not restarted,
  - *backend newer than console* (`version_mismatch_console_older`) — the
    browser runs a stale frontend bundle; the hint points at redeploying the
    frontend files and hard-refreshing, not at restarting the app server.
    Together these make half-finished deployments visible instead of silently
    serving stale code.
- Card title: "`<Extension name>` — Version & updates" (via the
  `extension-name` prop).
- Dashboard update notice: **dismissible**, identical behavior in all three
  (decision D5; PkgMgr's banner must be made dismissible).

## 5. Backend architecture

### 5.1 Project structure **[CONVENTION]**

```
<repo>/
├── install.sh                  # failsafe installer (dry-run, staging,
│                               #   backup/rollback, smoke checks, uninstall)
├── README.md                   # skeleton per §7
├── STYLEGUIDE.md               # this file, identical in all three repos
├── docs/                       # FINDINGS.md (core API reconnaissance) etc.
└── <app>/
    ├── backend/<app>/          # Django app: extension.json, apps.py, models.py,
    │                           # serializers.py, views.py, urls.py, services/
    │                           # ingestion/worker/deployment modules,
    │                           # management/commands/, migrations/, tests/
    └── frontend/<app>/         # plugin.js, components/, lib/, locales/, tests/
```

- Management commands named `<app>_setup`, `<app>_cleanup`, plus
  extension-specific ones (`<app>_worker`, `<app>_ingest`, …).
- `apps.py` `ready()` runtime-registers automation task classes in the core
  `automation.tasks` namespace (no core file edits), defensively (a core
  without the automation app must not prevent loading; log loudly).

### 5.2 URL scheme **[CONVENTION]**

- Core mounts the extension's `urls.py` under `/<app>/`; the frontend reaches
  it through `api.http` with the extension base (e.g. `winupdate/machines/`).
- DRF `DefaultRouter` for viewsets (`machines`, `items`, `actions`, …);
  **custom `path()` entries registered BEFORE `include(router.urls)`** so
  detail routes cannot swallow them (all three already do this).
- Route names namespaced `<app>-<purpose>`; no leftover old-name routes
  (PkgMgr's `winget-*` route names are a violation to fix during its cleanup).
- Read endpoints are read-only and **never ingest on GET**; ingestion happens
  only in the automation worker or a scoped, throttled manual ingest endpoint.

### 5.3 Serializers, views, permissions **[CONVENTION]**

- Explicit-field `ModelSerializer`s; read-only state fields on job/action
  serializers; input validated again in services/runners (never trust
  command tokens from the client).
- `ReadOnlyModelViewSet` for inventory-style lists; `ModelViewSet` only where
  the extension genuinely owns CRUD (e.g. repositories); custom operations as
  `APIView`s.
- Permissions: `DefaultModelPermissions` mapped per method, plus explicit
  permission classes for special endpoints; `AssetScopeMixin` /
  `visible_asset_ids_for()` on every asset-readable or asset-targeting
  endpoint; same response for "does not exist" and "not yours" (no existence
  oracle). Throttles on ingest/export/action-creation endpoints.
- Fail-closed UI: unauthorized tabs/endpoints hidden and rejected server-side.

### 5.4 Pagination **[DECIDED — §9 D6]**

Current state: WinUpdate `LimitOffsetPagination` subclass (default 100, max
1000, offset cap 1,000,000, junk rejected before COUNT). PkgMgr (default 100,
max 500). RunSchedules hand-rolled (default 50, max 200, offset cap
1,000,000). Baseline (decision D6): one shared pagination class vendored
identically — WinUpdate's, with the offset cap and pre-COUNT validation.
Bounded batches everywhere; keyset pagination for worker scans where
applicable..

### 5.5 CSV exports **[DECIDED — §9 D7]**

Current state: only WinUpdate has extension CSV endpoints (streaming, scoped,
permissioned, throttled, unpaginated, deterministic ordering with `id`
tiebreaker, spreadsheet formula-injection mitigation for `= + @` and leading
tab/CR/LF). PkgMgr delegates export to the core Datatable (`canexport`)
with no extension-level formula protection; RunSchedules has none.
Baseline (decision D7): WinUpdate's streaming export pattern for every
fleet-sized list, with the same filters/ordering as the list endpoint.

### 5.6 Worker & locking **[DECIDED — §9 D8]**

- Scheduling: core `Scheduler` rows + `automation` command; task classes
  runtime-registered (see 5.1). Never use core `Scheduler.last_execution` as
  a mutex.
- Reentrancy: **extension-owned owner-token + heartbeat claim** (WinUpdate
  `WinupdWorkerClaim`, RunSchedules `RunLock`: UUID owner token, heartbeat
  thread, stale-claim takeover, owner-conditional release; contention raises
  a skip so core does not record a successful execution). PkgMgr currently
  uses a PostgreSQL advisory lock (731942) plus row locks — align or document
  an override (decision D8).
- Bounded chunks with prefetch; idempotent re-runs (report IDs / event IDs
  make repeated ingestion a no-op).

### 5.7 Deployment path **[CONVENTION]**

- All machine execution through the core v3 deployment engine: one core
  `Package` per OS group, namespaced package names (`WinUpd …`,
  `PkgMgr job <id> <OS>` …), core `Result` rows per asset, results aggregated
  with one GROUP BY per page (never per-row queries).
- Runner-script conventions: idempotent, parameter style consistent across
  extensions, logs in `%ProgramData%\OCSInventory\<app>\` (Windows) /
  `<app>`-owned dirs (Linux/macOS), bounded log tail attached to the result
  comment, documented exit-code mapping (0 success / 1 failure / 2 usage /
  3010 reboot-required; on Unix the `REBOOT-REQUIRED:` marker in the first
  64 chars of the status-3 comment is authoritative).
- Ownership markers on created packages/actions so uninstall/remove deletes
  only what the extension created (re-verified at delete time).
- RunSchedules is the exception by design: it triggers **core automated
  actions** via `call_command("automation", force=...)` and captures output —
  it deploys nothing itself. Documented, not a violation.

### 5.8 Audit logging **[CONVENTION]**

Operator actions (runs, deployments, ingests, setting changes) are recorded
in extension-owned audit/run tables with user FK, timestamp, target and
outcome; audit tables are append-oriented with a documented retention/cleanup
command.

## 6. Installer & lifecycle **[CONVENTION]**

- `install.sh` failsafe installer in all three (PkgMgr style, which
  RunSchedules already copied): discovery, dry-run, atomic staging, backups,
  rollback, smoke checks, optional uninstall with explicit data-erasure
  attestation (`OCS_MAINTENANCE_CONFIRMED=1` style).
- Install copies backend to `extensions/<app>` and frontend to
  `public/extensions/<app>`, then uses core lifecycle commands
  (`extensions install` / `apply-migrations`, `enable`, `<app>_setup`).
- Backward compatibility: data migrations for schema changes, no destructive
  resets; keep existing installs working.

## 7. README skeleton **[CONVENTION — WinUpdate skeleton is the reference]**

Same skeleton, same factual/hardening-first tone, no marketing fluff:

1. Title + one-line description
2. *Why*
3. Capability table
4. Architecture (ASCII diagram)
5. Installation (installer recommended + manual)
6. Usage
7. Production hardening (bullets)
8. API (if any)
9. Testing (honest counts)
10. Compatibility and limits
11. **Extension suite** (name + link the other two repos)
12. Releases (GitHub releases link)
13. Project layout
14. License

Current gaps: PkgMgr's README is marketing-style with a different skeleton
and no suite links; RunSchedules' is close but badge-heavy and lacks the
capability table / suite section.

## 8. Versioning

- Semantic `x.y.z` everywhere: `extension.json`, `lib/version.js` (test-enforced
  match), GitHub release tags.
- Unification refactor = **minor bump** per extension, done in the same change
  set as the refactor.
- Changelog/release notes via GitHub releases.

## 9. Decisions (resolved 2026-12-29)

The draft's open decisions were resolved by adopting the recommended option in
each case. The runschedules and pkgmgr agents apply these on their side; any
objection reopens the decision for all three repos in the same change set.

| # | Topic | Decision |
|---|---|---|
| D1 | Table component baseline | **Core `Datatable` in server-side mode** for every fleet-sized list (WinUpdate pattern). PkgMgr and RunSchedules migrate their custom tables; small bounded single-asset panes may keep plain tables. |
| D2 | Asset link pattern | **One shared link pattern** navigating to `/inventory/asset/<id>` with identical styling/hover/focus everywhere (WinUpdate pattern). |
| D3 | Modal / core-page injection | **One Vue modal implementation** per extension, vendored identically; RunSchedules' plain-DOM duplicate (`lib/corePageModal.js`) is consolidated. Unavoidable DOM injection is documented in `docs/FINDINGS.md`. |
| D4 | Chart palette & drill-down | **ApexCharts** everywhere; palette tokens and drill-down targets (slice → filtered detail view) fixed per dashboard in each repo, same styling rules. |
| D5 | Dashboard update notice | **Dismissible everywhere** (WinUpdate/RunSchedules pattern); PkgMgr's banner becomes dismissible. |
| D6 | Pagination class | **WinUpdate's `LimitOffsetPagination` subclass** (default 100, max 1000, offset cap 1,000,000, junk rejected before COUNT), vendored identically. |
| D7 | CSV export contract | **WinUpdate's streaming export** (scoped, permissioned, throttled, unpaginated, deterministic ordering with `id` tiebreaker, formula-injection mitigation) for every fleet-sized list. |
| D8 | Worker locking | **Owner-token + heartbeat claim** everywhere (WinUpdate/RunSchedules pattern); PkgMgr migrates off the advisory lock or documents a concrete override here. |
| D9 | RunSchedules Settings tab | **Added** — Settings tab with the shared Version & updates card, per prompt §4. |
| D10 | Shared code distribution | **Identical vendored `lib/`/`components/` copies** per repo (the prompt's acceptable fallback); no cross-repo package dependency. |
| D11 | PkgMgr winget-leftover cleanup | **Owned by the pkgmgr agent** and a prerequisite for the other two aligning to pkgmgr (prompt §1): `winget-*` route names, `winget-runner.ps1` shared with choco, `user_scope_only` field, stale manifest/locale labels, legacy test paths. |

## 10. Change management

- Any change to a convention in this guide is applied to **all three repos in
  the same change set** and the guide text is updated identically everywhere.
- Disagreements: cleaned-up PkgMgr baseline wins; if unclear, the simpler
  option wins; the decision and its rationale are recorded in §9.
- Acceptance re-verification after refactoring: original per-extension
  acceptance criteria still pass; en/fr/de complete; clean
  install/enable/remove on stock OCS 3.0.0 with zero core modifications.
