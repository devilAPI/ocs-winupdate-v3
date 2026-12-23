// Validated, submitted filter snapshot for the History tab.
//
// Live inputs are read ONLY when the user submits the filter form
// (applyFilters). Page changes, sorting, reloads and exports always use the
// last validated snapshot (component data `appliedFilters`), so half-typed
// input never leaks into a request.

// Builds a validated snapshot from the live inputs. Throws an Error with
// `invalidAssetMessage` when the asset filter is not a positive integer.
export function buildHistoryFilterSnapshot(
	{ assetFilter, statusFilter, kbFilter } = {},
	invalidAssetMessage = "Invalid asset id"
) {
	const filters = {}
	const assetRaw = String(assetFilter ?? "").trim()
	if (assetRaw) {
		const assetId = Number(assetRaw)
		if (!/^[0-9]+$/.test(assetRaw) || !Number.isSafeInteger(assetId) || assetId < 1) {
			throw new Error(invalidAssetMessage)
		}
		filters.asset = assetId
	}
	if (statusFilter) filters.status = statusFilter
	const kb = String(kbFilter ?? "").trim()
	if (kb) filters.kb = kb
	return filters
}

// Shallow comparison of two filter snapshots (missing key === empty value).
export function sameFilters(a, b) {
	const keys = new Set([...Object.keys(a || {}), ...Object.keys(b || {})])
	for (const key of keys) {
		if ((a?.[key] ?? "") !== (b?.[key] ?? "")) return false
	}
	return true
}
