// Settings-tab component tests: the deployment diagnostics and warnings,
// exercised through the real computed/method code with a hand-built context
// (the way Vue would call them). The Version & updates card itself is the
// shared vendored component and is covered in tests/versionCard.test.mjs.
import test from "node:test"
import assert from "node:assert/strict"

import { createComponent } from "../components/WinupdSettings.js"
import { LatestRequestGate } from "../lib/request.js"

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

test("the settings tab embeds the shared VersionUpdatesCard component", async () => {
	const options = await createComponent(api)
	assert.ok(options.components.VersionUpdatesCard)
	assert.equal(options.components.VersionUpdatesCard.name, "VersionUpdatesCard")
})

test("load() reads the settings endpoint into the diagnostics cards", async () => {
	const ctx = await settingsCtx()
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
	const ctx = await settingsCtx()
	api.http.get = async () => {
		throw new Error("Network Error")
	}
	await ctx.load()
	assert.equal(ctx.errored, true)
	assert.equal(ctx.errormsg, "Network Error")
	assert.equal(ctx.loading, false)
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
