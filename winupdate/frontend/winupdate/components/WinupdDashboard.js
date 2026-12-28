// Dashboard: machine summary cards, status distribution pie (apexcharts is
// registered globally by core), recent failed/aborted updates table.
//
// Requests go through the shared bounded-retry helper with abort/generation
// protection (lib/request.js). The per-machine list the endpoint may return
// is intentionally not stored: the dashboard only renders the aggregates.
import { LatestRequestGate, requestWithRetry } from "../lib/request.js"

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
					labels: this.statusLabels,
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
			fmtDate(value) {
				return value ? new Date(value).toLocaleString(this.$i18n.locale) : "-"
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

				<div v-else class="row mb-4">
					<div class="col-md-3">
						<div class="card text-center">
							<div class="card-body">
								<h5>{{ machineCount }}</h5>
								<span class="text-muted">{{ $t('winupdate.stat_machines') }}</span>
							</div>
						</div>
					</div>
					<div class="col-md-3">
						<div class="card text-center" :class="{ 'border-danger': rebootPendingCount }">
							<div class="card-body">
								<h5 :class="{ 'text-danger': rebootPendingCount }">{{ rebootPendingCount }}</h5>
								<span class="text-muted">{{ $t('winupdate.stat_pending_reboot') }}</span>
							</div>
						</div>
					</div>
					<div class="col-md-6">
						<div class="card">
							<div class="card-body">
								<h6>{{ $t('winupdate.status_distribution') }}</h6>
								<apexchart
									v-if="statusSeries.length"
									type="pie"
									height="220"
									:options="chartOptions"
									:series="statusSeries"
								/>
								<div v-else class="text-muted">{{ $t('winupdate.no_data') }}</div>
							</div>
						</div>
					</div>

					<div class="col-md-5" v-if="topMissing.length">
						<div class="card">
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
						<div class="card">
							<div class="card-header">{{ $t('winupdate.recent_failed') }}</div>
							<div class="card-body p-0">
								<table class="table table-striped mb-0">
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
											<td :class="statusClass(row.status)">{{ row.status }}</td>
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
		`,
	}
}
