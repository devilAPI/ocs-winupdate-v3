// Regression tests for lib/tabPermissions.js (review finding: per-tab
// permissions on the WinUpdate page).
import test from "node:test"
import assert from "node:assert/strict"

import {
	WINUPDATE_ALL_PERMISSIONS,
	chooseActiveTab,
	filterAuthorizedTabs,
} from "../lib/tabPermissions.js"

const TABS = [
	{ key: "dashboard", label: "winupdate.tab_dashboard" },
	{ key: "machines", label: "winupdate.tab_machines" },
	{ key: "history", label: "winupdate.tab_history" },
	{ key: "actions", label: "winupdate.tab_actions" },
]
const STATE = "winupdate_view_winupdstate"
const ITEM = "winupdate_view_winupditem"
const ACTION = "winupdate_view_winupdaction"

const keys = (tabs) => tabs.map((t) => t.key)

test("full permissions authorize every tab", () => {
	assert.deepEqual(keys(filterAuthorizedTabs(TABS, [STATE, ITEM, ACTION])), [
		"dashboard",
		"machines",
		"history",
		"actions",
	])
	assert.deepEqual(keys(filterAuthorizedTabs(TABS, new Set(WINUPDATE_ALL_PERMISSIONS))), [
		"dashboard",
		"machines",
		"history",
		"actions",
	])
})

test("state-only permission authorizes machines but not dashboard or history", () => {
	// dashboard aggregates item statistics too, so it needs both
	assert.deepEqual(keys(filterAuthorizedTabs(TABS, [STATE])), ["machines"])
})

test("item-only permission authorizes history but not dashboard or machines", () => {
	assert.deepEqual(keys(filterAuthorizedTabs(TABS, [ITEM])), ["history"])
})

test("action permission gates the actions tab independently", () => {
	// needs the machine list too (state view)
	assert.deepEqual(keys(filterAuthorizedTabs(TABS, [ACTION])), [])
	assert.deepEqual(keys(filterAuthorizedTabs(TABS, [ACTION, ITEM])), ["history"])
	assert.deepEqual(keys(filterAuthorizedTabs(TABS, [ACTION, STATE])), [
		"machines",
		"actions",
	])
})

test("no permissions authorizes nothing", () => {
	assert.deepEqual(filterAuthorizedTabs(TABS, []), [])
	assert.deepEqual(filterAuthorizedTabs(TABS, null), [])
	assert.deepEqual(filterAuthorizedTabs(TABS, ["unrelated_permission"]), [])
})

test("chooseActiveTab honors an authorized request, else the first authorized", () => {
	const all = filterAuthorizedTabs(TABS, [STATE, ITEM])
	assert.equal(chooseActiveTab(all, "history"), "history")
	assert.equal(chooseActiveTab(all, null), "dashboard")
	// requested tab not authorized -> first authorized
	const machinesOnly = filterAuthorizedTabs(TABS, [STATE])
	assert.equal(chooseActiveTab(machinesOnly, "history"), "machines")
	assert.equal(chooseActiveTab(machinesOnly, "dashboard"), "machines")
	// unknown requested key -> first authorized
	assert.equal(chooseActiveTab(all, "nope"), "dashboard")
	// nothing authorized -> null
	assert.equal(chooseActiveTab([], "dashboard"), null)
	assert.equal(chooseActiveTab(null, "dashboard"), null)
})
