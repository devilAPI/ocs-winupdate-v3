// Regression tests for lib/filters.js (review finding: History filters must
// be a validated snapshot, not live inputs).
import test from "node:test"
import assert from "node:assert/strict"

import { buildHistoryFilterSnapshot, sameFilters } from "../lib/filters.js"

test("buildHistoryFilterSnapshot validates and normalizes inputs", () => {
	assert.deepEqual(buildHistoryFilterSnapshot({}), {})
	assert.deepEqual(
		buildHistoryFilterSnapshot({ assetFilter: " 7 ", statusFilter: "failed", kbFilter: " KB1 " }),
		{ asset: 7, status: "failed", kb: "KB1" }
	)
	assert.deepEqual(buildHistoryFilterSnapshot({ assetFilter: "" }), {})
	assert.deepEqual(buildHistoryFilterSnapshot({ kbFilter: "   " }), {})
})

test("buildHistoryFilterSnapshot rejects invalid asset ids", () => {
	for (const bad of ["abc", "-1", "0", "1.5", "7x", "999999999999999999999"]) {
		assert.throws(
			() => buildHistoryFilterSnapshot({ assetFilter: bad }, "invalid asset"),
			(err) => err.message === "invalid asset",
			`asset filter ${bad} must be rejected`
		)
	}
})

test("sameFilters dedupes identical submissions", () => {
	assert.equal(sameFilters({}, {}), true)
	assert.equal(sameFilters({ asset: 7 }, { asset: 7 }), true)
	assert.equal(sameFilters({ asset: 7 }, {}), false)
	assert.equal(sameFilters({ asset: 7, kb: "KB1" }, { asset: 7 }), false)
	assert.equal(sameFilters({ status: "failed" }, { status: "succeeded" }), false)
	// missing key equals empty value
	assert.equal(sameFilters({ asset: 7 }, { asset: 7, kb: "" }), true)
	assert.equal(sameFilters(null, {}), true)
})
