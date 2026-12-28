// Update notice support: compare the installed extension version against
// the latest GitHub release.
//
// checkForUpdate() is strictly best-effort: any error (offline, GitHub
// unreachable, API rate limit, missing storage) resolves to null and the
// dashboard never breaks. The last successful lookup is cached (1h TTL) so
// repeated dashboard visits do not hammer the GitHub API.

export const GITHUB_REPO_URL = "https://github.com/devilAPI/ocs-winupdate-v3"
export const LATEST_RELEASE_API =
	"https://api.github.com/repos/devilAPI/ocs-winupdate-v3/releases/latest"
export const UPDATE_CHECK_TTL_MS = 60 * 60 * 1000
const CACHE_KEY = "winupdate_latest_release"

// "v1.2.3" / "1.2.3" -> [1, 2, 3]; null when not a plain numeric triple
export function parseVersion(value) {
	const raw = String(value ?? "").trim()
	const match = raw.replace(/^v/i, "").match(/^(\d+)\.(\d+)\.(\d+)$/)
	if (!match) return null
	return [Number(match[1]), Number(match[2]), Number(match[3])]
}

// True only when latest is strictly newer than installed. Anything that
// cannot be parsed fails closed (no notice) - a malformed upstream value
// must never produce a nagging banner.
export function isNewerVersion(latest, installed) {
	const a = parseVersion(latest)
	const b = parseVersion(installed)
	if (!a || !b) return false
	for (let i = 0; i < 3; i++) {
		if (a[i] !== b[i]) return a[i] > b[i]
	}
	return false
}

// Resolves { version, url } when a newer release exists, else null.
// fetchImpl/storage/now are injectable for tests.
export async function checkForUpdate(
	installed,
	{ fetchImpl, storage, now = Date.now(), timeoutMs = 5000 } = {}
) {
	if (!installed || !parseVersion(installed)) return null
	const doFetch = fetchImpl ?? (typeof fetch === "function" ? fetch : null)
	if (!doFetch) return null
	const store =
		storage ??
		(typeof localStorage !== "undefined" ? localStorage : null)

	// cached lookup (fresh for UPDATE_CHECK_TTL_MS): no network at all
	let cached = null
	try {
		const raw = store?.getItem?.(CACHE_KEY)
		if (raw) {
			const data = JSON.parse(raw)
			if (
				data &&
				typeof data.ts === "number" &&
				now - data.ts < UPDATE_CHECK_TTL_MS &&
				data.version &&
				data.url
			) {
				cached = data
			}
		}
	} catch (e) {
		cached = null
	}
	if (cached) {
		return isNewerVersion(cached.version, installed)
			? { version: cached.version, url: cached.url }
			: null
	}

	// bounded fetch with an abort timeout
	let controller = null
	let timer = null
	if (typeof AbortController === "function") {
		controller = new AbortController()
		timer = setTimeout(() => controller.abort(), timeoutMs)
		if (typeof timer?.unref === "function") timer.unref()
	}
	try {
		const res = await doFetch(LATEST_RELEASE_API, {
			signal: controller?.signal,
			headers: { Accept: "application/vnd.github+json" },
		})
		if (!res || !res.ok) return null
		const data = await res.json()
		const version = String(data?.tag_name || "").replace(/^v/, "")
		if (!parseVersion(version)) return null
		const url = String(data?.html_url || "").startsWith("http")
			? String(data.html_url)
			: `${GITHUB_REPO_URL}/releases/latest`
		try {
			store?.setItem?.(CACHE_KEY, JSON.stringify({ ts: now, version, url }))
		} catch (e) {
			/* storage unavailable: ignore */
		}
		return isNewerVersion(version, installed) ? { version, url } : null
	} catch (e) {
		return null // offline / timeout / rate limit: no notice
	} finally {
		if (timer) clearTimeout(timer)
	}
}
