// Component-level regression tests for the independent review findings.
// The components' options objects are exercised directly: methods are called
// with a hand-built context (fake `this`), the way Vue would call them, so
// the real component logic runs without a browser.
//
// Covers:
// - History appliedFilters snapshot (validate-first, dedupe, cancel on
//   invalid, snapshot used by page/export requests)
// - reloadDatatable ignored while loading (Machines + History)
// - CSV export abort/generation gate (signal forwarded, abort on unmount,
//   no download after abort, error path)
// - AssetTab locateTab injection gate before fast path/marker/marking
// - AssetTab observer disconnect in the current request's finally
// - WinupdPage per-tab permissions
import test from "node:test"
import assert from "node:assert/strict"

import { createComponent as createHistory } from "../components/WinupdHistory.js"
import { createComponent as createMachines } from "../components/WinupdMachines.js"
import { createComponent as createAssetTab } from "../components/WinupdAssetTab.js"
import { createComponent as createPage } from "../components/WinupdPage.js"
import { LatestRequestGate } from "../lib/request.js"
import { detailTabState } from "../lib/detailTab.js"

const STATE = "winupdate_view_winupdstate"
const ITEM = "winupdate_view_winupditem"

function fakeApi(overrides = {}) {
	return {
		getComponent: () => ({}),
		importModule: async () => ({ createComponent: async () => ({ name: "Stub" }) }),
		hasPermissions: () => false,
		http: { get: async () => ({ data: {} }) },
		...overrides,
	}
}

// Builds a component context: data defaults + real methods + overrides
// (spies/stubs win over methods).
function makeCtx(options, overrides = {}) {
	const ctx = {
		...options.data(),
		$t: (k) => k,
		$i18n: { locale: "en" },
	}
	for (const [name, fn] of Object.entries(options.methods || {})) {
		ctx[name] = fn
	}
	Object.assign(ctx, overrides)
	return ctx
}

function deferred() {
	let resolve
	let reject
	const promise = new Promise((res, rej) => {
		resolve = res
		reject = rej
	})
	return { promise, resolve, reject }
}

const tick = () => new Promise((r) => setTimeout(r, 0))

// --- minimal fake DOM for locateTab tests ----------------------------------

class FakeClassList {
	constructor() {
		this.classes = new Set()
	}
	add(name) {
		this.classes.add(name)
	}
	contains(name) {
		return this.classes.has(name)
	}
}

class FakeElement {
	constructor({ text = "", attrs = {} } = {}) {
		this.textContent = text
		this.attrs = { ...attrs }
		this.classList = new FakeClassList()
		this.isConnected = true
	}
	getAttribute(name) {
		return name in this.attrs ? this.attrs[name] : null
	}
	setAttribute(name, value) {
		this.attrs[name] = String(value)
	}
}

function makeTabRoot({ marked = false } = {}) {
	const button = new FakeElement({
		text: "WinUpd WIN",
		attrs: { "aria-controls": "pane-9100" },
	})
	const pane = new FakeElement()
	if (marked) {
		button.setAttribute("data-winupdate-tab", "9100")
		pane.setAttribute("data-winupdate-pane", "9100")
		pane.classList.add("winupdate-ext-pane")
	}
	const root = {
		querySelectorAll: (sel) =>
			sel === "#detail .nav-pills .nav-link" ? [button] : [],
		getElementById: (id) => (id === "pane-9100" ? pane : null),
		querySelector: (sel) => {
			const m = sel.match(/^\[data-winupdate-(tab|pane)="([^"]+)"\]$/)
			if (!m) return null
			const attr = `data-winupdate-${m[1]}`
			const pool = m[1] === "tab" ? [button] : [pane]
			return pool.find((el) => el.getAttribute(attr) === m[2]) ?? null
		},
	}
	return { root, button, pane }
}

// === History: appliedFilters snapshot (finding 1) ===========================

test("History applyFilters: invalid input validates BEFORE page reset and invalidates in-flight work", async () => {
	const options = await createHistory(fakeApi())
	let loadCalls = 0
	const ctx = makeCtx(options, {
		gate: new LatestRequestGate(),
		exportGate: new LatestRequestGate(),
		assetFilter: "abc",
		query: { limit: 25, offset: 50, ordering: null, search: null },
		pageResetKey: 3,
		loading: true,
		load: async () => {
			loadCalls++
		},
	})
	const inFlight = ctx.gate.begin() // simulate a running request
	await ctx.applyFilters()
	assert.equal(loadCalls, 0, "no request on invalid submission")
	assert.equal(ctx.query.offset, 50, "page must not reset on validation failure")
	assert.equal(ctx.pageResetKey, 3, "pageResetKey must not change")
	assert.deepEqual(ctx.appliedFilters, {}, "applied snapshot untouched")
	assert.equal(ctx.errored, true)
	assert.equal(ctx.errormsg, "winupdate.invalid_asset_id")
	assert.equal(ctx.loading, false)
	assert.equal(ctx.gate.isCurrent(inFlight), false, "prior request invalidated")
})

test("History applyFilters: valid submission stores snapshot, resets page, loads once", async () => {
	const options = await createHistory(fakeApi())
	let loadCalls = 0
	const ctx = makeCtx(options, {
		gate: new LatestRequestGate(),
		exportGate: new LatestRequestGate(),
		assetFilter: "7",
		statusFilter: "failed",
		query: { limit: 25, offset: 50, ordering: null, search: null },
		load: async () => {
			loadCalls++
		},
	})
	await ctx.applyFilters()
	assert.deepEqual(ctx.appliedFilters, { asset: 7, status: "failed" })
	assert.equal(ctx.query.offset, 0, "back to the first page")
	assert.equal(ctx.pageResetKey, 1)
	assert.equal(loadCalls, 1)
	assert.equal(ctx.errored, false)
})

test("History applyFilters: identical submission is deduped", async () => {
	const options = await createHistory(fakeApi())
	let loadCalls = 0
	const ctx = makeCtx(options, {
		gate: new LatestRequestGate(),
		exportGate: new LatestRequestGate(),
		assetFilter: "7",
		appliedFilters: { asset: 7 },
		query: { limit: 25, offset: 25, ordering: null, search: null },
		pageResetKey: 2,
		load: async () => {
			loadCalls++
		},
	})
	await ctx.applyFilters()
	assert.equal(loadCalls, 0, "identical submission must not reload")
	assert.equal(ctx.pageResetKey, 2)
	assert.equal(ctx.query.offset, 25, "page untouched by deduped submission")
})

test("History load and export use the applied snapshot, never live inputs", async () => {
	const requests = []
	const api = fakeApi({
		http: {
			get: async (url, config) => {
				requests.push({ url, config })
				return { data: { count: 0, results: [] } }
			},
		},
	})
	const options = await createHistory(api)
	const ctx = makeCtx(options, {
		gate: new LatestRequestGate(),
		exportGate: new LatestRequestGate(),
		assetFilter: "7",
	})
	await ctx.applyFilters() // submits asset=7 (real load runs)
	assert.equal(requests.length, 1)
	assert.equal(requests[0].config.params.asset, 7)

	// user types a new filter but does NOT submit, then changes page
	ctx.assetFilter = "999"
	await ctx.load()
	assert.equal(requests.length, 2)
	assert.equal(
		requests[1].config.params.asset,
		7,
		"page request must use the applied snapshot, not the live input"
	)
})

// === reloadDatatable guard (finding 4) ======================================

for (const [name, factory] of [
	["History", createHistory],
	["Machines", createMachines],
]) {
	test(`${name} reloadDatatable is ignored while loading, works when idle`, async () => {
		const options = await factory(fakeApi())
		let loadCalls = 0
		const ctx = makeCtx(options, {
			gate: new LatestRequestGate(),
			exportGate: new LatestRequestGate(),
			loading: true,
			load: async () => {
				loadCalls++
			},
		})
		await ctx.reloadDatatable()
		assert.equal(loadCalls, 0, "refresh while loading must be ignored")
		ctx.loading = false
		await ctx.reloadDatatable()
		assert.equal(loadCalls, 1, "refresh when idle reloads")
	})

	test(`${name} page changes may still supersede an in-flight request`, async () => {
		const options = await factory(fakeApi())
		const ctx = makeCtx(options, {
			gate: new LatestRequestGate(),
			exportGate: new LatestRequestGate(),
			loading: true,
			query: { limit: 25, offset: 0, ordering: null, search: null },
			load: async () => {},
		})
		const stale = ctx.gate.begin()
		// handleQueryChange calls load directly (no loading guard)
		let loadCalls = 0
		ctx.load = async () => {
			loadCalls++
		}
		await ctx.handleQueryChange({ limit: 25, offset: 25, ordering: null, search: null })
		assert.equal(loadCalls, 1, "page change supersedes while loading")
		assert.equal(ctx.query.offset, 25)
		assert.equal(ctx.gate.isCurrent(stale), true, "gate untouched by the stubbed load")
	})
}

// === CSV export gate (finding 5) ============================================

test("History exportCsv forwards its gate signal and uses the applied snapshot", async () => {
	const requests = []
	const clicks = []
	const api = fakeApi({
		http: {
			get: async (url, config) => {
				requests.push({ url, config })
				return {
					data: new Blob(["kb\nKB1"]),
					headers: { get: () => 'attachment; filename="items.csv"' },
				}
			},
		},
	})
	// downloadCsv reads the global document/URL at call time
	globalThis.document = {
		createElement: () => ({
			setAttribute(name, value) {
				this[name] = value
			},
			click() {
				clicks.push(this)
			},
			remove() {},
		}),
		body: { appendChild() {} },
	}
	try {
		const options = await createHistory(api)
		const ctx = makeCtx(options, {
			gate: new LatestRequestGate(),
			exportGate: new LatestRequestGate(),
			appliedFilters: { asset: 7, status: "failed" },
			query: { limit: 25, offset: 50, ordering: "-date", search: null },
		})
		await ctx.exportCsv()
		assert.equal(requests.length, 1)
		assert.equal(requests[0].url, "winupdate/items/export/")
		assert.deepEqual(requests[0].config.params, {
			ordering: "-date",
			asset: 7,
			status: "failed",
		})
		assert.ok("limit" in requests[0].config.params === false)
		assert.ok("offset" in requests[0].config.params === false)
		assert.ok(requests[0].config.signal instanceof AbortSignal, "signal forwarded")
		assert.equal(clicks.length, 1)
		assert.equal(clicks[0].download, "items.csv")
		assert.equal(ctx.exporting, false)
		assert.equal(ctx.errored, false)
	} finally {
		delete globalThis.document
	}
})

test("export abort on unmount: no download, no error state from the stale export", async () => {
	const gate = deferred()
	let seenSignal = null
	const api = fakeApi({
		http: {
			get: async (url, config) => {
				seenSignal = config.signal
				return gate.promise
			},
		},
	})
	const options = await createHistory(api)
	const ctx = makeCtx(options, {
		gate: new LatestRequestGate(),
		exportGate: new LatestRequestGate(),
		appliedFilters: {},
	})
	const exporting = ctx.exportCsv()
	await tick()
	assert.ok(seenSignal instanceof AbortSignal)
	// unmount while the export is in flight
	options.beforeUnmount.call(ctx)
	assert.equal(seenSignal.aborted, true, "unmount aborts the export request")
	gate.resolve({ data: new Blob(["x"]), headers: {} })
	await exporting // must not throw
	assert.equal(ctx.errored, false, "stale export must not set error state")
	assert.equal(ctx.errormsg, null)
})

test("Machines exportCsv aborts via its own gate, independent of the table gate", async () => {
	const gate = deferred()
	let seenSignal = null
	const api = fakeApi({
		http: {
			get: async (url, config) => {
				seenSignal = config.signal
				return gate.promise
			},
		},
	})
	const options = await createMachines(api)
	const ctx = makeCtx(options, {
		gate: new LatestRequestGate(),
		exportGate: new LatestRequestGate(),
	})
	const tableToken = ctx.gate.begin()
	const exporting = ctx.exportCsv()
	await tick()
	ctx.exportGate.cancel()
	assert.equal(seenSignal.aborted, true)
	assert.equal(ctx.gate.isCurrent(tableToken), true, "table gate untouched by export cancel")
	gate.resolve({ data: new Blob(["x"]), headers: {} })
	await exporting
	assert.equal(ctx.errored, false)
})

test("exportCsv error path sets errored and clears exporting", async () => {
	const api = fakeApi({
		http: {
			get: async () => {
				const err = new Error("HTTP 403")
				err.response = { status: 403, headers: {} }
				throw err
			},
		},
	})
	const options = await createMachines(api)
	const ctx = makeCtx(options, {
		gate: new LatestRequestGate(),
		exportGate: new LatestRequestGate(),
	})
	await ctx.exportCsv()
	assert.equal(ctx.errored, true)
	assert.equal(ctx.errormsg, "HTTP 403")
	assert.equal(ctx.exporting, false)
})

// === AssetTab locateTab injection gate (finding 2) ==========================

function assetTabCtx(options, overrides = {}) {
	return makeCtx(options, {
		active: true,
		assetId: "42",
		gate: new LatestRequestGate(),
		observer: null,
		unsubscribeDetail: null,
		...overrides,
	})
}

test("AssetTab locateTab refuses to mark/hide when the injection does not match the current asset", async () => {
	const options = await createAssetTab(fakeApi())
	let maybeLoadCalls = 0
	const ctx = assetTabCtx(options, {
		maybeLoad: () => {
			maybeLoadCalls++
		},
	})
	const { root, button, pane } = makeTabRoot()
	detailTabState.injectedAssetId = null // non-Windows asset: nothing injected
	try {
		ctx.locateTab(root)
		assert.equal(ctx.paneEl, null)
		assert.equal(ctx.buttonEl, null)
		assert.equal(button.getAttribute("data-winupdate-tab"), null, "no marker")
		assert.equal(pane.getAttribute("data-winupdate-pane"), null)
		assert.equal(pane.classList.contains("winupdate-ext-pane"), false, "no hiding class")
		assert.equal(maybeLoadCalls, 0, "no load")
	} finally {
		detailTabState.injectedAssetId = null
	}
})

test("AssetTab locateTab blocks the fast path and stale markers on navigation", async () => {
	const options = await createAssetTab(fakeApi())
	let maybeLoadCalls = 0
	const ctx = assetTabCtx(options, {
		paneEl: { isConnected: true },
		buttonEl: { isConnected: true },
		maybeLoad: () => {
			maybeLoadCalls++
		},
	})
	const { root } = makeTabRoot({ marked: true }) // stale marks from asset 41
	detailTabState.injectedAssetId = "41" // previous asset, current is 42
	try {
		ctx.locateTab(root)
		assert.equal(ctx.paneEl, null, "stale pane cleared before the fast path")
		assert.equal(ctx.buttonEl, null)
		assert.equal(maybeLoadCalls, 0, "no load for a stale injection")
	} finally {
		detailTabState.injectedAssetId = null
	}
})

test("AssetTab locateTab identifies, marks and labels when the injection matches", async () => {
	const options = await createAssetTab(fakeApi())
	let maybeLoadCalls = 0
	const ctx = assetTabCtx(options, {
		maybeLoad: () => {
			maybeLoadCalls++
		},
	})
	const { root, button, pane } = makeTabRoot()
	detailTabState.injectedAssetId = "42"
	try {
		ctx.locateTab(root)
		assert.equal(ctx.paneEl, pane)
		assert.equal(ctx.buttonEl, button)
		assert.equal(button.getAttribute("data-winupdate-tab"), "9100")
		assert.equal(pane.getAttribute("data-winupdate-pane"), "9100")
		assert.equal(pane.classList.contains("winupdate-ext-pane"), true)
		assert.equal(
			button.textContent,
			"winupdate.machine_section_title",
			"visible label replaced with the localized title"
		)
		assert.equal(maybeLoadCalls, 1)
	} finally {
		detailTabState.injectedAssetId = null
	}
})

// === AssetTab observer disconnect in finally (finding 6) ====================

test("AssetTab load disconnects the observer on success", async () => {
	const api = fakeApi({
		http: {
			get: async (url) => {
				if (url === "winupdate/machines/") return { data: { results: [{ id: 1 }] } }
				return { data: { results: [{ id: 2 }] } }
			},
		},
	})
	const options = await createAssetTab(api)
	let stopCalls = 0
	const ctx = makeCtx(options, {
		active: true,
		assetId: "42",
		gate: new LatestRequestGate(),
		stopObserving: () => {
			stopCalls++
		},
	})
	await ctx.load()
	assert.equal(stopCalls, 1, "observer disconnected in finally on success")
	assert.equal(ctx.loading, false)
	assert.equal(ctx.state?.id, 1)
	assert.equal(ctx.items.length, 1)
})

test("AssetTab load disconnects the observer on no-data and on error", async () => {
	// no-data outcome
	{
		const api = fakeApi({
			http: { get: async () => ({ data: { results: [] } }) },
		})
		const options = await createAssetTab(api)
		let stopCalls = 0
		const ctx = makeCtx(options, {
			active: true,
			assetId: "42",
			gate: new LatestRequestGate(),
			stopObserving: () => {
				stopCalls++
			},
		})
		await ctx.load()
		assert.equal(ctx.state, null)
		assert.equal(stopCalls, 1, "observer disconnected on no-data")
		assert.equal(ctx.loading, false)
	}
	// error outcome
	{
		const api = fakeApi({
			http: {
				get: async () => {
					const err = new Error("HTTP 400")
					err.response = { status: 400, headers: {} }
					throw err
				},
			},
		})
		const options = await createAssetTab(api)
		let stopCalls = 0
		const ctx = makeCtx(options, {
			active: true,
			assetId: "42",
			gate: new LatestRequestGate(),
			stopObserving: () => {
				stopCalls++
			},
		})
		await ctx.load()
		assert.equal(ctx.errored, true)
		assert.equal(stopCalls, 1, "observer disconnected on error")
		assert.equal(ctx.loading, false)
	}
})

test("AssetTab load: a superseded request must not disconnect the observer", async () => {
	const gate = deferred()
	const api = fakeApi({ http: { get: () => gate.promise } })
	const options = await createAssetTab(api)
	let stopCalls = 0
	const ctx = makeCtx(options, {
		active: true,
		assetId: "42",
		gate: new LatestRequestGate(),
		stopObserving: () => {
			stopCalls++
		},
	})
	const loading = ctx.load()
	await tick()
	ctx.gate.begin() // a newer request supersedes this one
	gate.resolve({ data: { results: [{ id: 1 }] } })
	await loading
	assert.equal(stopCalls, 0, "stale request must not disconnect the observer")
	assert.equal(ctx.state, null, "stale response dropped")
})

// === WinupdPage per-tab permissions (finding 3) =============================

async function pageCtx(api, overrides = {}) {
	const options = await createPage(api)
	return makeCtx(options, { permissionsLoading: true, ...overrides })
}

test("WinupdPage cache fast path authorizes all tabs without a myaccount call", async () => {
	let httpCalls = 0
	const api = fakeApi({
		hasPermissions: () => true,
		http: {
			get: async () => {
				httpCalls++
				return { data: {} }
			},
		},
	})
	const ctx = await pageCtx(api)
	await ctx.checkPermissions()
	assert.deepEqual(
		ctx.visibleTabs.map((t) => t.key),
		["dashboard", "machines", "history", "actions", "settings"]
	)
	assert.equal(ctx.activeTab, "dashboard")
	assert.equal(ctx.canView, true)
	assert.equal(ctx.permissionsLoading, false)
	assert.equal(httpCalls, 0, "no authoritative recheck on a full cache hit")
})

test("WinupdPage myaccount gate filters tabs per permission", async () => {
	const api = fakeApi({
		hasPermissions: () => false,
		http: { get: async () => ({ data: { full_permissions: [STATE] } }) },
	})
	const ctx = await pageCtx(api)
	await ctx.checkPermissions()
	assert.deepEqual(
		ctx.visibleTabs.map((t) => t.key),
		["machines", "settings"],
		"state-only user gets machines + settings (dashboard needs state+item)"
	)
	assert.equal(ctx.activeTab, "machines")
	assert.equal(ctx.canView, true)
	assert.equal(ctx.permissionsLoading, false)
})

test("WinupdPage honors an authorized requested tab, else first authorized", async () => {
	// item-only user requesting history
	{
		const api = fakeApi({
			hasPermissions: () => false,
			http: { get: async () => ({ data: { full_permissions: [ITEM] } }) },
		})
		const ctx = await pageCtx(api, { requestedTab: "history" })
		await ctx.checkPermissions()
		assert.equal(ctx.activeTab, "history")
	}
	// state-only user requesting history -> falls back to machines
	{
		const api = fakeApi({
			hasPermissions: () => false,
			http: { get: async () => ({ data: { full_permissions: [STATE] } }) },
		})
		const ctx = await pageCtx(api, { requestedTab: "history" })
		await ctx.checkPermissions()
		assert.equal(ctx.activeTab, "machines")
		assert.deepEqual(
			ctx.visibleTabs.map((t) => t.key),
			["machines", "settings"]
		)
	}
})

test("WinupdPage denies the page when no tab is authorized", async () => {
	const api = fakeApi({
		hasPermissions: () => false,
		http: { get: async () => ({ data: { full_permissions: [] } }) },
	})
	const ctx = await pageCtx(api)
	await ctx.checkPermissions()
	assert.equal(ctx.canView, false)
	assert.equal(ctx.errored, true)
	assert.equal(ctx.errormsg, "message.dont_have_right_to_see")
	assert.equal(ctx.permissionsLoading, false)
})

test("WinupdPage maps a 403 from myaccount to the permission error", async () => {
	const api = fakeApi({
		hasPermissions: () => false,
		http: {
			get: async () => {
				const err = new Error("forbidden")
				err.response = { status: 403 }
				throw err
			},
		},
	})
	const ctx = await pageCtx(api)
	await ctx.checkPermissions()
	assert.equal(ctx.canView, false)
	assert.equal(ctx.errored, true)
	assert.equal(ctx.errormsg, "message.dont_have_right_to_see")
	assert.equal(ctx.permissionsLoading, false)
})

// === History applyFilters dedupe vs error recovery (re-review finding) ======

test("History applyFilters: invalid then restored valid input recovers (clears error, reloads)", async () => {
	const requests = []
	const api = fakeApi({
		http: {
			get: async (url, config) => {
				requests.push({ url, config })
				return { data: { count: 1, results: [{ id: 1 }] } }
			},
		},
	})
	const options = await createHistory(api)
	const ctx = makeCtx(options, {
		gate: new LatestRequestGate(),
		exportGate: new LatestRequestGate(),
		assetFilter: "7",
	})
	// previously applied valid filter
	await ctx.applyFilters()
	assert.equal(requests.length, 1)
	assert.equal(ctx.errored, false)

	// invalid submission -> error, snapshot untouched
	ctx.assetFilter = "abc"
	await ctx.applyFilters()
	assert.equal(ctx.errored, true)
	assert.deepEqual(ctx.appliedFilters, { asset: 7 })
	assert.equal(requests.length, 1, "no request for invalid input")

	// restore the previous valid value and resubmit -> must recover, not dedupe
	ctx.assetFilter = "7"
	await ctx.applyFilters()
	assert.equal(requests.length, 2, "valid recovery submission must reload")
	assert.equal(requests[1].config.params.asset, 7)
	assert.equal(ctx.errored, false, "error cleared by the recovery load")
	assert.equal(ctx.errormsg, null)
})

test("History applyFilters: identical resubmission after HTTP failure retries", async () => {
	let fail = true
	const requests = []
	const api = fakeApi({
		http: {
			get: async (url, config) => {
				requests.push({ url, config })
				if (fail) {
					const err = new Error("HTTP 400")
					err.response = { status: 400, headers: {} }
					throw err
				}
				return { data: { count: 1, results: [{ id: 1 }] } }
			},
		},
	})
	const options = await createHistory(api)
	const ctx = makeCtx(options, {
		gate: new LatestRequestGate(),
		exportGate: new LatestRequestGate(),
		assetFilter: "7",
	})
	await ctx.applyFilters()
	assert.equal(ctx.errored, true, "HTTP failure surfaces")
	assert.equal(requests.length, 1)

	// identical submission after the failure must retry, not dedupe
	fail = false
	await ctx.applyFilters()
	assert.equal(requests.length, 2, "identical retry after HTTP failure must reload")
	assert.equal(ctx.errored, false)
	assert.equal(ctx.errormsg, null)
	assert.equal(ctx.rowdata.length, 1)
})

test("History applyFilters: identical resubmission while in flight is still deduped", async () => {
	const pending = deferred()
	const requests = []
	const api = fakeApi({
		http: {
			get: async (url, config) => {
				requests.push({ url, config })
				return pending.promise
			},
		},
	})
	const options = await createHistory(api)
	const ctx = makeCtx(options, {
		gate: new LatestRequestGate(),
		exportGate: new LatestRequestGate(),
		assetFilter: "7",
	})
	const first = ctx.applyFilters()
	await tick()
	assert.equal(requests.length, 1)
	const firstSignal = requests[0].config.signal

	// identical resubmission while the request is in flight (no error showing)
	await ctx.applyFilters()
	assert.equal(requests.length, 1, "in-flight identical submission deduped")
	assert.equal(firstSignal.aborted, false, "in-flight request not aborted")

	pending.resolve({ data: { count: 1, results: [{ id: 1 }] } })
	await first
	assert.equal(ctx.errored, false)
	assert.equal(ctx.rowdata.length, 1)
})
