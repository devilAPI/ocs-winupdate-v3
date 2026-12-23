// Locale parity check for the winupdate extension frontend.
// - all three locales parse and expose identical key sets
// - no category.* overrides remain (the synthetic tab uses the internal
//   name "WinUpd WIN" and the localized winupdate.machine_section_title)
//
// Run: node --test tests/   (from winupdate/frontend/winupdate)
import test from "node:test"
import assert from "node:assert/strict"
import { readFileSync } from "node:fs"
import { dirname, join } from "node:path"
import { fileURLToPath } from "node:url"

const localesDir = join(
	dirname(fileURLToPath(import.meta.url)),
	"..",
	"locales"
)
const locales = ["en", "fr", "de"]

function flatten(obj, prefix = "") {
	const keys = new Set()
	for (const [key, value] of Object.entries(obj)) {
		const path = prefix ? `${prefix}.${key}` : key
		if (value && typeof value === "object" && !Array.isArray(value)) {
			for (const sub of flatten(value, path)) keys.add(sub)
		} else {
			keys.add(path)
		}
	}
	return keys
}

const sets = {}
for (const loc of locales) {
	sets[loc] = flatten(JSON.parse(readFileSync(join(localesDir, `${loc}.json`), "utf8")))
}

test("all locales parse and have identical key sets", () => {
	for (const a of locales) {
		for (const b of locales) {
			if (a === b) continue
			const missing = [...sets[a]].filter((k) => !sets[b].has(k))
			assert.deepEqual(missing, [], `${b}.json misses keys present in ${a}.json`)
		}
	}
})

test("no category.* locale overrides remain", () => {
	for (const loc of locales) {
		const categoryKeys = [...sets[loc]].filter((k) => k.startsWith("category."))
		assert.deepEqual(categoryKeys, [], `${loc}.json must not override category.*`)
	}
})

test("required keys exist in every locale", () => {
	for (const loc of locales) {
		for (const required of [
			"winupdate.machine_section_title",
			"winupdate.export_csv",
			"winupdate.no_data_for_machine",
			"winupdate.invalid_asset_id",
		]) {
			assert.ok(sets[loc].has(required), `${loc}.json misses ${required}`)
		}
	}
})
