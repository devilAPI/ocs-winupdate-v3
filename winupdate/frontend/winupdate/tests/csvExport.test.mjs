// Node regression tests for lib/csvExport.js: complete filtered exports via
// the backend endpoints (never client-side partial exports).
//
// Run: node --test tests/   (from winupdate/frontend/winupdate)
import test from "node:test"
import assert from "node:assert/strict"

import {
	downloadCsv,
	filenameFromContentDisposition,
} from "../lib/csvExport.js"

test("filenameFromContentDisposition prefers the server filename", () => {
	assert.equal(
		filenameFromContentDisposition('attachment; filename="export.csv"', "fb.csv"),
		"export.csv"
	)
	assert.equal(
		filenameFromContentDisposition("attachment; filename=export.csv", "fb.csv"),
		"export.csv"
	)
	assert.equal(
		filenameFromContentDisposition(
			"attachment; filename*=UTF-8''winupdate%20items.csv",
			"fb.csv"
		),
		"winupdate items.csv"
	)
	assert.equal(filenameFromContentDisposition(null, "fb.csv"), "fb.csv")
	assert.equal(filenameFromContentDisposition("attachment", "fb.csv"), "fb.csv")
	assert.equal(filenameFromContentDisposition(undefined, "fb.csv"), "fb.csv")
})

test("downloadCsv fetches a blob from the export endpoint and saves it", async () => {
	const calls = []
	const http = {
		async get(url, config) {
			calls.push({ url, config })
			return {
				data: new Blob(["kb;title\nKB1;Update"]),
				headers: { get: () => 'attachment; filename="items.csv"' },
			}
		},
	}
	const clicked = []
	const revoked = []
	const fakeDocument = {
		createElement: () => ({
			href: null,
			attrs: {},
			setAttribute(name, value) {
				this.attrs[name] = value
			},
			click() {
				clicked.push(this)
			},
			remove() {},
		}),
		body: { appendChild() {} },
	}
	const fakeUrl = {
		createObjectURL: () => "blob:fake",
		revokeObjectURL: (href) => revoked.push(href),
	}
	const controller = new AbortController()

	const filename = await downloadCsv(
		http,
		"winupdate/items/export/",
		{ status: "failed", asset: 7 },
		"fallback.csv",
		{
			signal: controller.signal,
			document: fakeDocument,
			urlApi: fakeUrl,
		}
	)

	assert.equal(filename, "items.csv", "server Content-Disposition wins")
	assert.equal(calls.length, 1)
	assert.equal(calls[0].url, "winupdate/items/export/")
	assert.deepEqual(calls[0].config.params, { status: "failed", asset: 7 })
	assert.equal(calls[0].config.responseType, "blob")
	assert.equal(calls[0].config.signal, controller.signal)
	assert.equal(clicked.length, 1)
	assert.equal(clicked[0].attrs.download, "items.csv")
	assert.equal(clicked[0].href, "blob:fake")
	assert.deepEqual(revoked, ["blob:fake"], "object URL is always revoked")
})

test("downloadCsv falls back to the given filename without Content-Disposition", async () => {
	const http = {
		async get() {
			return { data: new Blob(["a"]), headers: {} }
		},
	}
	const clicked = []
	const fakeDocument = {
		createElement: () => ({
			setAttribute(name, value) {
				this[name] = value
			},
			click() {
				clicked.push(this)
			},
			remove() {},
		}),
		body: { appendChild() {} },
	}
	const fakeUrl = {
		createObjectURL: () => "blob:x",
		revokeObjectURL: () => {},
	}
	const filename = await downloadCsv(http, "winupdate/machines/export/", {}, "machines.csv", {
		document: fakeDocument,
		urlApi: fakeUrl,
	})
	assert.equal(filename, "machines.csv")
	assert.equal(clicked[0].download, "machines.csv")
})

test("downloadCsv revokes the object URL even when the click fails", async () => {
	const http = {
		async get() {
			return { data: new Blob(["a"]), headers: {} }
		},
	}
	const revoked = []
	const fakeDocument = {
		createElement: () => ({
			setAttribute() {},
			click() {
				throw new Error("click failed")
			},
			remove() {},
		}),
		body: { appendChild() {} },
	}
	const fakeUrl = {
		createObjectURL: () => "blob:y",
		revokeObjectURL: (href) => revoked.push(href),
	}
	await assert.rejects(
		downloadCsv(http, "x/export/", {}, "f.csv", {
			document: fakeDocument,
			urlApi: fakeUrl,
		}),
		/click failed/
	)
	assert.deepEqual(revoked, ["blob:y"])
})

test("downloadCsv checks the signal after the await and before link.click", async () => {
	const controller = new AbortController()
	// the response arrives, but the signal fires while it was in flight
	const http = {
		async get(url, config) {
			controller.abort()
			return { data: new Blob(["a"]), headers: {} }
		},
	}
	let clicked = 0
	let created = 0
	const fakeDocument = {
		createElement: () => {
			created++
			return { setAttribute() {}, click() { clicked++ }, remove() {} }
		},
		body: { appendChild() {} },
	}
	const fakeUrl = {
		createObjectURL: () => "blob:z",
		revokeObjectURL: () => {},
	}
	await assert.rejects(
		downloadCsv(http, "winupdate/items/export/", {}, "f.csv", {
			signal: controller.signal,
			document: fakeDocument,
			urlApi: fakeUrl,
		}),
		(err) => err.name === "AbortError"
	)
	assert.equal(clicked, 0, "no download may start for an aborted export")
	assert.equal(created, 0, "no DOM work before the abort check")
})
