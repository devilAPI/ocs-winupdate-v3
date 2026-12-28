// Per-tab permission mapping for the WinUpdate page.
//
// Each tab requires its own backend permissions; the page filters out
// unauthorized tabs and activates the first authorized one. The backend
// remains authoritative - this only controls what the UI mounts.
//
// - dashboard: aggregates machine state AND item statistics
// - machines:  per-machine state list
// - history:   update item list
// - settings:  version + deployment diagnostics (state view)
export const WINUPDATE_TAB_PERMISSIONS = {
	dashboard: ["winupdate_view_winupdstate", "winupdate_view_winupditem"],
	machines: ["winupdate_view_winupdstate"],
	history: ["winupdate_view_winupditem"],
	// the tab lists machines (state view) and the actions themselves
	actions: ["winupdate_view_winupdstate", "winupdate_view_winupdaction"],
	// settings shows the extension version and core deployment knobs - no
	// asset data, but it still requires the state view permission so a user
	// with no WinUpdate rights keeps getting the clean "no permission" page
	settings: ["winupdate_view_winupdstate"],
}

// Union of every tab's permissions. The localStorage permission cache fast
// path requires all of them; on any cache miss the page re-checks against
// the authoritative myaccount endpoint.
export const WINUPDATE_ALL_PERMISSIONS = [
	"winupdate_view_winupdstate",
	"winupdate_view_winupditem",
	"winupdate_view_winupdaction",
]

// tabs: [{ key, ... }]; granted: Set or array of permission codenames.
// Returns the subset of tabs the user may see, in original order.
export function filterAuthorizedTabs(tabs, granted) {
	const set = granted instanceof Set ? granted : new Set(granted || [])
	return (tabs || []).filter((tab) =>
		(WINUPDATE_TAB_PERMISSIONS[tab.key] || []).every((perm) => set.has(perm))
	)
}

// Picks the tab to activate: the requested one when authorized, otherwise
// the first authorized tab. Returns null when nothing is authorized.
export function chooseActiveTab(visibleTabs, requestedKey) {
	if (!visibleTabs || !visibleTabs.length) return null
	if (requestedKey && visibleTabs.some((tab) => tab.key === requestedKey)) {
		return requestedKey
	}
	return visibleTabs[0].key
}
