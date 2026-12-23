// Asset detail: own top-level tab via composable Axios interceptors.
//
// The core Detail page (src/pages/Detail/Detail.vue) builds its b-tabs from
// the categories/ API - one b-tab per inventory category. This module appends
// a synthetic, client-side-only protected category to the one categories/
// response the Detail page fetches, so core renders and manages a real b-tab.
// WinupdAssetTab then identifies that tab fail-closed (see lib/assetTab.js)
// and teleports its UI into the tab pane.
//
// Unlike the previous http.get monkey-patch, this uses axios
// request/response interceptors:
// - Interceptors compose with other extensions. pkgmgr wraps http.get
//   itself; axios interceptors run inside the request chain, so both
//   mechanisms coexist and each extension still sees every response.
// - Abort signals are preserved: the request interceptor returns the config
//   untouched apart from a private stamp property; config.signal, headers
//   and params pass through unchanged.
// - Responses are CLONED before the category is added. Cached or shared
//   response objects are never mutated: a new response object, a new data
//   object and a new results array are returned instead.
//
// Scoping (kept from the hotfix): the category is injected ONLY into the
// request the Detail page itself makes (route /inventory/asset/<id>, param
// expand=inventory_sections), only for Windows assets (osname from the
// asset/bases/<id>/ response the Detail page fetches immediately before),
// and only while the route still shows the same asset (generation/route
// checks against late responses during navigation).

export const WINUPDATE_DETAIL_CATEGORY_ID = 9100
// Internal, namespaced category name. Deliberately NOT "Windows Update":
// the tab lookup matches this exact string, so a real "Windows Update"
// category can never be claimed or hidden by this extension. It matches the
// backend inventory section name ("WinUpd WIN", see winupdate_setup.py).
export const WINUPDATE_DETAIL_CATEGORY_NAME = "WinUpd WIN"

// Shared detail-tab state. The response interceptor maintains it; the asset
// tab component reads injectedAssetId to gate data loading (non-Windows
// assets never get an injection, so they never trigger WinUpdate API calls).
export const detailTabState = {
	// asset id (string) whose base response was last recorded
	assetId: null,
	// osname of that asset
	osname: "",
	// generation of the last recorded base response
	generation: 0,
	// asset id (string) for which the synthetic category was last injected;
	// null when the current asset has not (yet) received the injection
	injectedAssetId: null,
}

// True when the interceptor has injected the synthetic category for the
// given asset. The asset tab component must verify this BEFORE any tab
// lookup, marking or Teleport: without it, a real category named
// "WinUpd WIN" or a stale marked pane from a previous asset could be
// hidden on non-Windows assets or during navigation.
export function injectionMatchesAsset(state, assetId) {
	if (assetId === null || assetId === undefined || assetId === "") return false
	return String(state?.injectedAssetId ?? "") === String(assetId)
}

// Listeners notified after the recorded state changes (base recorded or
// category injected). Used by the asset tab component instead of polling.
const listeners = new Set()

export function onDetailTabEvent(fn) {
	listeners.add(fn)
	return () => listeners.delete(fn)
}

function emitDetailTabEvent() {
	for (const fn of listeners) {
		try {
			fn(detailTabState)
		} catch (e) {
			console.warn("[winupdate] detail tab listener failed:", e)
		}
	}
}

// Asset id from a detail route pathname, or null on any other route.
export function winupdateDetailAssetId(pathname) {
	const match = String(pathname || "").match(/\/inventory\/asset\/([^/]+)\/?$/)
	return match ? match[1] : null
}

// True for the categories/ call the Detail page itself makes. Other
// consumers (category pickers, config pages) use no expand or a different
// one and must keep seeing the real list.
export function isDetailCategoriesCall(url, params, assetId) {
	if (typeof url !== "string" || !url.split("?")[0].endsWith("categories/")) {
		return false
	}
	if (params?.expand !== "inventory_sections") return false
	return assetId !== null
}

// Pure injection helper. Returns { data, injected }; when injected, data is
// a NEW object/array - the input is never modified, so shared or cached
// responses stay untouched. When the category is already present (or the
// payload has no list), the original reference is returned unchanged.
export function injectDetailCategory(data) {
	const list = Array.isArray(data)
		? data
		: data && Array.isArray(data.results)
			? data.results
			: null
	if (!list) return { data, injected: false }
	if (list.some((c) => c && c.id === WINUPDATE_DETAIL_CATEGORY_ID)) {
		return { data, injected: false }
	}
	const category = {
		id: WINUPDATE_DETAIL_CATEGORY_ID,
		name: WINUPDATE_DETAIL_CATEGORY_NAME,
		is_protected: true,
		inventory_sections: [],
	}
	if (Array.isArray(data)) {
		return { data: [...list, category], injected: true }
	}
	return { data: { ...data, results: [...list, category] }, injected: true }
}

// Creates the interceptor pair. getPathname is injectable for tests; the
// generation/route state lives in the closure so two installations never
// share mutable counters.
export function createDetailTabInterceptor({
	getPathname = () => window.location.pathname,
	state = detailTabState,
	notify = emitDetailTabEvent,
} = {}) {
	let generation = 0
	let recordedAssetId = null
	let recordedOs = ""

	// Request interceptor: stamp the calls the Detail page makes with the
	// route asset id captured AT CALL TIME. Late responses can then be
	// checked against the route as it is AT RESPONSE TIME. The config is
	// otherwise returned untouched (abort signal, headers, params preserved).
	function onRequest(config) {
		try {
			const url =
				typeof config?.url === "string" ? config.url.split("?")[0] : ""
			const routeAssetId = winupdateDetailAssetId(getPathname())
			if (!routeAssetId) return config

			const baseMatch = url.match(/(?:^|\/)asset\/bases\/([^/]+)\/?$/)
			if (baseMatch && routeAssetId === baseMatch[1]) {
				generation += 1
				config.__winupdateDetail = {
					kind: "base",
					assetId: baseMatch[1],
					generation,
				}
				return config
			}

			if (isDetailCategoriesCall(url, config?.params, routeAssetId)) {
				config.__winupdateDetail = {
					kind: "categories",
					assetId: routeAssetId,
					generation,
				}
			}
		} catch (e) {
			// never break the host application's requests
			console.warn("[winupdate] detail tab request stamp failed:", e)
		}
		return config
	}

	function onResponse(response) {
		try {
			const stamp = response?.config?.__winupdateDetail
			if (!stamp) return response
			const currentAssetId = winupdateDetailAssetId(getPathname())

			if (stamp.kind === "base") {
				// Record the OS only from the latest base request and only
				// while the route still shows the same asset; a late response
				// from a previous asset must not clobber the recorded state.
				if (
					stamp.generation === generation &&
					currentAssetId === stamp.assetId
				) {
					recordedAssetId = stamp.assetId
					recordedOs = response.data?.osname ?? ""
					state.assetId = recordedAssetId
					state.osname = recordedOs
					state.generation = generation
					// a new asset invalidates any previous injection
					state.injectedAssetId = null
					notify()
				}
				return response
			}

			// categories call: inject only when the route still shows the
			// asset the call was made for, the recorded base belongs to that
			// same asset, and the asset is a Windows machine.
			if (currentAssetId !== stamp.assetId) return response
			if (recordedAssetId !== stamp.assetId) return response
			if (!/windows/i.test(recordedOs)) return response

			const { data, injected } = injectDetailCategory(response.data)
			if (!injected) return response
			state.injectedAssetId = stamp.assetId
			notify()
			// clone the response envelope as well: never hand out a mutated
			// shared object
			return { ...response, data }
		} catch (e) {
			// never break the host application, but leave a diagnostic
			console.warn("[winupdate] detail category injection failed:", e)
			return response
		}
	}

	return { onRequest, onResponse }
}

// Hide the "no inventory" fallback core renders inside our empty synthetic
// category; the teleported UI is the pane's only visible content. The rule
// is inert until a pane carries the winupdate-ext-pane class, and that class
// is only added after fail-closed unique identification (lib/assetTab.js).
function installStyle() {
	if (typeof document === "undefined") return
	if (document.getElementById("winupdate-ext-style")) return
	const style = document.createElement("style")
	style.id = "winupdate-ext-style"
	style.textContent =
		".winupdate-ext-pane > *:not(.winupdate-ext-mount){display:none !important;}"
	document.head.appendChild(style)
}

// Wire the interceptors into the shared axios client. Compatible with
// extensions that wrap http.get (pkgmgr): this never replaces or wraps
// http.get itself, it only appends to the axios interceptor chain.
// Returns true when this call performed the installation.
export function installDetailTab(api) {
	const http = api?.http
	if (!http || http.__winupdateDetailTab) return false
	if (!http.interceptors?.request || !http.interceptors?.response) return false
	http.__winupdateDetailTab = true

	const { onRequest, onResponse } = createDetailTabInterceptor()
	http.interceptors.request.use(onRequest)
	http.interceptors.response.use(onResponse)
	installStyle()
	return true
}
