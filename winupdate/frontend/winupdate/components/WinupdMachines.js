// Machines tab: per-machine Windows Update state table.
//
// Server-side pagination through the core Datatable (serverSide /
// serverTotalRows / change-query): exactly one request per page, no eager
// loading and no row ceiling. Query state is deterministic (lib/tableQuery.js):
// identical query states never refetch. Overlapping requests are protected by
// abort/generation (LatestRequestGate) and transient 429/5xx failures are
// retried with bound (lib/request.js).
//
// Export is a complete filtered CSV from the backend export endpoint
// (winupdate/machines/export/) via an explicit extension button; the core
// local export is disabled because it could only export loaded pages.
import { LatestRequestGate, requestWithRetry } from "../lib/request.js"
import {
	buildExportParams,
	buildTableParams,
	initialTableQuery,
	sameQuery,
} from "../lib/tableQuery.js"
import { downloadCsv } from "../lib/csvExport.js"

export async function createComponent(api) {
	const Alert = api.getComponent("Alert")
	const Datatable = api.getComponent("Datatable")

	return {
		name: "WinupdMachines",

		components: { Alert, Datatable },

		data() {
			return {
				loading: false,
				errored: false,
				errormsg: null,
				rowdata: [],
				total: 0,
				query: initialTableQuery(),
				pageResetKey: 0,
				exporting: false,
			}
		},

		computed: {
			rowheader() {
				return [
					"asset_name",
					"last_search",
					"last_install",
					"pending_reboot",
					"service_state",
					"history_count",
					"failed_count",
					"last_scan",
					"actions",
				]
			},
			// columns the backend cannot order on (ordering_fields of the
			// machines endpoint: asset_name, last_search, last_install,
			// last_scan)
			nonsortable() {
				return [
					"pending_reboot",
					"service_state",
					"history_count",
					"failed_count",
					"actions",
				]
			},
		},

		created() {
			// non-reactive gates: table requests and CSV exports are aborted
			// independently
			this.gate = new LatestRequestGate()
			this.exportGate = new LatestRequestGate()
		},

		beforeUnmount() {
			this.gate.cancel()
			this.exportGate.cancel()
		},

		methods: {
			// one request per page; identical query states are deduped.
			// Page changes may supersede an in-flight request.
			async handleQueryChange(newQuery) {
				const merged = { ...this.query, ...newQuery }
				if (sameQuery(merged, this.query)) return
				this.query = merged
				await this.load()
			},

			// manual refresh: ignored while a request is in flight so refresh
			// spam cannot abort/restart-loop the table
			async reloadDatatable() {
				if (this.loading) return
				await this.load()
			},

			async load() {
				const token = this.gate.begin()
				this.loading = true
				this.errored = false
				this.errormsg = null
				try {
					const res = await requestWithRetry(api.http, "winupdate/machines/", {
						params: buildTableParams(this.query),
						signal: token.signal,
					})
					if (!this.gate.isCurrent(token)) return
					const data = res?.data ?? {}
					const rows = data.results ?? (Array.isArray(data) ? data : [])
					this.rowdata = rows.map((row) => ({
						...row,
						pending_reboot: row.pending_reboot
							? this.$t("generic.yes")
							: this.$t("generic.no"),
						actions: "",
					}))
					this.total = data.count ?? rows.length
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

			// complete filtered export from the backend (unpaginated CSV),
			// with its own abort/generation gate
			async exportCsv() {
				if (this.exporting) return
				const token = this.exportGate.begin()
				this.exporting = true
				this.errored = false
				this.errormsg = null
				try {
					await downloadCsv(
						api.http,
						"winupdate/machines/export/",
						buildExportParams(this.query),
						"winupdate-machines-export.csv",
						{ signal: token.signal }
					)
					if (!this.exportGate.isCurrent(token)) return
				} catch (e) {
					if (!this.exportGate.isCurrent(token)) return
					this.errormsg = e?.message ?? String(e)
					this.errored = true
				} finally {
					if (this.exportGate.finish(token)) {
						this.exporting = false
					}
				}
			},
		},

		mounted() {
			this.load()
		},

		template: `
			<div>
				<Alert v-if="errored" variant="danger" :message="errormsg" />
				<Datatable
					:rowdata="rowdata"
					:rowheader="rowheader"
					:nonsortablefields="nonsortable"
					translationkey="winupdate."
					:canrefresh="true"
					:cansearch="false"
					:hascustomactions="true"
					:canexport="false"
					:candelete="false"
					:server-side="true"
					:server-total-rows="total"
					:page-reset-key="pageResetKey"
					:isbusy="loading"
					title="winupdate/machines"
					@change-query="handleQueryChange"
					@reload-datatable="reloadDatatable"
				>
					<template v-slot:toolbar>
						<button
							class="btn datatable-btn"
							:disabled="exporting"
							:title="$t('winupdate.export_csv')"
							@click="exportCsv"
						>
							{{ $t('winupdate.export_csv') }}
						</button>
					</template>
					<template v-slot:cell(firstActions)="slotProps">
						<router-link
							class="btn btn-sm btn-outline-primary"
							:to="{ path: '/inventory/asset/' + slotProps.row.item.asset }"
						>
							{{ $t('winupdate.open_machine') }}
						</router-link>
					</template>
				</Datatable>
			</div>
		`,
	}
}
