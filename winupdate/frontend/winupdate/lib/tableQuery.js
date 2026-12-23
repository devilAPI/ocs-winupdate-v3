// Deterministic query state for core Datatable server-side pagination.
//
// The core Datatable (serverSide mode) emits `change-query` with
// { limit, offset, search, ordering } whenever the page, page size, search
// or sorting changes. These helpers keep the parent's query state
// deterministic: identical query states never refetch, filter changes reset
// to the first page, and request params are built in a stable key order.

// Initial query mirroring the Datatable's own perPage initialization
// (localStorage "perPage", default 5) so the first load and the pagination
// UI agree on the page size.
export function initialTableQuery(storage = null) {
	let limit = 5
	try {
		const store = storage ?? (typeof localStorage !== "undefined" ? localStorage : null)
		const stored = Number(store?.getItem?.("perPage"))
		if (Number.isFinite(stored) && stored > 0) limit = stored
	} catch (e) {
		// localStorage unavailable: keep the default
	}
	return { limit, offset: 0, ordering: null, search: null }
}

// Normalizes a query-ish object to the canonical shape.
export function normalizeQuery(query = {}) {
	const limit = Number(query.limit)
	const offset = Number(query.offset)
	return {
		limit: Number.isFinite(limit) && limit > 0 ? limit : 5,
		offset: Number.isFinite(offset) && offset > 0 ? Math.floor(offset) : 0,
		ordering: query.ordering || null,
		search: query.search || null,
	}
}

// True when two query states describe the same request. Used to dedup
// change-query events that would otherwise refetch identical data (e.g. a
// page reset the parent already applied).
export function sameQuery(a, b) {
	const na = normalizeQuery(a)
	const nb = normalizeQuery(b)
	return (
		na.limit === nb.limit &&
		na.offset === nb.offset &&
		na.ordering === nb.ordering &&
		na.search === nb.search
	)
}

// Query state after a filter change: back to the first page.
export function resetPageQuery(query) {
	return { ...normalizeQuery(query), offset: 0 }
}

function appendFilters(params, filters) {
	for (const [key, value] of Object.entries(filters || {})) {
		if (value === null || value === undefined || value === "") continue
		params[key] = value
	}
	return params
}

// Params for one server-side page: limit/offset plus ordering/search and
// the component's own filters, in a stable key order.
export function buildTableParams(query, filters = {}) {
	const q = normalizeQuery(query)
	const params = { limit: q.limit }
	if (q.offset > 0) params.offset = q.offset
	if (q.ordering) params.ordering = q.ordering
	if (q.search) params.search = q.search
	return appendFilters(params, filters)
}

// Params for a complete export: the same filters, ordering and search as
// the list, but NEVER limit/offset - the backend export endpoints are
// unpaginated and return the full filtered set.
export function buildExportParams(query, filters = {}) {
	const q = normalizeQuery(query)
	const params = {}
	if (q.ordering) params.ordering = q.ordering
	if (q.search) params.search = q.search
	return appendFilters(params, filters)
}
