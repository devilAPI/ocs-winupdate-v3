// Settings tab: deployment diagnostics and links, plus the shared
// Version & updates card (components/VersionUpdatesCard.js — the suite-wide
// vendored implementation, see STYLEGUIDE.md §4.2).
//
// Read-only on purpose. Beyond the version card it answers the question none
// of the inventory tabs can answer: will on-demand actions ever run (core
// deployment enabled, agent frequency, execution timeouts).
//
// The version lookup is shared with the dashboard notice: both call
// lib/updateCheck.js, so one cached GitHub response serves the whole console.
// The parent loads the settings endpoint once and passes installed_version to
// the card, so the tab issues a single diagnostics request.
import { LatestRequestGate, requestWithRetry } from "../lib/request.js"
import { createComponent as createVersionUpdatesCard } from "./VersionUpdatesCard.js"

export async function createComponent(api) {
	const Alert = api.getComponent("Alert")
	const Loader = api.getComponent("Loader")
	const VersionUpdatesCard = await createVersionUpdatesCard(api)

	return {
		name: "WinupdSettings",

		components: { Alert, Loader, VersionUpdatesCard },

		data() {
			return {
				loading: false,
				errored: false,
				errormsg: null,
				installedVersion: "",
				deployment: {},
				agent: {},
			}
		},

		computed: {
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
					<VersionUpdatesCard
						:installed-version="installedVersion"
						settings-url="winupdate/settings/"
						:repo-url="repoUrl"
						i18n="winupdate"
						extension-name="WinUpdate"
					/>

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
