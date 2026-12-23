// Fail-closed identification of the synthetic WinUpdate asset tab.
//
// The synthetic category (id 9100, internal name "WinUpd WIN", see
// lib/detailTab.js) is rendered by core as a real b-tab. This module finds
// that tab in the asset's vertical tablist WITHOUT ever claiming a real
// category:
//
// - The initial lookup matches the exact internal name "WinUpd WIN" within
//   #detail .nav-pills .nav-link and requires EXACTLY ONE match. On
//   duplicates (e.g. a real category with the same name) or ambiguity
//   (missing pane), it fails closed: no marker, no hiding CSS class, no data
//   load. A real "Windows Update" category is never matched because the
//   lookup never uses that string.
// - Only after unique identification are the button/pane marked with
//   data-winupdate-tab="9100" / data-winupdate-pane="9100" and the hiding
//   CSS class added; the visible label is then replaced with the localized
//   winupdate.machine_section_title.
// - Later lookups use the marker, not the label text.
//
// All functions take a Document-like root (querySelectorAll / querySelector
// / getElementById) so they are testable in Node with a fake DOM.

import { WINUPDATE_DETAIL_CATEGORY_ID, WINUPDATE_DETAIL_CATEGORY_NAME } from "./detailTab.js"

export const WINUPDATE_TAB_MARKER = String(WINUPDATE_DETAIL_CATEGORY_ID)
export const WINUPDATE_PANE_CLASS = "winupdate-ext-pane"

// Selector of the asset detail vertical tablist (core Detail.vue renders
// <b-tabs pills vertical> inside <div id="detail">).
export const TABLIST_SELECTOR = "#detail .nav-pills .nav-link"

// Initial lookup. Returns { button, pane } only when EXACTLY ONE tab button
// carries the exact internal name AND its pane exists; otherwise null
// (fail closed). Never adds classes or attributes itself.
export function findUniqueCategoryTab(
	root,
	internalName = WINUPDATE_DETAIL_CATEGORY_NAME
) {
	let links
	try {
		links = root.querySelectorAll(TABLIST_SELECTOR)
	} catch (e) {
		return null
	}
	const buttons = []
	for (const link of links) {
		if ((link.textContent || "").trim() !== internalName) continue
		buttons.push(link)
	}
	// exactly one match required; zero or duplicates both fail closed
	if (buttons.length !== 1) return null
	const button = buttons[0]
	const paneId = button.getAttribute("aria-controls") || ""
	if (!paneId) return null
	let pane = null
	try {
		pane = root.getElementById(paneId)
	} catch (e) {
		return null
	}
	if (!pane) return null
	return { button, pane }
}

// Marker-based lookup for subsequent identifications. Returns
// { button, pane } only when BOTH markers exist and belong to connected
// elements of the current document.
export function findMarkedTab(root) {
	let button = null
	let pane = null
	try {
		button = root.querySelector(`[data-winupdate-tab="${WINUPDATE_TAB_MARKER}"]`)
		pane = root.querySelector(`[data-winupdate-pane="${WINUPDATE_TAB_MARKER}"]`)
	} catch (e) {
		return null
	}
	if (!button || !pane) return null
	return { button, pane }
}

// Mark a uniquely identified tab. Adds the data markers and the hiding CSS
// class to the pane. Must only be called after findUniqueCategoryTab
// succeeded; on duplicates/ambiguity this is never reached.
export function markCategoryTab(button, pane) {
	button.setAttribute("data-winupdate-tab", WINUPDATE_TAB_MARKER)
	pane.setAttribute("data-winupdate-pane", WINUPDATE_TAB_MARKER)
	pane.classList.add(WINUPDATE_PANE_CLASS)
	return { button, pane }
}

// Replace the visible label with the localized title. Only touches the
// button while it still shows the exact internal name (initial replacement)
// or the previous label this extension applied (locale change), so a label
// set by someone else is never clobbered. Returns true when replaced.
export function replaceTabLabel(
	button,
	label,
	internalName = WINUPDATE_DETAIL_CATEGORY_NAME,
	previousLabel = null
) {
	const current = (button.textContent || "").trim()
	if (current !== internalName && !(previousLabel && current === previousLabel)) {
		return false
	}
	button.textContent = label
	return true
}
