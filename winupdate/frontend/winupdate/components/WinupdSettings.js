// Settings tab: extension version, self-update check and deployment diagnostics.
//
// Read-only on purpose. It answers the three questions an operator asks when
// something looks broken, none of which the inventory tabs can answer:
//
// - which version is actually loaded (backend vs console bundle),
// - is a newer release available (manual check bypasses the 1h cache),
// - will on-demand actions ever run (core deployment enabled, agent
//   frequency, execution timeouts).
//
// The version lookup is shared with the dashboard notice: both call
// lib/updateCheck.js, so one cached GitHub response serves the whole console.
import { LatestRequestGate, requestWithRetry } from "../lib/request.js"
import { fetchLatestRelease, isNewerVersion } from "../lib/updateCheck.js"
import { CONSOLE_VERSION } from "../lib/version.js"

export async function createComponent(api) {
	const Alert = api.getComponent("Alert")
	const Loader = api.getComponent("Loader")

	return {
		name: "WinupdSettings",

		components: { Alert, Loader },

		data() {
			return {
				loading: false,
				errored: false,
				errormsg: null,
				installedVersion: "",
				consoleVersion: CONSOLE_VERSION,
				deployment: {},
				agent: {},
				latestRelease: null,
				updateChecked: false,
				checkingUpdate: false,
			}
		},

		computed: {
			updateAvailable() {
				if (!this.latestRelease || !this.installedVersion) return null
				return isNewerVersion(this.latestRelease.version, this.installedVersion)
					? this.latestRelease
					: null
			},
			// The application server still serves the previous Python code, so
			// the backend reports no version (or an older one) while the console
			// already runs the new build. Name that condition instead of showing
			// a bare "unknown".
			backendVersionMissing() {
				return !this.installedVersion
			},
			versionMismatch() {
				return Boolean(
					this.installedVersion &&
						this.installedVersion !== String(this.consoleVersion || "")
				)
			},
			updateInfoMessage() {
				if (this.backendVersionMissing) {
					return this.$t("winupdate.version_backend_missing", {
						console: this.consoleVersion,
					})
				}
				if (this.versionMismatch) {
					return this.$t("winupdate.version_mismatch", {
						backend: this.installedVersion,
						console: this.consoleVersion,
					})
				}
				if (!this.updateChecked || this.checkingUpdate) return ""
				if (!this.latestRelease) return this.$t("winupdate.version_check_failed")
				return this.updateAvailable
					? this.$t("winupdate.update_available", {
							version: this.latestRelease.version,
							installed: this.installedVersion,
					  })
					: this.$t("winupdate.version_up_to_date")
			},
			updateInfoClass() {
				if (this.backendVersionMissing || this.versionMismatch) return "text-warning"
				if (!this.updateChecked || this.checkingUpdate) return "text-muted"
				if (!this.latestRelease) return "text-warning"
				return this.updateAvailable ? "text-warning" : "text-success"
			},
			deploymentEnabled() {
				return this.deployment.enabled !== false
			},
			// Everything a "why is my action still pending" question needs.
			deploymentWarning() {
				if (!this.deploymentEnabled) {
					return this.$t("winupdate.settings_deployment_disabled")
				}
				const timeout = Number(this.deployment.execution_timeout || 0)
				if (timeout && timeout < 900) {
					return this.$t("winupdate.settings_deployment_short_timeout", {
						seconds: timeout,
					})
				}
				const hours = Number(this.agent.frequency_hours || 0)
				if (hours >= 4) {
					return this.$t("winupdate.settings_agent_frequency", { hours })
				}
				return ""
			},
			deploymentWarningClass() {
				return this.deploymentEnabled ? "text-warning" : "text-danger"
			},
			repoUrl() {
				return "https://github.com/devilAPI/ocs-winupdate-v3"
			},
			releasesUrl() {
				return `${this.repoUrl}/releases`
			},
			issuesUrl() {
				return `${this.repoUrl}/issues`
			},
			readmeUrl() {
				return `${this.repoUrl}#readme`
			},
		},

		created() {
			this.gate = new LatestRequestGate()
		},

		beforeUnmount() {
			this.gate.cancel()
		},

		methods: {
			async load() {
				const token = this.gate.begin()
				this.loading = true
				this.errored = false
				this.errormsg = null
				try {
					const res = await requestWithRetry(api.http, "winupdate/settings/", {
						signal: token.signal,
					})
					if (!this.gate.isCurrent(token)) return
					const d = res?.data || {}
					this.installedVersion = String(d.installed_version || "")
					this.deployment = d.deployment || {}
					this.agent = d.agent || {}
					// best-effort, cached, never blocks the panel
					this.refreshUpdateInfo(false)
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

			// Manual checks bypass the 1h cache; a failed check never removes the
			// previously shown release.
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

			yesNo(value) {
				if (value === true) return this.$t("winupdate.settings_yes")
				if (value === false) return this.$t("winupdate.settings_no")
				return this.$t("winupdate.version_unknown")
			},

			orUnknown(value) {
				if (value === null || value === undefined || value === "") {
					return this.$t("winupdate.version_unknown")
				}
				return String(value)
			},
		},

		mounted() {
			this.load()
		},

		template: `
			<div>
				<Alert v-if="errored" variant="danger" :message="errormsg" />
				<Loader v-else-if="loading" />

				<div v-else>
					<div class="card mb-3">
						<div class="card-header">{{ $t('winupdate.version_title') }}</div>
						<div class="card-body">
							<dl class="row mb-2">
								<dt class="col-sm-4">{{ $t('winupdate.version_installed') }}</dt>
								<dd class="col-sm-8">
									{{ installedVersion || $t('winupdate.version_unknown') }}
									<span class="text-muted small d-block">{{ $t('winupdate.version_backend_hint') }}</span>
								</dd>
								<dt class="col-sm-4">{{ $t('winupdate.version_console') }}</dt>
								<dd class="col-sm-8">{{ consoleVersion || $t('winupdate.version_unknown') }}</dd>
								<dt class="col-sm-4">{{ $t('winupdate.version_latest') }}</dt>
								<dd class="col-sm-8">
									<span v-if="checkingUpdate" class="text-muted">{{ $t('winupdate.version_checking') }}</span>
									<span v-else-if="latestRelease">{{ latestRelease.version }}</span>
									<span v-else-if="updateChecked" class="text-warning">{{ $t('winupdate.version_check_failed') }}</span>
									<span v-else class="text-muted">{{ $t('winupdate.version_unknown') }}</span>
								</dd>
							</dl>
							<p v-if="updateInfoMessage" class="mb-2" :class="updateInfoClass">{{ updateInfoMessage }}</p>
							<div class="d-flex gap-2 flex-wrap align-items-center">
								<button
									class="btn btn-secondary btn-sm"
									:disabled="checkingUpdate"
									@click="refreshUpdateInfo(true)"
								>
									{{ $t('winupdate.version_check_now') }}
								</button>
								<a
									v-if="latestRelease"
									:href="latestRelease.url"
									target="_blank"
									rel="noopener"
								>{{ $t('winupdate.view_on_github') }}</a>
							</div>
						</div>
					</div>

					<div class="card mb-3">
						<div class="card-header">{{ $t('winupdate.settings_deployment_title') }}</div>
						<div class="card-body">
							<dl class="row mb-2">
								<dt class="col-sm-4">{{ $t('winupdate.settings_deployment_enabled') }}</dt>
								<dd class="col-sm-8">{{ yesNo(deployment.enabled) }}</dd>
								<dt class="col-sm-4">{{ $t('winupdate.settings_agent_frequency_label') }}</dt>
								<dd class="col-sm-8">{{ orUnknown(agent.frequency_hours) }}</dd>
								<dt class="col-sm-4">{{ $t('winupdate.settings_execution_timeout') }}</dt>
								<dd class="col-sm-8">{{ orUnknown(deployment.execution_timeout) }}</dd>
								<dt class="col-sm-4">{{ $t('winupdate.settings_deployment_timeout') }}</dt>
								<dd class="col-sm-8">{{ orUnknown(deployment.deployment_timeout) }}</dd>
								<dt class="col-sm-4">{{ $t('winupdate.settings_auto_retry') }}</dt>
								<dd class="col-sm-8">{{ yesNo(deployment.auto_retry) }}</dd>
							</dl>
							<p v-if="deploymentWarning" class="mb-2" :class="deploymentWarningClass">
								{{ deploymentWarning }}
							</p>
							<div class="text-muted small">{{ $t('winupdate.settings_deployment_hint') }}</div>
						</div>
					</div>

					<div class="card mb-3">
						<div class="card-header">{{ $t('winupdate.settings_links_title') }}</div>
						<div class="card-body d-flex gap-3 flex-wrap">
							<a :href="repoUrl" target="_blank" rel="noopener">{{ $t('winupdate.settings_link_repo') }}</a>
							<a :href="releasesUrl" target="_blank" rel="noopener">{{ $t('winupdate.settings_link_releases') }}</a>
							<a :href="issuesUrl" target="_blank" rel="noopener">{{ $t('winupdate.settings_link_issues') }}</a>
							<a :href="readmeUrl" target="_blank" rel="noopener">{{ $t('winupdate.settings_link_docs') }}</a>
						</div>
					</div>
				</div>
			</div>
		`,
	}
}
