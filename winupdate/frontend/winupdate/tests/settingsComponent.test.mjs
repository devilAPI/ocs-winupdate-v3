// Settings-tab component tests: the version card's diagnostics and the
// deployment warnings, exercised through the real computed/method code with a
// hand-built context (the way Vue would call them).
//
// The GitHub lookup itself lives in lib/updateCheck.js and is covered there;
// here refreshUpdateInfo is stubbed so the tests never touch the network.
import test from "node:test"
import assert from "node:assert/strict"

import { createComponent } from "../components/WinupdSettings.js"
import { LatestRequestGate } from "../lib/request.js"
import { CONSOLE_VERSION } from "../lib/version.js"

const api = {
	getComponent: () => ({}),
	importModule: async () => ({ createComponent: async () => ({ name: "Stub" }) }),
	http: { get: async () => ({ data: {} }) },
}

// data + methods + computed bound to the same context, like Vue does
async function settingsCtx(overrides = {}) {
	const options = await createComponent(api)
	const ctx = {
		...options.data(),
		gate: new LatestRequestGate(),
		$t: (key, params) => (params ? `${key}:${JSON.stringify(params)}` : key),
		$i18n: { locale: "en" },
	}
	for (const [name, fn] of Object.entries(options.methods || {})) {
		ctx[name] = fn
	}
	for (const [name, fn] of Object.entries(options.computed || {})) {
		Object.defineProperty(ctx, name, { get: () => fn.call(ctx), configurable: true })
	}
	Object.assign(ctx, overrides)
	return ctx
}

test("load() reads the settings endpoint into the version card", async () => {
	const ctx = await settingsCtx({
		refreshUpdateInfo: async () => {},
	})
	api.http.get = async () => ({
		data: {
			installed_version: "1.5.0",
			deployment: { enabled: true, execution_timeout: 1800 },
			agent: { frequency_hours: 1 },
		},
	})
	await ctx.load()
	assert.equal(ctx.installedVersion, "1.5.0")
	assert.equal(ctx.deployment.execution_timeout, 1800)
	assert.equal(ctx.agent.frequency_hours, 1)
	assert.equal(ctx.errored, false)
	assert.equal(ctx.loading, false)
})

test("load() surfaces a request error instead of an empty card", async () => {
	const ctx = await settingsCtx({ refreshUpdateInfo: async () => {} })
	api.http.get = async () => {
		throw new Error("Network Error")
	}
	await ctx.load()
	assert.equal(ctx.errored, true)
	assert.equal(ctx.errormsg, "Network Error")
	assert.equal(ctx.loading, false)
})

test("backend and console versions agreeing produce no warning", async () => {
	const ctx = await settingsCtx({ installedVersion: "1.5.0", consoleVersion: "1.5.0" })
	assert.equal(ctx.backendVersionMissing, false)
	assert.equal(ctx.versionMismatch, false)
})

test("a half-finished deployment is named, not hidden", async () => {
	const missing = await settingsCtx({ installedVersion: "", consoleVersion: "1.5.0" })
	assert.equal(missing.backendVersionMissing, true)
	assert.match(missing.updateInfoMessage, /version_backend_missing/)
	assert.equal(missing.updateInfoClass, "text-warning")

	const mismatched = await settingsCtx({
		installedVersion: "1.4.0",
		consoleVersion: "1.5.0",
	})
	assert.equal(mismatched.versionMismatch, true)
	assert.match(mismatched.updateInfoMessage, /version_mismatch/)
	assert.equal(mismatched.updateInfoClass, "text-warning")
})

test("update info distinguishes up to date, outdated and unreachable", async () => {
	const upToDate = await settingsCtx({
		installedVersion: CONSOLE_VERSION,
		latestRelease: { version: CONSOLE_VERSION, url: "u" },
		updateChecked: true,
	})
	assert.equal(upToDate.updateAvailable, null)
	assert.equal(upToDate.updateInfoMessage, "winupdate.version_up_to_date")
	assert.equal(upToDate.updateInfoClass, "text-success")

	const outdated = await settingsCtx({
		installedVersion: "1.4.0",
		latestRelease: { version: "1.5.0", url: "u" },
		updateChecked: true,
	})
	assert.deepEqual(outdated.updateAvailable, { version: "1.5.0", url: "u" })
	assert.equal(outdated.updateInfoClass, "text-warning")

	const unreachable = await settingsCtx({
		installedVersion: CONSOLE_VERSION,
		updateChecked: true,
	})
	assert.equal(unreachable.updateInfoMessage, "winupdate.version_check_failed")
})

test("a failed manual check keeps the release already shown", async () => {
	const previous = { version: "1.6.0", url: "https://x/rel" }
	const ctx = await settingsCtx({
		installedVersion: "1.5.0",
		latestRelease: previous,
	})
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

test("deployment warning explains pending actions", async () => {
	const disabled = await settingsCtx({ deployment: { enabled: false } })
	assert.equal(disabled.deploymentEnabled, false)
	assert.match(disabled.deploymentWarning, /settings_deployment_disabled/)
	assert.equal(disabled.deploymentWarningClass, "text-danger")

	const shortTimeout = await settingsCtx({
		deployment: { enabled: true, execution_timeout: 300 },
		agent: { frequency_hours: 1 },
	})
	assert.match(shortTimeout.deploymentWarning, /settings_deployment_short_timeout/)
	assert.equal(shortTimeout.deploymentWarningClass, "text-warning")

	const slowAgent = await settingsCtx({
		deployment: { enabled: true, execution_timeout: 1800 },
		agent: { frequency_hours: 4 },
	})
	assert.match(slowAgent.deploymentWarning, /settings_agent_frequency/)

	const healthy = await settingsCtx({
		deployment: { enabled: true, execution_timeout: 1800 },
		agent: { frequency_hours: 1 },
	})
	assert.equal(healthy.deploymentWarning, "")
})

test("value formatting never renders a bare null", async () => {
	const ctx = await settingsCtx()
	assert.equal(ctx.yesNo(true), "winupdate.settings_yes")
	assert.equal(ctx.yesNo(false), "winupdate.settings_no")
	assert.equal(ctx.yesNo(null), "winupdate.version_unknown")
	assert.equal(ctx.orUnknown(1800), "1800")
	assert.equal(ctx.orUnknown(null), "winupdate.version_unknown")
	assert.equal(ctx.orUnknown(""), "winupdate.version_unknown")
})
