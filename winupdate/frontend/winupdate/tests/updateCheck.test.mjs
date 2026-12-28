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
	fetchLatestRelease,
	isNewerVersion,
	parseVersion,
	UPDATE_CHECK_TTL_MS,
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

// --- fetchLatestRelease: the manual "check for updates" path ---------------

test("fetchLatestRelease returns the latest release even when up to date", async () => {
	// Unlike checkForUpdate it does not compare: the dashboard needs the
	// concrete version to display, not a notice.
	const out = await fetchLatestRelease({
		fetchImpl: okFetch("1.3.1", "https://github.com/x/rel"),
		storage: lsStore(),
	})
	assert.deepEqual(out, { version: "1.3.1", url: "https://github.com/x/rel" })
})

test("fetchLatestRelease falls back to the releases page when html_url is junk", async () => {
	const out = await fetchLatestRelease({
		fetchImpl: async () => ({
			ok: true,
			json: async () => ({ tag_name: "v9.9.9", html_url: "javascript:alert(1)" }),
		}),
		storage: lsStore(),
	})
	assert.equal(out.version, "9.9.9")
	assert.ok(out.url.startsWith("https://github.com/devilAPI/ocs-winupdate-v3"))
})

test("fetchLatestRelease primes the cache and checkForUpdate reuses it", async () => {
	const storage = lsStore()
	let fetched = 0
	const fetchImpl = async () => {
		fetched += 1
		return { ok: true, json: async () => ({ tag_name: "v2.0.0", html_url: "https://x/y" }) }
	}
	await fetchLatestRelease({ fetchImpl, storage })
	assert.equal(fetched, 1)
	// no second network call: the cached value answers both paths
	const notice = await checkForUpdate("1.3.1", { fetchImpl, storage })
	assert.equal(fetched, 1)
	assert.deepEqual(notice, { version: "2.0.0", url: "https://x/y" })
})

test("fetchLatestRelease force=true bypasses a fresh cache", async () => {
	const storage = lsStore()
	storage.setItem(
		"winupdate_latest_release",
		JSON.stringify({ ts: Date.now(), version: "1.0.0", url: "https://x/old" })
	)
	let fetched = 0
	const out = await fetchLatestRelease({
		fetchImpl: async () => {
			fetched += 1
			return { ok: true, json: async () => ({ tag_name: "v3.0.0", html_url: "https://x/new" }) }
		},
		storage,
		force: true,
	})
	assert.equal(fetched, 1)
	assert.deepEqual(out, { version: "3.0.0", url: "https://x/new" })
})

test("fetchLatestRelease is silent on failure and never overwrites the cache", async () => {
	const storage = lsStore()
	const before = JSON.stringify({ ts: 1, version: "1.0.0", url: "https://x/old" })
	storage.setItem("winupdate_latest_release", before)
	assert.equal(
		await fetchLatestRelease({
			fetchImpl: async () => {
				throw new Error("offline")
			},
			storage,
			force: true,
		}),
		null
	)
	assert.equal(storage.getItem("winupdate_latest_release"), before)
})

test("a corrupt cache falls through to the network instead of throwing", async () => {
	const storage = lsStore()
	storage.setItem("winupdate_latest_release", "{not json")
	const out = await fetchLatestRelease({
		fetchImpl: okFetch("1.5.0", "https://x/rel"),
		storage,
	})
	assert.deepEqual(out, { version: "1.5.0", url: "https://x/rel" })
})

test("cache is ignored once the TTL has elapsed", async () => {
	const storage = lsStore()
	const now = Date.now()
	storage.setItem(
		"winupdate_latest_release",
		JSON.stringify({
			ts: now - UPDATE_CHECK_TTL_MS - 1,
			version: "1.0.0",
			url: "https://x/old",
		})
	)
	const out = await fetchLatestRelease({
		fetchImpl: okFetch("1.5.0", "https://x/new"),
		storage,
		now,
	})
	assert.deepEqual(out, { version: "1.5.0", url: "https://x/new" })
})

test("fetchLatestRelease works without any storage", async () => {
	// private mode / no localStorage: still resolves, just uncached
	const out = await fetchLatestRelease({
		fetchImpl: okFetch("1.4.2", "https://x/rel"),
		storage: null,
	})
	assert.deepEqual(out, { version: "1.4.2", url: "https://x/rel" })
})
