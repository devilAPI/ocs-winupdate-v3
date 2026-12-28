// Dashboard: machine summary cards, status distribution pie (apexcharts is
// registered globally by core), recent failed/aborted updates table.
//
// Requests go through the shared bounded-retry helper with abort/generation
// protection (lib/request.js). The per-machine list the endpoint may return
// is intentionally not stored: the dashboard only renders the aggregates.
import { LatestRequestGate, requestWithRetry } from "../lib/request.js"
import { fetchLatestRelease, isNewerVersion } from "../lib/updateCheck.js"
import { CONSOLE_VERSION } from "../lib/version.js"

// semantic status colors (one distinct color per known status; neutral
// gray for anything unknown) and localized label keys
const STATUS_COLORS = {
	succeeded: "#28a745",
	"succeeded with errors": "#ffc107",
	"in progress": "#17a2b8",
	failed: "#dc3545",
	aborted: "#fd7e14",
}
const STATUS_LABEL_KEYS = {
	succeeded: "winupdate.status_succeeded",
	failed: "winupdate.status_failed",
	"in progress": "winupdate.status_in_progress",
	"succeeded with errors": "winupdate.status_succeeded_with_errors",
	aborted: "winupdate.status_aborted",
}

export async function createComponent(api) {
	const Alert = api.getComponent("Alert")
	const Loader = api.getComponent("Loader")

	return {
		name: "WinupdDashboard",

		components: { Alert, Loader },

		data() {
			return {
				loading: false,
				errored: false,
				errormsg: null,
				machineCount: 0,
				rebootPendingCount: 0,
				statusCounts: {},
				recentFailed: [],
				topMissing: [],
				// update notice + version card: one shared release lookup
				installedVersion: "",
				consoleVersion: CONSOLE_VERSION,
				latestRelease: null,
				updateChecked: false,
				checkingUpdate: false,
				updateDismissed: false,
			}
		},

		computed: {
			statusLabels() {
				return Object.keys(this.statusCounts)
			},
			statusSeries() {
				return Object.values(this.statusCounts)
			},
			chartOptions() {
				return {
					chart: { type: "pie" },
					// apexcharts reads labels from the options object
					labels: this.statusLabels.map((s) => this.statusLabel(s)),
					colors: this.statusLabels.map(
						(s) => STATUS_COLORS[(s || "").toLowerCase()] || "#6c757d"
					),
					legend: { position: "bottom" },
				}
			},
			// Top 10 missing updates (failed installs): horizontal bar chart,
			// most-affected KB first (the endpoint returns them pre-sorted).
			topMissingLabels() {
				return this.topMissing.map((row) => row.kb)
			},
			topMissingSeries() {
				return [{ name: "machines", data: this.topMissing.map((row) => row.machines) }]
			},
			// Newer release than the BACKEND's version (what is actually loaded
			// server-side), regardless of the console bundle in the browser.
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
			topMissingChartOptions() {
				return {
					chart: { type: "bar", toolbar: { show: false } },
					plotOptions: {
						bar: { horizontal: true, distributed: false, barHeight: "70%" },
					},
					legend: { show: false },
					xaxis: {
						categories: this.topMissingLabels,
						tickAmount: undefined,
						labels: { trim: true },
						axisTicks: { show: false },
					},
					yaxis: {
						labels: { maxWidth: 90, trim: true },
					},
					tooltip: {
						// show the update title (not just the KB) on hover
						custom: ({ dataPointIndex }) => {
							const row = this.topMissing[dataPointIndex]
							if (!row) return ""
							const esc = String(row.title || "").replace(
								/[&<>"]/g,
								(c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;" })[c]
							)
							return `<div class="apexcharts-tooltip-title">${row.kb} &middot; ${row.machines}</div><div style="max-width:420px">${esc}</div>`
						},
					},
				}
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
					const res = await requestWithRetry(api.http, "winupdate/dashboard/", {
						signal: token.signal,
					})
					if (!this.gate.isCurrent(token)) return
					const d = res?.data || {}
					this.machineCount = d.machine_count || 0
					this.rebootPendingCount = d.reboot_pending_count || 0
					this.statusCounts = d.status_counts || {}
					this.recentFailed = d.recent_failed || []
					this.topMissing = Array.isArray(d.top_missing) ? d.top_missing : []
					this.installedVersion = String(d.installed_version || "")
					// best-effort update check; never blocks or breaks the page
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
			// Manual checks bypass the 1h cache (`force`); the dashboard load
			// reuses it so repeated visits never hit the GitHub API.
			async refreshUpdateInfo(force = true) {
				if (this.checkingUpdate) return
				this.checkingUpdate = true
				try {
					this.latestRelease = (await fetchLatestRelease({ force })) || null
				} catch (e) {
					this.latestRelease = null
				} finally {
					this.updateChecked = true
					this.checkingUpdate = false
				}
			},
			fmtDate(value) {
				return value ? new Date(value).toLocaleString(this.$i18n.locale) : "-"
			},
			// localized status label; unknown statuses keep their raw text
			statusLabel(status) {
				const key = STATUS_LABEL_KEYS[(status || "").toLowerCase()]
				return key ? this.$t(key) : status
			},
			statusClass(status) {
				const s = (status || "").toLowerCase()
				if (s === "succeeded") return "text-success"
				if (s === "failed" || s === "aborted") return "text-danger"
				if (s === "in progress" || s === "succeeded with errors") return "text-warning"
				return ""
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
					<div
						v-if="updateAvailable && !updateDismissed"
						class="alert alert-info alert-dismissible fade show d-flex align-items-center gap-2"
						role="alert"
					>
						<span>
							{{ $t('winupdate.update_available', { version: updateAvailable.version, installed: installedVersion }) }}
						</span>
						<a
							:href="updateAvailable.url"
							target="_blank"
							rel="noopener"
							class="alert-link"
						>{{ $t('winupdate.view_on_github') }}</a>
						<button
							type="button"
							class="btn-close ms-auto"
							:aria-label="$t('winupdate.dismiss')"
							@click="updateDismissed = true"
						></button>
					</div>
					<div class="row">
						<div class="col-md-6">
							<div class="card h-100">
								<div class="card-header">{{ $t('winupdate.overview') }}</div>
								<div class="card-body d-flex align-items-center justify-content-center text-center gap-4">
									<div>
										<h2 class="mb-1 fw-bold">{{ machineCount }}</h2>
											<span class="text-muted small">{{ $t('winupdate.stat_machines') }}</span>
										</div>
									<div class="vr"></div>
									<div>
										<h2 class="mb-1 fw-bold" :class="{ 'text-danger': rebootPendingCount }">
											{{ rebootPendingCount }}
										</h2>
											<span class="text-muted small">{{ $t('winupdate.stat_pending_reboot') }}</span>
										</div>
									</div>
								</div>
							</div>
						<div class="col-md-6">
							<div class="card h-100">
								<div class="card-header">{{ $t('winupdate.status_distribution') }}</div>
								<div class="card-body">
									<apexchart
										v-if="statusSeries.length"
										type="pie"
										height="240"
										:options="chartOptions"
										:series="statusSeries"
									/>
									<div v-else class="text-muted">{{ $t('winupdate.no_data') }}</div>
								</div>
							</div>
						</div>
					</div>
					<div class="row mt-3">
						<div class="col-md-5" v-if="topMissing.length">
							<div class="card h-100">
								<div class="card-header">{{ $t('winupdate.top_missing_title') }}</div>
								<div class="card-body">
									<apexchart
										type="bar"
										height="280"
										:options="topMissingChartOptions"
										:series="topMissingSeries"
									/>
								</div>
							</div>
						</div>
						<div class="col-md-7">
							<div class="card h-100">
								<div class="card-header">{{ $t('winupdate.recent_failed') }}</div>
								<div class="card-body p-0">
									<table class="table table-striped table-hover mb-0">
										<thead>
											<tr>
												<th>{{ $t('winupdate.kb') }}</th>
												<th>{{ $t('winupdate.title') }}</th>
												<th>{{ $t('winupdate.machine') }}</th>
												<th>{{ $t('winupdate.date') }}</th>
												<th>{{ $t('winupdate.status') }}</th>
											</tr>
										</thead>
										<tbody>
											<tr v-for="row in recentFailed" :key="row.id">
												<td>{{ row.kb || '-' }}</td>
												<td>{{ row.title }}</td>
												<td>{{ row.asset_name || ('#' + row.asset) }}</td>
												<td>{{ row.date || '-' }}</td>
												<td :class="statusClass(row.status)">{{ statusLabel(row.status) }}</td>
											</tr>
											<tr v-if="!recentFailed.length">
												<td colspan="5" class="text-muted">{{ $t('winupdate.no_failed_updates') }}</td>
											</tr>
										</tbody>
									</table>
								</div>
							</div>
						</div>
					</div>
				</div>
					<div class="card mt-3">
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
			</div>
		`,
	}
}
