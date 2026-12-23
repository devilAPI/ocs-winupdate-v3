// Node regression tests for lib/tableQuery.js and the LatestRequestGate from
// lib/request.js: deterministic server-side query state, one bounded request
// per page, filter page reset, and abort/generation race handling.
//
// Run: node --test tests/   (from winupdate/frontend/winupdate)
import test from "node:test"
import assert from "node:assert/strict"

import {
	buildExportParams,
	buildTableParams,
	initialTableQuery,
	normalizeQuery,
	resetPageQuery,
	sameQuery,
} from "../lib/tableQuery.js"
import { LatestRequestGate } from "../lib/request.js"

test("initialTableQuery mirrors the Datatable perPage initialization", () => {
	assert.deepEqual(initialTableQuery(null), {
		limit: 5,
		offset: 0,
		ordering: null,
		search: null,
	})
	assert.equal(
		initialTableQuery({ getItem: () => "25" }).limit,
		25,
		"stored perPage wins"
	)
	assert.equal(initialTableQuery({ getItem: () => "abc" }).limit, 5)
	assert.equal(initialTableQuery({ getItem: () => "-3" }).limit, 5)
	assert.equal(initialTableQuery({ getItem: () => null }).limit, 5)
	assert.equal(
		initialTableQuery({
			getItem: () => {
				throw new Error("denied")
			},
		}).limit,
		5,
		"throwing storage falls back to the default"
	)
})

test("normalizeQuery canonicalizes limits, offsets, ordering and search", () => {
	assert.deepEqual(normalizeQuery({}), {
		limit: 5,
		offset: 0,
		ordering: null,
		search: null,
	})
	assert.deepEqual(normalizeQuery({ limit: "25", offset: "10" }), {
		limit: 25,
		offset: 10,
		ordering: null,
		search: null,
	})
	assert.equal(normalizeQuery({ limit: 0 }).limit, 5)
	assert.equal(normalizeQuery({ limit: -1 }).limit, 5)
	assert.equal(normalizeQuery({ offset: -5 }).offset, 0)
	assert.equal(normalizeQuery({ offset: 2.9 }).offset, 2)
	assert.equal(normalizeQuery({ ordering: "" }).ordering, null)
	assert.equal(normalizeQuery({ search: "" }).search, null)
	assert.equal(normalizeQuery({ ordering: "-date" }).ordering, "-date")
})

test("sameQuery dedupes identical query states", () => {
	const a = { limit: 25, offset: 0, ordering: null, search: null }
	assert.equal(sameQuery(a, { ...a }), true)
	assert.equal(sameQuery(a, { ...a, offset: 25 }), false)
	assert.equal(sameQuery(a, { ...a, limit: 10 }), false)
	assert.equal(sameQuery(a, { ...a, ordering: "kb" }), false)
	assert.equal(sameQuery(a, { ...a, search: "x" }), false)
	// normalized equivalents compare equal
	assert.equal(sameQuery(a, { limit: "25", offset: 0 }), true)
	assert.equal(
		sameQuery(
			{ limit: 5, offset: 0, ordering: null, search: "" },
			{ limit: 5, offset: 0, ordering: undefined, search: null }
		),
		true
	)
})

test("resetPageQuery returns to the first page and keeps the rest", () => {
	assert.deepEqual(
		resetPageQuery({ limit: 25, offset: 50, ordering: "-date", search: "x" }),
		{ limit: 25, offset: 0, ordering: "-date", search: "x" }
	)
})

test("buildTableParams produces one bounded page request in stable key order", () => {
	const params = buildTableParams(
		{ limit: 25, offset: 50, ordering: "-date", search: "kb" },
		{ asset: 7, status: "failed" }
	)
	assert.deepEqual(params, {
		limit: 25,
		offset: 50,
		ordering: "-date",
		search: "kb",
		asset: 7,
		status: "failed",
	})
	assert.deepEqual(Object.keys(params), [
		"limit",
		"offset",
		"ordering",
		"search",
		"asset",
		"status",
	])
	// deterministic: identical inputs serialize identically
	const again = buildTableParams(
		{ limit: 25, offset: 50, ordering: "-date", search: "kb" },
		{ asset: 7, status: "failed" }
	)
	assert.equal(JSON.stringify(again), JSON.stringify(params))
})

test("buildTableParams omits empty values and the offset on page one", () => {
	assert.deepEqual(buildTableParams({ limit: 25, offset: 0 }), { limit: 25 })
	assert.deepEqual(
		buildTableParams(
			{ limit: 25, offset: 0, ordering: null, search: "" },
			{ asset: "", status: null, kb: undefined }
		),
		{ limit: 25 }
	)
})

test("buildExportParams never paginates: complete filtered export", () => {
	const params = buildExportParams(
		{ limit: 25, offset: 500, ordering: "kb", search: "x" },
		{ asset: 7, status: "failed", kb: "KB5031354" }
	)
	assert.deepEqual(params, {
		ordering: "kb",
		search: "x",
		asset: 7,
		status: "failed",
		kb: "KB5031354",
	})
	assert.equal("limit" in params, false)
	assert.equal("offset" in params, false)
	assert.deepEqual(buildExportParams({ limit: 5, offset: 0 }), {})
})

test("LatestRequestGate: a new begin aborts and invalidates the previous request", () => {
	const gate = new LatestRequestGate()
	const first = gate.begin()
	const second = gate.begin()

	assert.equal(first.signal.aborted, true, "previous request is aborted")
	assert.equal(second.signal.aborted, false)
	assert.equal(gate.isCurrent(first), false, "stale token is not current")
	assert.equal(gate.isCurrent(second), true)
	assert.equal(gate.finish(first), false, "stale finish does not clear state")
	assert.equal(gate.finish(second), true)
})

test("LatestRequestGate: cancel aborts in-flight work and invalidates tokens", () => {
	const gate = new LatestRequestGate()
	const token = gate.begin()
	gate.cancel()
	assert.equal(token.signal.aborted, true)
	assert.equal(gate.isCurrent(token), false)
	assert.equal(gate.finish(token), false)
})

test("race handling: out-of-order responses are dropped like the components do", async () => {
	const gate = new LatestRequestGate()
	const applied = []

	// mirrors the components' load() pattern: begin, await, check isCurrent
	async function load(value, delayMs) {
		const token = gate.begin()
		await new Promise((resolve) => setTimeout(resolve, delayMs))
		if (!gate.isCurrent(token)) return "dropped"
		applied.push(value)
		return value
	}

	const slow = load("first-page", 30)
	const fast = load("second-page", 5)
	assert.equal(await slow, "dropped", "late stale response must be dropped")
	assert.equal(await fast, "second-page")
	assert.deepEqual(applied, ["second-page"], "only the latest query is applied")
})

test("race handling: abort during a stale request does not clear the latest loading state", async () => {
	const gate = new LatestRequestGate()
	let loading = false

	async function load(delayMs) {
		const token = gate.begin()
		loading = true
		try {
			await new Promise((resolve, reject) => {
				const timer = setTimeout(resolve, delayMs)
				token.signal.addEventListener("abort", () => {
					clearTimeout(timer)
					reject(new DOMException("aborted", "AbortError"))
				})
			})
		} catch (e) {
			if (!gate.isCurrent(token)) return "aborted-stale"
			throw e
		} finally {
			if (gate.finish(token)) loading = false
		}
		return "done"
	}

	const stale = load(50)
	const current = load(5)
	assert.equal(await stale, "aborted-stale")
	assert.equal(await current, "done")
	assert.equal(loading, false, "loading cleared exactly once by the current request")
})
