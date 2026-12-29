// Tests for the shared Version & updates card (components/VersionUpdatesCard.js,
// the suite-wide vendored implementation per STYLEGUIDE.md §4.2): diagnostics
// computed/methods exercised through the real code with a hand-built context
// (the way Vue would call them), plus both loading modes (parent-provided
// version vs self-fetch).
//
// The GitHub lookup itself lives in lib/updateCheck.js and is covered there;
// here refreshUpdateInfo is stubbed or fetch is stubbed so the tests never
// touch the network.
import test from "node:test"
import assert from "node:assert/strict"

import { createComponent } from "../components/VersionUpdatesCard.js"
import { LatestRequestGate } from "../lib/request.js"
import { CONSOLE_VERSION } from "../lib/version.js"

const api = {
	getComponent: () => ({}),
	http: { get: async () => ({ data: {} }) },
}

// data + methods + computed bound to the same context, like Vue does.
// Props are plain properties on the context.
async function cardCtx(props = {}, overrides = {}) {
	const options = await createComponent(api)
	const ctx = {
		$t: (key, params) => (params ? `${key}:${JSON.stringify(params)}` : key),
		$i18n: { locale: "en" },
		gate: new LatestRequestGate(),
		settingsUrl: "winupdate/settings/",
		installedVersion: null,
		repoUrl: "https://github.com/devilAPI/ocs-winupdate-v3",
		i18n: "winupdate",
		extensionName: "WinUpdate",
		...props,
	}
	Object.assign(ctx, options.data.call(ctx))
	for (const [name, fn] of Object.entries(options.methods || {})) {
		ctx[name] = fn
	}
	for (const [name, fn] of Object.entries(options.computed || {})) {
		Object.defineProperty(ctx, name, { get: () => fn.call(ctx), configurable: true })
	}
	Object.assign(ctx, overrides)
	return ctx
}

test("card title composes the extension name with the localized base title", async () => {
	const named = await cardCtx()
	assert.equal(named.cardTitle, "WinUpdate — winupdate.version_title")
	const bare = await cardCtx({ extensionName: "" })
	assert.equal(bare.cardTitle, "winupdate.version_title")
})

test("a parent-provided version skips the settings fetch", async () => {
	let fetched = false
	api.http.get = async () => {
		fetched = true
		return { data: { installed_version: "9.9.9" } }
	}
	const ctx = await cardCtx(
		{ installedVersion: "1.5.0" },
		{ refreshUpdateInfo: async () => {} }
	)
	await ctx.load()
	assert.equal(fetched, false)
	assert.equal(ctx.backendVersion, "1.5.0")
	assert.equal(ctx.errored, false)
})

test("an explicitly empty provided version stays empty (backend reports nothing)", async () => {
	let fetched = false
	api.http.get = async () => {
		fetched = true
		return { data: { installed_version: "9.9.9" } }
	}
	const ctx = await cardCtx({ installedVersion: "" }, { refreshUpdateInfo: async () => {} })
	await ctx.load()
	assert.equal(fetched, false)
	assert.equal(ctx.backendVersion, "")
	assert.equal(ctx.backendVersionMissing, true)
})

test("self-fetch mode reads installed_version from the settings endpoint", async () => {
	api.http.get = async () => ({ data: { installed_version: "1.2.3" } })
	const ctx = await cardCtx({ installedVersion: null }, { refreshUpdateInfo: async () => {} })
	await ctx.load()
	assert.equal(ctx.backendVersion, "1.2.3")
	assert.equal(ctx.errored, false)
	assert.equal(ctx.loading, false)
})

test("self-fetch mode surfaces a request error instead of an empty card", async () => {
	api.http.get = async () => {
		throw new Error("Network Error")
	}
	const ctx = await cardCtx({ installedVersion: null }, { refreshUpdateInfo: async () => {} })
	await ctx.load()
	assert.equal(ctx.errored, true)
	assert.equal(ctx.errormsg, "Network Error")
	assert.equal(ctx.loading, false)
})

test("backend and console versions agreeing produce no warning", async () => {
	const ctx = await cardCtx({ installedVersion: CONSOLE_VERSION })
	assert.equal(ctx.backendVersionMissing, false)
	assert.equal(ctx.versionMismatch, false)
})

test("a half-finished deployment is named, not hidden", async () => {
	const missing = await cardCtx({ installedVersion: "" })
	assert.equal(missing.backendVersionMissing, true)
	assert.match(missing.updateInfoMessage, /version_backend_missing/)
	assert.equal(missing.updateInfoClass, "text-warning")

	const mismatched = await cardCtx({ installedVersion: "1.4.0" })
	assert.equal(mismatched.versionMismatch, true)
	assert.equal(mismatched.consoleOlderThanBackend, false)
	assert.match(mismatched.updateInfoMessage, /version_mismatch/)
	assert.equal(mismatched.updateInfoClass, "text-warning")
})

test("a backend newer than the console names the stale frontend bundle", async () => {
	// the operator restarted the app server, but the browser still runs the
	// old frontend files: the hint must point at the frontend, not the server
	const ctx = await cardCtx({ installedVersion: "1.7.0" })
	assert.equal(ctx.versionMismatch, true)
	assert.equal(ctx.consoleOlderThanBackend, true)
	assert.match(ctx.updateInfoMessage, /^winupdate\.version_mismatch_console_older/)
	assert.equal(ctx.updateInfoClass, "text-warning")
})

test("update info distinguishes up to date, outdated and unreachable", async () => {
	const upToDate = await cardCtx(
		{ installedVersion: CONSOLE_VERSION },
		{
			latestRelease: { version: CONSOLE_VERSION, url: "u" },
			updateChecked: true,
		}
	)
	assert.equal(upToDate.updateAvailable, null)
	assert.equal(upToDate.updateInfoMessage, "winupdate.version_up_to_date")
	assert.equal(upToDate.updateInfoClass, "text-success")

	const outdated = await cardCtx(
		{ installedVersion: "1.4.0" },
		{
			latestRelease: { version: "1.5.0", url: "u" },
			updateChecked: true,
		}
	)
	assert.deepEqual(outdated.updateAvailable, { version: "1.5.0", url: "u" })
	assert.equal(outdated.updateInfoClass, "text-warning")

	const unreachable = await cardCtx(
		{ installedVersion: CONSOLE_VERSION },
		{ updateChecked: true }
	)
	assert.equal(unreachable.updateInfoMessage, "winupdate.version_check_failed")
})

test("a failed manual check keeps the release already shown", async () => {
	const previous = { version: "1.6.0", url: "https://x/rel" }
	const ctx = await cardCtx(
		{ installedVersion: "1.5.0" },
		{ latestRelease: previous }
	)
	// offline: fetchLatestRelease must fail silent, not blank the card
	const realFetch = globalThis.fetch
	globalThis.fetch = async () => {
		throw new Error("offline")
	}
	try {
		await ctx.refreshUpdateInfo(true)
	} finally {
		globalThis.fetch = realFetch
	}
	assert.deepEqual(ctx.latestRelease, previous)
	assert.equal(ctx.updateChecked, true)
	assert.equal(ctx.checkingUpdate, false)
})
