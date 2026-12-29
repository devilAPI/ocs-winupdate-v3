// Shared "Version & updates" card — suite-wide contract (STYLEGUIDE.md §4.2).
//
// This file is vendored IDENTICALLY in ocs-winupdate-v3, ocs-runschedules and
// ocs-pkgmgr (together with lib/updateCheck.js, lib/version.js and
// lib/request.js). Only the props and the locale strings differ between
// extensions; any change to the card must land in all three repos in the same
// change set.
//
// The card answers: which version is actually loaded (backend vs console
// bundle), and is a newer release available (manual check bypasses the 1h
// cache). It names the two failure modes a version number alone cannot:
// *backend reports nothing* and *console and backend differ* — which is how a
// half-finished deployment becomes visible instead of silently serving stale
// code.
//
// Props:
// - settingsUrl:     backend diagnostics endpoint returning
//                    { installed_version } (used when installedVersion is not
//                    provided by the parent)
// - installedVersion: optional; when provided (string, possibly ""), the card
//                    skips its own fetch — the parent already loaded it
// - repoUrl:         project repository URL (release links)
// - i18n:            locale key prefix, e.g. "winupdate" (keys are
//                    "<i18n>.version_*", "<i18n>.update_available",
//                    "<i18n>.view_on_github")
// - extensionName:   display name composed into the card title:
//                    "<extensionName> — Version & updates"
import { LatestRequestGate, requestWithRetry } from "../lib/request.js"
import { fetchLatestRelease, isNewerVersion } from "../lib/updateCheck.js"
import { CONSOLE_VERSION } from "../lib/version.js"

export async function createComponent(api) {
	const Alert = api.getComponent("Alert")
	const Loader = api.getComponent("Loader")

	return {
		name: "VersionUpdatesCard",

		components: { Alert, Loader },

		props: {
			settingsUrl: { type: String, default: "" },
			installedVersion: { type: String, default: null },
			repoUrl: { type: String, required: true },
			i18n: { type: String, default: "" },
			extensionName: { type: String, default: "" },
		},

		data() {
			return {
				loading: false,
				errored: false,
				errormsg: null,
				backendVersion: this.installedVersion ?? "",
				consoleVersion: CONSOLE_VERSION,
				latestRelease: null,
				updateChecked: false,
				checkingUpdate: false,
			}
		},

		computed: {
			cardTitle() {
				const base = this.t("version_title")
				return this.extensionName ? `${this.extensionName} — ${base}` : base
			},
			updateAvailable() {
				if (!this.latestRelease || !this.backendVersion) return null
				return isNewerVersion(this.latestRelease.version, this.backendVersion)
					? this.latestRelease
					: null
			},
			// The application server still serves the previous Python code, so
			// the backend reports no version (or an older one) while the console
			// already runs the new build. Name that condition instead of showing
			// a bare "unknown".
			backendVersionMissing() {
				return !this.backendVersion
			},
			versionMismatch() {
				return Boolean(
					this.backendVersion &&
						this.backendVersion !== String(this.consoleVersion || "")
				)
			},
			// Direction matters: console newer than backend means the app
			// server was not restarted after the files were updated; backend
			// newer than console means the browser runs a stale frontend
			// bundle (files not redeployed or cached modules) — restarting
			// the app server cannot fix that.
			consoleOlderThanBackend() {
				return (
					this.versionMismatch &&
					isNewerVersion(this.backendVersion, String(this.consoleVersion || ""))
				)
			},
			updateInfoMessage() {
				if (this.backendVersionMissing) {
					return this.t("version_backend_missing", {
						console: this.consoleVersion,
					})
				}
				if (this.versionMismatch) {
					return this.consoleOlderThanBackend
						? this.t("version_mismatch_console_older", {
								backend: this.backendVersion,
								console: this.consoleVersion,
							})
						: this.t("version_mismatch", {
								backend: this.backendVersion,
								console: this.consoleVersion,
							})
				}
				if (!this.updateChecked || this.checkingUpdate) return ""
				if (!this.latestRelease) return this.t("version_check_failed")
				return this.updateAvailable
					? this.t("update_available", {
							version: this.latestRelease.version,
							installed: this.backendVersion,
						})
					: this.t("version_up_to_date")
			},
			updateInfoClass() {
				if (this.backendVersionMissing || this.versionMismatch) return "text-warning"
				if (!this.updateChecked || this.checkingUpdate) return "text-muted"
				if (!this.latestRelease) return "text-warning"
				return this.updateAvailable ? "text-warning" : "text-success"
			},
		},

		created() {
			this.gate = new LatestRequestGate()
		},

		beforeUnmount() {
			this.gate.cancel()
		},

		methods: {
			// Locale keys are namespaced per extension so the vendored file
			// stays identical while each extension keeps its own wording.
			t(key, params) {
				return this.$t(this.i18n ? `${this.i18n}.${key}` : key, params)
			},

			async load() {
				// Version provided by the parent (single shared settings
				// request): skip the fetch, keep "" as the honest
				// "backend reports nothing" value.
				if (this.installedVersion !== null) {
					this.backendVersion = this.installedVersion
					await this.refreshUpdateInfo(false)
					return
				}
				const token = this.gate.begin()
				this.loading = true
				this.errored = false
				this.errormsg = null
				try {
					const res = await requestWithRetry(api.http, this.settingsUrl, {
						signal: token.signal,
					})
					if (!this.gate.isCurrent(token)) return
					this.backendVersion = String(res?.data?.installed_version || "")
					// best-effort, cached, never blocks the card
					await this.refreshUpdateInfo(false)
				} catch (e) {
					if (!this.gate.isCurrent(token)) return
					this.errormsg = e?.message ?? String(e)
					this.errored = true
				} finally {
					if (this.gate.finish(token)) {
						this.loading = false
					}
				}
			},

			// Manual checks bypass the 1h cache; a failed check never removes
			// the previously shown release.
			async refreshUpdateInfo(force = true) {
				if (this.checkingUpdate) return
				this.checkingUpdate = true
				try {
					const latest = await fetchLatestRelease({ force })
					if (latest) this.latestRelease = latest
				} catch (e) {
					/* offline / rate limit: keep the previous value */
				} finally {
					this.updateChecked = true
					this.checkingUpdate = false
				}
			},
		},

		mounted() {
			this.load()
		},

		template: `
			<div class="card mb-3">
				<Alert v-if="errored" variant="danger" :message="errormsg" />
				<template v-else>
					<div class="card-header">{{ cardTitle }}</div>
					<div class="card-body">
						<Loader v-if="loading" />
						<template v-else>
							<dl class="row mb-2">
								<dt class="col-sm-4">{{ t('version_installed') }}</dt>
								<dd class="col-sm-8">
									{{ backendVersion || t('version_unknown') }}
									<span class="text-muted small d-block">{{ t('version_backend_hint') }}</span>
								</dd>
								<dt class="col-sm-4">{{ t('version_console') }}</dt>
								<dd class="col-sm-8">{{ consoleVersion || t('version_unknown') }}</dd>
								<dt class="col-sm-4">{{ t('version_latest') }}</dt>
								<dd class="col-sm-8">
									<span v-if="checkingUpdate" class="text-muted">{{ t('version_checking') }}</span>
									<span v-else-if="latestRelease">{{ latestRelease.version }}</span>
									<span v-else-if="updateChecked" class="text-warning">{{ t('version_check_failed') }}</span>
									<span v-else class="text-muted">{{ t('version_unknown') }}</span>
								</dd>
							</dl>
							<p v-if="updateInfoMessage" class="mb-2" :class="updateInfoClass">{{ updateInfoMessage }}</p>
							<div class="d-flex gap-2 flex-wrap align-items-center">
								<button
									class="btn btn-secondary btn-sm"
									:disabled="checkingUpdate"
									@click="refreshUpdateInfo(true)"
								>
									{{ t('version_check_now') }}
								</button>
								<a
									v-if="latestRelease"
									:href="latestRelease.url"
									target="_blank"
									rel="noopener"
								>{{ t('view_on_github') }}</a>
							</div>
						</template>
					</div>
				</template>
			</div>
		`,
	}
}
