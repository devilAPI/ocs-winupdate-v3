// localStorage-like shim for tests
function lsStore(initial = {}) {
	const m = new Map(Object.entries(initial))
	return {
		getItem: (k) => (m.has(k) ? m.get(k) : null),
		setItem: (k, v) => m.set(k, String(v)),
		removeItem: (k) => m.delete(k),
	}
}

// Node tests for lib/updateCheck.js: version comparison, cache, fail-silent.
import test from "node:test"
import assert from "node:assert/strict"

import {
	checkForUpdate,
	isNewerVersion,
	parseVersion,
} from "../lib/updateCheck.js"

test("parseVersion handles v-prefix and rejects junk", () => {
	assert.deepEqual(parseVersion("v1.2.3"), [1, 2, 3])
	assert.deepEqual(parseVersion("1.2.3"), [1, 2, 3])
	assert.equal(parseVersion("1.2"), null)
	assert.equal(parseVersion(""), null)
	assert.equal(parseVersion(null), null)
	assert.equal(parseVersion("latest"), null)
})

test("isNewerVersion is strict and fails closed", () => {
	assert.equal(isNewerVersion("v1.3.0", "1.2.3"), true)
	assert.equal(isNewerVersion("1.2.4", "1.2.3"), true)
	assert.equal(isNewerVersion("2.0.0", "1.9.9"), true)
	assert.equal(isNewerVersion("1.2.3", "1.2.3"), false)
	assert.equal(isNewerVersion("1.2.2", "1.2.3"), false)
	// malformed values never produce a notice
	assert.equal(isNewerVersion("latest", "1.2.3"), false)
	assert.equal(isNewerVersion("1.2.3", ""), false)
	assert.equal(isNewerVersion("", "1.2.3"), false)
})

function okFetch(version, url) {
	return async () => ({
		ok: true,
		json: async () => ({ tag_name: `v${version}`, html_url: url }),
	})
}

test("checkForUpdate resolves {version, url} for a newer release", async () => {
	const out = await checkForUpdate("1.1.0", {
		fetchImpl: okFetch("1.2.0", "https://github.com/x/rel"),
		storage: lsStore(),
	})
	assert.deepEqual(out, { version: "1.2.0", url: "https://github.com/x/rel" })
})

test("checkForUpdate returns null when up to date", async () => {
	const out = await checkForUpdate("1.2.0", {
		fetchImpl: okFetch("1.2.0", "https://github.com/x/rel"),
		storage: lsStore(),
	})
	assert.equal(out, null)
})

test("checkForUpdate uses the cache without fetching", async () => {
	let fetched = 0
	const storage = lsStore()
	storage.setItem(
		"winupdate_latest_release",
		JSON.stringify({
			ts: Date.now(),
			version: "1.3.0",
			url: "https://github.com/x/cached",
		})
	)
	const fetchImpl = async () => {
		fetched += 1
		throw new Error("must not be called")
	}
	const out = await checkForUpdate("1.2.0", { fetchImpl, storage })
	assert.equal(fetched, 0)
	assert.deepEqual(out, { version: "1.3.0", url: "https://github.com/x/cached" })
})

test("expired cache triggers a fresh fetch", async () => {
	const storage = lsStore()
	storage.setItem(
		"winupdate_latest_release",
		JSON.stringify({ ts: Date.now() - 2 * 60 * 60 * 1000, version: "1.3.0", url: "u" })
	)
	const out = await checkForUpdate("1.2.0", {
		fetchImpl: okFetch("1.4.0", "https://github.com/x/new"),
		storage,
	})
	assert.deepEqual(out, { version: "1.4.0", url: "https://github.com/x/new" })
})

test("checkForUpdate fails silent on HTTP error, network error and bad payload", async () => {
	const storage = lsStore()
	assert.equal(
		await checkForUpdate("1.2.0", { fetchImpl: async () => ({ ok: false }), storage }),
		null
	)
	assert.equal(
		await checkForUpdate("1.2.0", {
			fetchImpl: async () => {
				throw new Error("offline")
			},
			storage,
		}),
		null
	)
	assert.equal(
		await checkForUpdate("1.2.0", {
			fetchImpl: async () => ({
				ok: true,
				json: async () => ({ tag_name: "nope" }),
			}),
			storage,
		}),
		null
	)
})

test("checkForUpdate skips entirely without an installed version", async () => {
	let fetched = 0
	assert.equal(
		await checkForUpdate("", {
			fetchImpl: async () => {
				fetched += 1
			},
			storage: lsStore(),
		}),
		null
	)
	assert.equal(fetched, 0)
})
