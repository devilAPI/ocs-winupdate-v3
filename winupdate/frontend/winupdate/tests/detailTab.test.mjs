// Node regression tests for lib/detailTab.js: composable axios interceptors,
// response cloning (never mutate shared/cached responses), generation/route
// checks, the Windows-only gate and pkgmgr-style composition.
//
// Run: node --test tests/   (from winupdate/frontend/winupdate)
import test from "node:test"
import assert from "node:assert/strict"

import {
	WINUPDATE_DETAIL_CATEGORY_ID,
	WINUPDATE_DETAIL_CATEGORY_NAME,
	createDetailTabInterceptor,
	injectDetailCategory,
	installDetailTab,
	injectionMatchesAsset,
	isDetailCategoriesCall,
	winupdateDetailAssetId,
	WINUPDATE_PANE_HIDE_CSS,
} from "../lib/detailTab.js"

function makeHarness(pathname = "/inventory/asset/42", options = {}) {
	const state = {
		assetId: null,
		osname: "",
		generation: 0,
		injectedAssetId: null,
	}
	const events = []
	let currentPath = pathname
	const interceptor = createDetailTabInterceptor({
		getPathname: () => currentPath,
		state,
		notify: () => events.push({ ...state }),
		...options,
	})
	return {
		state,
		events,
		interceptor,
		setPath: (p) => {
			currentPath = p
		},
	}
}

function stampRequest(interceptor, config) {
	return interceptor.onRequest(config)
}

function respond(interceptor, config, data) {
	return interceptor.onResponse({ config, data, status: 200, headers: {} })
}

test("winupdateDetailAssetId matches only asset detail routes", () => {
	assert.equal(winupdateDetailAssetId("/inventory/asset/42"), "42")
	assert.equal(winupdateDetailAssetId("/inventory/asset/42/"), "42")
	assert.equal(winupdateDetailAssetId("/prefix/inventory/asset/7"), "7")
	assert.equal(winupdateDetailAssetId("/inventory/assetgroups"), null)
	assert.equal(winupdateDetailAssetId("/inventory/netdevice/42"), null)
	assert.equal(winupdateDetailAssetId("/winupdate"), null)
	assert.equal(winupdateDetailAssetId(""), null)
})

test("isDetailCategoriesCall requires the Detail page expand param", () => {
	assert.equal(
		isDetailCategoriesCall("categories/", { expand: "inventory_sections" }, "42"),
		true
	)
	assert.equal(isDetailCategoriesCall("categories/", {}, "42"), false)
	assert.equal(
		isDetailCategoriesCall("categories/", { expand: "other" }, "42"),
		false
	)
	assert.equal(
		isDetailCategoriesCall("other/", { expand: "inventory_sections" }, "42"),
		false
	)
	assert.equal(
		isDetailCategoriesCall("categories/", { expand: "inventory_sections" }, null),
		false
	)
})

test("injectDetailCategory clones array data and never mutates the input", () => {
	const original = [{ id: 1, name: "Software" }]
	const { data, injected } = injectDetailCategory(original)
	assert.equal(injected, true)
	assert.notEqual(data, original)
	assert.equal(original.length, 1, "input array must not be mutated")
	assert.equal(data.length, 2)
	assert.deepEqual(data[0], { id: 1, name: "Software" })
	const added = data[1]
	assert.equal(added.id, WINUPDATE_DETAIL_CATEGORY_ID)
	assert.equal(added.name, WINUPDATE_DETAIL_CATEGORY_NAME)
	assert.equal(added.is_protected, true)
	assert.deepEqual(added.inventory_sections, [])
})

test("injectDetailCategory clones results payloads and preserves siblings", () => {
	const original = { count: 1, next: null, results: [{ id: 1 }] }
	const { data, injected } = injectDetailCategory(original)
	assert.equal(injected, true)
	assert.notEqual(data, original)
	assert.notEqual(data.results, original.results)
	assert.equal(original.results.length, 1, "input results must not be mutated")
	assert.equal(data.count, 1)
	assert.equal(data.results.length, 2)
	assert.equal(data.results[1].id, WINUPDATE_DETAIL_CATEGORY_ID)
})

test("injectDetailCategory is a no-op when the category is already present", () => {
	const original = [{ id: WINUPDATE_DETAIL_CATEGORY_ID, name: "x" }]
	const { data, injected } = injectDetailCategory(original)
	assert.equal(injected, false)
	assert.equal(data, original, "same reference returned when not injected")
})

test("injectDetailCategory ignores payloads without a list", () => {
	for (const payload of [null, undefined, {}, { results: "nope" }, 42]) {
		const { data, injected } = injectDetailCategory(payload)
		assert.equal(injected, false)
		assert.equal(data, payload)
	}
})

test("request interceptor stamps detail base and categories calls, preserves signal", () => {
	const { interceptor } = makeHarness("/inventory/asset/42")
	const controller = new AbortController()

	const base = stampRequest(interceptor, {
		url: "asset/bases/42/",
		params: {},
		signal: controller.signal,
	})
	assert.equal(base.__winupdateDetail.kind, "base")
	assert.equal(base.__winupdateDetail.assetId, "42")
	assert.equal(base.__winupdateDetail.generation, 1)
	assert.equal(base.signal, controller.signal, "abort signal must be preserved")

	const base2 = stampRequest(interceptor, { url: "asset/bases/42/", params: {} })
	assert.equal(base2.__winupdateDetail.generation, 2, "generation increments")

	const cats = stampRequest(interceptor, {
		url: "categories/",
		params: { expand: "inventory_sections" },
	})
	assert.equal(cats.__winupdateDetail.kind, "categories")
	assert.equal(cats.__winupdateDetail.assetId, "42")

	const noExpand = stampRequest(interceptor, { url: "categories/", params: {} })
	assert.equal(noExpand.__winupdateDetail, undefined)

	const other = stampRequest(interceptor, { url: "winupdate/machines/", params: {} })
	assert.equal(other.__winupdateDetail, undefined)
})

test("request interceptor does not stamp outside the asset detail route", () => {
	const { interceptor } = makeHarness("/winupdate")
	const config = stampRequest(interceptor, {
		url: "categories/",
		params: { expand: "inventory_sections" },
	})
	assert.equal(config.__winupdateDetail, undefined)
})

test("request interceptor ignores base calls for a different asset than the route", () => {
	const { interceptor } = makeHarness("/inventory/asset/42")
	const config = stampRequest(interceptor, { url: "asset/bases/77/", params: {} })
	assert.equal(config.__winupdateDetail, undefined)
})

test("base response records the OS only for the latest generation on the same route", () => {
	const { interceptor, state, events, setPath } = makeHarness("/inventory/asset/42")

	// first base request (generation 1)
	const staleConfig = stampRequest(interceptor, { url: "asset/bases/42/", params: {} })
	// second base request (generation 2) before the first responds
	const currentConfig = stampRequest(interceptor, {
		url: "asset/bases/42/",
		params: {},
	})

	// late response of the stale request must not record anything
	respond(interceptor, staleConfig, { osname: "Microsoft Windows 10" })
	assert.equal(state.assetId, null)
	assert.equal(events.length, 0)

	// current response records
	respond(interceptor, currentConfig, { osname: "Microsoft Windows 11" })
	assert.equal(state.assetId, "42")
	assert.equal(state.osname, "Microsoft Windows 11")
	assert.equal(state.injectedAssetId, null)
	assert.equal(events.length, 1)

	// route changed before the response arrives: no recording
	const config3 = stampRequest(interceptor, { url: "asset/bases/42/", params: {} })
	setPath("/inventory/asset/77")
	respond(interceptor, config3, { osname: "Microsoft Windows 11" })
	assert.equal(state.assetId, "42", "stale route response must not clobber state")
})

test("categories response is cloned and injected for Windows assets only", () => {
	const { interceptor, state, events } = makeHarness("/inventory/asset/42")

	const baseConfig = stampRequest(interceptor, { url: "asset/bases/42/", params: {} })
	respond(interceptor, baseConfig, { osname: "Microsoft Windows 11" })

	const catsConfig = stampRequest(interceptor, {
		url: "categories/",
		params: { expand: "inventory_sections" },
	})
	const originalData = { count: 1, results: [{ id: 1, name: "Software" }] }
	const originalResponse = { config: catsConfig, data: originalData, status: 200 }
	const out = interceptor.onResponse(originalResponse)

	assert.notEqual(out, originalResponse, "response envelope must be cloned")
	assert.notEqual(out.data, originalData, "data must be cloned")
	assert.equal(originalData.results.length, 1, "shared response must not be mutated")
	assert.equal(out.data.results.length, 2)
	assert.equal(out.data.results[1].id, WINUPDATE_DETAIL_CATEGORY_ID)
	assert.equal(out.data.results[1].name, "WinUpd WIN")
	assert.equal(state.injectedAssetId, "42")
	assert.equal(events.length, 2, "base recorded + injection notified")
})

test("no injection for non-Windows assets (zero WinUpdate tab for them)", () => {
	const { interceptor, state } = makeHarness("/inventory/asset/42")

	const baseConfig = stampRequest(interceptor, { url: "asset/bases/42/", params: {} })
	respond(interceptor, baseConfig, { osname: "Ubuntu 24.04" })

	const catsConfig = stampRequest(interceptor, {
		url: "categories/",
		params: { expand: "inventory_sections" },
	})
	const response = { config: catsConfig, data: { results: [{ id: 1 }] }, status: 200 }
	const out = interceptor.onResponse(response)
	assert.equal(out, response, "untouched response returned as-is")
	assert.equal(out.data.results.length, 1)
	assert.equal(state.injectedAssetId, null)
})

test("no injection when the route changed or the recorded asset differs", () => {
	const { interceptor, setPath } = makeHarness("/inventory/asset/42")

	const baseConfig = stampRequest(interceptor, { url: "asset/bases/42/", params: {} })
	respond(interceptor, baseConfig, { osname: "Microsoft Windows 11" })

	// categories call stamped for asset 42, but the route moved on
	const catsConfig = stampRequest(interceptor, {
		url: "categories/",
		params: { expand: "inventory_sections" },
	})
	setPath("/inventory/asset/77")
	const response = { config: catsConfig, data: { results: [] }, status: 200 }
	const out = interceptor.onResponse(response)
	assert.equal(out, response)
	assert.equal(out.data.results.length, 0)
})

test("pkgmgr-style composition: an outer wrapper mutating the returned response cannot corrupt the shared original", () => {
	const { interceptor } = makeHarness("/inventory/asset/42")

	const baseConfig = stampRequest(interceptor, { url: "asset/bases/42/", params: {} })
	respond(interceptor, baseConfig, { osname: "Microsoft Windows 11" })

	const catsConfig = stampRequest(interceptor, {
		url: "categories/",
		params: { expand: "inventory_sections" },
	})
	// simulate the shared/cached axios response other consumers hold
	const sharedResponse = {
		config: catsConfig,
		data: { results: [{ id: 1, name: "Software" }] },
		status: 200,
	}

	// our interceptor runs inside the axios chain...
	const ourResponse = interceptor.onResponse(sharedResponse)
	// ...then a pkgmgr-style http.get wrapper mutates what it received
	ourResponse.data.results.push({ id: 9000, name: "Package managers" })

	assert.equal(
		sharedResponse.data.results.length,
		1,
		"the shared original response must stay untouched"
	)
	assert.equal(ourResponse.data.results.length, 3)
	assert.deepEqual(
		ourResponse.data.results.map((c) => c.id),
		[1, WINUPDATE_DETAIL_CATEGORY_ID, 9000]
	)
})

test("re-running the same interceptor is idempotent: no duplicate category", () => {
	const { interceptor } = makeHarness("/inventory/asset/42")

	const baseConfig = stampRequest(interceptor, { url: "asset/bases/42/", params: {} })
	respond(interceptor, baseConfig, { osname: "Microsoft Windows 11" })

	const catsConfig = stampRequest(interceptor, {
		url: "categories/",
		params: { expand: "inventory_sections" },
	})
	const shared = { config: catsConfig, data: { results: [{ id: 1 }] }, status: 200 }
	const once = interceptor.onResponse(shared)
	// a second pass over an already-injected payload must not duplicate
	const twice = interceptor.onResponse(once)
	assert.equal(twice.data.results.length, 2)
	assert.equal(
		twice.data.results.filter((c) => c.id === WINUPDATE_DETAIL_CATEGORY_ID).length,
		1
	)
})

test("composition: a second extension's interceptor appends its own category to our clone", () => {
	const harness = makeHarness("/inventory/asset/42")

	const config = { url: "asset/bases/42/", params: {} }
	harness.interceptor.onRequest(config)
	harness.interceptor.onResponse({ config, data: { osname: "Microsoft Windows 11" } })

	const catsConfig = { url: "categories/", params: { expand: "inventory_sections" } }
	harness.interceptor.onRequest(catsConfig)

	const shared = { config: catsConfig, data: { results: [{ id: 1 }] }, status: 200 }
	// axios runs response interceptors in registration order: winupdate first
	const afterWinupdate = harness.interceptor.onResponse(shared)
	// then a second extension (pkgmgr-style) with its own cloning interceptor
	const afterOther = {
		...afterWinupdate,
		data: {
			...afterWinupdate.data,
			results: [...afterWinupdate.data.results, { id: 9000, name: "Package managers" }],
		},
	}

	assert.equal(shared.data.results.length, 1, "shared original untouched")
	assert.equal(afterWinupdate.data.results.length, 2)
	assert.deepEqual(
		afterOther.data.results.map((c) => c.id),
		[1, WINUPDATE_DETAIL_CATEGORY_ID, 9000]
	)
	assert.equal(
		afterWinupdate.data.results.length,
		2,
		"the other extension mutated its own clone, not ours"
	)
})

test("installDetailTab registers interceptors once and guards misuse", () => {
	const registered = { request: [], response: [] }
	const http = {
		interceptors: {
			request: { use: (fn) => registered.request.push(fn) },
			response: { use: (fn) => registered.response.push(fn) },
		},
	}
	assert.equal(installDetailTab({ http }), true)
	assert.equal(registered.request.length, 1)
	assert.equal(registered.response.length, 1)
	assert.equal(http.__winupdateDetailTab, true)
	assert.equal(installDetailTab({ http }), false, "second install is a no-op")
	assert.equal(registered.request.length, 1)

	assert.equal(installDetailTab({}), false)
	assert.equal(installDetailTab({ http: {} }), false)
	assert.equal(installDetailTab(null), false)
})

test("injectionMatchesAsset gates tab access on the current asset's injection", () => {
	// no asset: never matches
	assert.equal(injectionMatchesAsset({ injectedAssetId: "42" }, null), false)
	assert.equal(injectionMatchesAsset({ injectedAssetId: "42" }, undefined), false)
	assert.equal(injectionMatchesAsset({ injectedAssetId: "42" }, ""), false)
	// non-Windows asset: nothing injected -> never matches
	assert.equal(injectionMatchesAsset({ injectedAssetId: null }, "42"), false)
	assert.equal(injectionMatchesAsset({}, "42"), false)
	// matching asset (string vs number normalized)
	assert.equal(injectionMatchesAsset({ injectedAssetId: "42" }, "42"), true)
	assert.equal(injectionMatchesAsset({ injectedAssetId: "42" }, 42), true)
	// stale injection from a previous asset must not match
	assert.equal(injectionMatchesAsset({ injectedAssetId: "41" }, "42"), false)
})

// ---- permission gate (authz: the tab is injected only for authorized users)

test("permission gate: a sync denial skips injection entirely", () => {
	const { interceptor, state } = makeHarness("/inventory/asset/42", {
		checkPermissions: () => false,
	})

	const baseConfig = stampRequest(interceptor, { url: "asset/bases/42/", params: {} })
	respond(interceptor, baseConfig, { osname: "Microsoft Windows 11" })

	const catsConfig = stampRequest(interceptor, {
		url: "categories/",
		params: { expand: "inventory_sections" },
	})
	const response = { config: catsConfig, data: { results: [{ id: 1 }] }, status: 200 }
	const out = interceptor.onResponse(response)
	assert.equal(out, response, "unauthorized: response untouched")
	assert.equal(state.injectedAssetId, null)
})

test("permission gate: an async myaccount recheck is awaited before injection", async () => {
	const { interceptor, state } = makeHarness("/inventory/asset/42", {
		checkPermissions: () => new Promise((resolve) => setTimeout(resolve, 5, true)),
	})

	const baseConfig = stampRequest(interceptor, { url: "asset/bases/42/", params: {} })
	respond(interceptor, baseConfig, { osname: "Microsoft Windows 11" })

	const catsConfig = stampRequest(interceptor, {
		url: "categories/",
		params: { expand: "inventory_sections" },
	})
	const response = { config: catsConfig, data: { results: [{ id: 1 }] }, status: 200 }
	const outPromise = interceptor.onResponse(response)
	assert.equal(typeof outPromise.then, "function", "async permission must be awaited")
	const out = await outPromise
	assert.notEqual(out, response)
	assert.equal(out.data.results.length, 2)
	assert.equal(state.injectedAssetId, "42")
})

test("permission gate: an async denial skips injection", async () => {
	const { interceptor, state } = makeHarness("/inventory/asset/42", {
		checkPermissions: () => new Promise((resolve) => setTimeout(resolve, 5, false)),
	})

	const baseConfig = stampRequest(interceptor, { url: "asset/bases/42/", params: {} })
	respond(interceptor, baseConfig, { osname: "Microsoft Windows 11" })

	const catsConfig = stampRequest(interceptor, {
		url: "categories/",
		params: { expand: "inventory_sections" },
	})
	const response = { config: catsConfig, data: { results: [{ id: 1 }] }, status: 200 }
	const out = await interceptor.onResponse(response)
	assert.equal(out, response, "async denial: response untouched")
	assert.equal(state.injectedAssetId, null)
})

test("permission gate: a throwing checkPermissions fails closed", () => {
	const { interceptor, state } = makeHarness("/inventory/asset/42", {
		checkPermissions: () => {
			throw new Error("cache unavailable")
		},
	})

	const baseConfig = stampRequest(interceptor, { url: "asset/bases/42/", params: {} })
	respond(interceptor, baseConfig, { osname: "Microsoft Windows 11" })

	const catsConfig = stampRequest(interceptor, {
		url: "categories/",
		params: { expand: "inventory_sections" },
	})
	const response = { config: catsConfig, data: { results: [{ id: 1 }] }, status: 200 }
	const out = interceptor.onResponse(response)
	assert.equal(out, response, "failed check must fail closed")
	assert.equal(state.injectedAssetId, null)
})

// ---- response-order race: categories response may arrive before the base

test("categories response arriving first waits for the base and still injects", async () => {
	const { interceptor, state, events } = makeHarness("/inventory/asset/42")

	// Detail page flow: base request, categories request, then the
	// categories response arrives FIRST (out of order)
	const baseConfig = stampRequest(interceptor, { url: "asset/bases/42/", params: {} })
	const catsConfig = stampRequest(interceptor, {
		url: "categories/",
		params: { expand: "inventory_sections" },
	})
	assert.equal(
		typeof catsConfig.__winupdateDetail.waitBase?.then,
		"function",
		"must capture the pending base wait"
	)

	const shared = { config: catsConfig, data: { results: [{ id: 1 }] }, status: 200 }
	const outPromise = interceptor.onResponse(shared)
	assert.equal(typeof outPromise.then, "function", "must await the base response")

	// the base response arrives late
	respond(interceptor, baseConfig, { osname: "Microsoft Windows 11" })

	const out = await outPromise
	assert.notEqual(out, shared)
	assert.equal(out.data.results.length, 2)
	assert.equal(out.data.results[1].id, WINUPDATE_DETAIL_CATEGORY_ID)
	assert.equal(state.injectedAssetId, "42")
	assert.equal(shared.data.results.length, 1, "shared original untouched")
	assert.ok(events.length >= 2, "base recorded + injection notified")
})

test("categories response waiting for a failed base gives up after the bounded wait", async () => {
	const { interceptor, state } = makeHarness("/inventory/asset/42", {
		baseWaitMs: 20,
	})

	const baseConfig = stampRequest(interceptor, { url: "asset/bases/42/", params: {} })
	const catsConfig = stampRequest(interceptor, {
		url: "categories/",
		params: { expand: "inventory_sections" },
	})

	const shared = { config: catsConfig, data: { results: [{ id: 1 }] }, status: 200 }
	const outPromise = interceptor.onResponse(shared)
	// the base request errors: no response ever arrives; the bounded wait
	// must release the categories response un-injected (fail closed)
	const out = await outPromise
	assert.equal(out, shared)
	assert.equal(state.injectedAssetId, null)
})

test("categories response waiting for a base that records nothing does not inject", async () => {
	const { interceptor, state, setPath } = makeHarness("/inventory/asset/42")

	const baseConfig = stampRequest(interceptor, { url: "asset/bases/42/", params: {} })
	const catsConfig = stampRequest(interceptor, {
		url: "categories/",
		params: { expand: "inventory_sections" },
	})

	const shared = { config: catsConfig, data: { results: [{ id: 1 }] }, status: 200 }
	const outPromise = interceptor.onResponse(shared)
	// the base response arrives but the route has moved on: it records
	// nothing, the wait is released, and the injection gates fail closed
	setPath("/inventory/asset/77")
	respond(interceptor, baseConfig, { osname: "Microsoft Windows 11" })

	const out = await outPromise
	assert.equal(out, shared)
	assert.equal(state.injectedAssetId, null)
})


// Regression test (production bug): the core "No inventory data available"
// fallback sits at varying wrapper depths depending on the console build -
// a direct child in the dev console, but nested (pane > div > .row > .col >
// .alert) in built SPAs. The pane-hide CSS must therefore contain a
// depth-independent rule, not only the direct-child one.
test("pane-hide CSS hides the core fallback at any wrapper depth", () => {
	assert.ok(
		WINUPDATE_PANE_HIDE_CSS.some((rule) =>
			rule.includes("[data-winupdate-pane] :not(.winupdate-ext-mount):not(.winupdate-ext-mount *)")
		),
		"a depth-independent hide rule must exist"
	)
	// The rules must NOT key on the pane class: bootstrap-vue rewrites the
	// b-tab pane's class attribute on every Vue patch and silently removes
	// extension-added classes (the production bug). The data attribute
	// survives.
	assert.ok(
		WINUPDATE_PANE_HIDE_CSS.every((rule) => !rule.startsWith(".winupdate-ext-pane")),
		"rules must select via the data attribute, not the Vue-managed class"
	)
	// the teleported UI itself must stay exempt
	assert.ok(
		WINUPDATE_PANE_HIDE_CSS.every(
			(rule) => !rule.includes(".winupdate-ext-mount{display:none")
		),
		"the mount itself must never be hidden"
	)
})
