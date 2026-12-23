// Node regression tests for lib/assetTab.js: fail-closed identification of
// the synthetic asset tab. Duplicate or ambiguous matches must never be
// claimed (no marker, no hiding CSS class); a real "Windows Update" category
// must never be matched.
//
// Run: node --test tests/   (from winupdate/frontend/winupdate)
import test from "node:test"
import assert from "node:assert/strict"

import {
	TABLIST_SELECTOR,
	WINUPDATE_PANE_CLASS,
	WINUPDATE_TAB_MARKER,
	findMarkedTab,
	findUniqueCategoryTab,
	markCategoryTab,
	replaceTabLabel,
} from "../lib/assetTab.js"
import { WINUPDATE_DETAIL_CATEGORY_NAME } from "../lib/detailTab.js"

// --- minimal fake DOM -------------------------------------------------------

class FakeClassList {
	constructor() {
		this.classes = new Set()
	}
	add(name) {
		this.classes.add(name)
	}
	contains(name) {
		return this.classes.has(name)
	}
}

class FakeElement {
	constructor({ text = "", attrs = {} } = {}) {
		this.textContent = text
		this.attrs = { ...attrs }
		this.classList = new FakeClassList()
		this.isConnected = true
	}
	getAttribute(name) {
		return name in this.attrs ? this.attrs[name] : null
	}
	setAttribute(name, value) {
		this.attrs[name] = String(value)
	}
}

class FakeRoot {
	constructor({ links = [], panes = {} } = {}) {
		this.links = links
		this.panes = panes
	}
	querySelectorAll(selector) {
		if (selector === TABLIST_SELECTOR) return this.links
		return []
	}
	getElementById(id) {
		return this.panes[id] ?? null
	}
	querySelector(selector) {
		const match = selector.match(/^\[data-winupdate-(tab|pane)="([^"]+)"\]$/)
		if (!match) return null
		const [, kind, value] = match
		const attr = `data-winupdate-${kind}`
		const pool = kind === "tab" ? this.links : Object.values(this.panes)
		return pool.find((el) => el.getAttribute(attr) === value) ?? null
	}
}

function makeTab({ text, paneId = "pane-9100", withPane = true }) {
	const button = new FakeElement({
		text,
		attrs: paneId ? { "aria-controls": paneId } : {},
	})
	const pane = new FakeElement()
	const root = new FakeRoot({
		links: [button],
		panes: withPane && paneId ? { [paneId]: pane } : {},
	})
	return { root, button, pane }
}

// --- tests ------------------------------------------------------------------

test("unique internal-name match is identified with its pane", () => {
	const { root, button, pane } = makeTab({ text: WINUPDATE_DETAIL_CATEGORY_NAME })
	const found = findUniqueCategoryTab(root)
	assert.deepEqual(found, { button, pane })
	// identification alone must not mark anything
	assert.equal(button.getAttribute("data-winupdate-tab"), null)
	assert.equal(pane.classList.contains(WINUPDATE_PANE_CLASS), false)
})

test("duplicate internal-name tabs fail closed", () => {
	const { root, button, pane } = makeTab({ text: WINUPDATE_DETAIL_CATEGORY_NAME })
	const duplicate = new FakeElement({
		text: WINUPDATE_DETAIL_CATEGORY_NAME,
		attrs: { "aria-controls": "pane-other" },
	})
	root.links.push(duplicate)
	root.panes["pane-other"] = new FakeElement()

	const found = findUniqueCategoryTab(root)
	assert.equal(found, null, "duplicates must fail closed")
	// fail closed means: nothing marked, no hiding class anywhere
	for (const el of [button, duplicate]) {
		assert.equal(el.getAttribute("data-winupdate-tab"), null)
	}
	for (const p of Object.values(root.panes)) {
		assert.equal(p.classList.contains(WINUPDATE_PANE_CLASS), false)
		assert.equal(p.getAttribute("data-winupdate-pane"), null)
	}
	assert.ok(pane)
})

test("zero matches fail closed", () => {
	const root = new FakeRoot({
		links: [new FakeElement({ text: "Software" })],
		panes: {},
	})
	assert.equal(findUniqueCategoryTab(root), null)
})

test("a match without a pane fails closed", () => {
	const { root } = makeTab({
		text: WINUPDATE_DETAIL_CATEGORY_NAME,
		withPane: false,
	})
	assert.equal(findUniqueCategoryTab(root), null)
})

test("a match without aria-controls fails closed", () => {
	const { root } = makeTab({ text: WINUPDATE_DETAIL_CATEGORY_NAME, paneId: null })
	assert.equal(findUniqueCategoryTab(root), null)
})

test("a real 'Windows Update' category is never claimed", () => {
	// a real category tab with the display name must not match; only the
	// exact internal name does
	const realButton = new FakeElement({
		text: "Windows Update",
		attrs: { "aria-controls": "pane-real" },
	})
	const realPane = new FakeElement()
	const ours = makeTab({ text: WINUPDATE_DETAIL_CATEGORY_NAME })
	const root = new FakeRoot({
		links: [realButton, ours.button],
		panes: { "pane-real": realPane, "pane-9100": ours.pane },
	})

	const found = findUniqueCategoryTab(root)
	assert.deepEqual(found, { button: ours.button, pane: ours.pane })
	assert.notEqual(found.button, realButton)

	// and when ONLY the real category exists, nothing is found at all
	const onlyReal = new FakeRoot({
		links: [realButton],
		panes: { "pane-real": realPane },
	})
	assert.equal(findUniqueCategoryTab(onlyReal), null)
})

test("lookup trims surrounding whitespace of the tab label", () => {
	const { root, button, pane } = makeTab({ text: `  ${WINUPDATE_DETAIL_CATEGORY_NAME}\n` })
	assert.deepEqual(findUniqueCategoryTab(root), { button, pane })
})

test("markCategoryTab sets both markers and the hiding class", () => {
	const { button, pane } = makeTab({ text: WINUPDATE_DETAIL_CATEGORY_NAME })
	markCategoryTab(button, pane)
	assert.equal(button.getAttribute("data-winupdate-tab"), WINUPDATE_TAB_MARKER)
	assert.equal(pane.getAttribute("data-winupdate-pane"), WINUPDATE_TAB_MARKER)
	assert.equal(pane.classList.contains(WINUPDATE_PANE_CLASS), true)
	assert.equal(WINUPDATE_TAB_MARKER, "9100")
})

test("later lookups use the marker, not the label text", () => {
	const { root, button, pane } = makeTab({ text: WINUPDATE_DETAIL_CATEGORY_NAME })
	markCategoryTab(button, pane)
	// label replaced with the localized title: name lookup would fail now
	button.textContent = "Windows Update"

	const found = findMarkedTab(root)
	assert.deepEqual(found, { button, pane })
	assert.equal(findUniqueCategoryTab(root), null, "name lookup no longer matches")
})

test("findMarkedTab requires both markers", () => {
	const { root, button, pane } = makeTab({ text: WINUPDATE_DETAIL_CATEGORY_NAME })
	button.setAttribute("data-winupdate-tab", WINUPDATE_TAB_MARKER)
	assert.equal(findMarkedTab(root), null, "button marker alone is not enough")
	pane.setAttribute("data-winupdate-pane", WINUPDATE_TAB_MARKER)
	assert.deepEqual(findMarkedTab(root), { button, pane })
})

test("replaceTabLabel only replaces the internal name or our own previous label", () => {
	const button = new FakeElement({ text: WINUPDATE_DETAIL_CATEGORY_NAME })
	assert.equal(replaceTabLabel(button, "Windows Update"), true)
	assert.equal(button.textContent, "Windows Update")

	// locale change: previous label may be replaced
	assert.equal(replaceTabLabel(button, "Windows-Update", WINUPDATE_DETAIL_CATEGORY_NAME, "Windows Update"), true)
	assert.equal(button.textContent, "Windows-Update")

	// a foreign label is never clobbered
	const foreign = new FakeElement({ text: "Something else" })
	assert.equal(replaceTabLabel(foreign, "Windows Update"), false)
	assert.equal(foreign.textContent, "Something else")
})

test("broken roots fail closed instead of throwing", () => {
	const broken = {
		querySelectorAll() {
			throw new Error("boom")
		},
		getElementById() {
			throw new Error("boom")
		},
		querySelector() {
			throw new Error("boom")
		},
	}
	assert.equal(findUniqueCategoryTab(broken), null)
	assert.equal(findMarkedTab(broken), null)
})
