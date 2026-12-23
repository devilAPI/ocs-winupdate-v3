// History tab: all Windows Update history entries, filterable by machine,
// status, KB.
//
// Server-side pagination through the core Datatable (serverSide /
// serverTotalRows / change-query): exactly one request per page, no eager
// loading and no row ceiling. Query state is deterministic (lib/tableQuery.js):
// identical query states never refetch and filter changes reset to the first
// page (pageResetKey). Overlapping requests are protected by
// abort/generation (LatestRequestGate); transient 429/5xx failures are
// retried with bound (lib/request.js).
//
// Filters are a validated SNAPSHOT (lib/filters.js): live inputs are read
// only when the form is submitted (applyFilters). Page, sort, reload and
// export requests always use the last applied snapshot, so half-typed input
// never leaks into a request. Identical submissions are deduped; an invalid
// submission invalidates any in-flight request and changes nothing else.
//
// Export is a complete filtered CSV from the backend export endpoint
// (winupdate/items/export/) via an explicit extension button with its own
// abort/generation gate (aborted on unmount); the core local export is
// disabled because it could only export loaded pages.
import { LatestRequestGate, requestWithRetry } from "../lib/request.js"
import {
	buildExportParams,
	buildTableParams,
	initialTableQuery,
	resetPageQuery,
	sameQuery,
} from "../lib/tableQuery.js"
import { buildHistoryFilterSnapshot, sameFilters } from "../lib/filters.js"
import { downloadCsv } from "../lib/csvExport.js"

export async function createComponent(api) {
	const Alert = api.getComponent("Alert")
	const Datatable = api.getComponent("Datatable")

	return {
		name: "WinupdHistory",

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
				assetFilter: "",
				statusFilter: "",
				kbFilter: "",
				// last validated, submitted filter snapshot; every request
				// (page/sort/reload/export) uses this, never the live inputs
				appliedFilters: {},
			}
		},

		computed: {
			rowheader() {
				return [
					"kb",
					"title",
					"asset_name",
					"date",
					"operation",
					"status",
					"source",
				]
			},
			// columns the backend cannot order on (ordering_fields of the
			// items endpoint: kb, date, status, asset_name)
			nonsortable() {
				return ["title", "operation", "source"]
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
			// Filter form submission. Validates FIRST (before any page reset),
			// dedupes identical submissions, and on validation failure
			// invalidates any in-flight request while leaving the page and
			// the applied snapshot untouched.
			async applyFilters() {
				let snapshot
				try {
					snapshot = buildHistoryFilterSnapshot(
						{
							assetFilter: this.assetFilter,
							statusFilter: this.statusFilter,
							kbFilter: this.kbFilter,
						},
						this.$t("winupdate.invalid_asset_id")
					)
				} catch (e) {
					this.gate.cancel()
					this.loading = false
					this.errormsg = e?.message ?? String(e)
					this.errored = true
					return
				}
				// Dedupe only when the submission is identical to the applied
				// snapshot AND no error is showing. After a validation or HTTP
				// failure the same valid submission must be able to recover:
				// clear the error and reload. An identical resubmission while
				// a request is in flight (no error) is still deduped, so it
				// cannot abort/restart the running request.
				if (sameFilters(snapshot, this.appliedFilters) && !this.errored) return
				this.appliedFilters = snapshot
				this.query = resetPageQuery(this.query)
				this.pageResetKey += 1
				await this.load()
			},

			// one request per page; identical query states are deduped.
			// Page/sort changes may supersede an in-flight request.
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
				// uses the applied snapshot, never the live inputs
				const token = this.gate.begin()
				this.loading = true
				this.errored = false
				this.errormsg = null
				try {
					const res = await requestWithRetry(api.http, "winupdate/items/", {
						params: buildTableParams(this.query, this.appliedFilters),
						signal: token.signal,
					})
					if (!this.gate.isCurrent(token)) return
					const data = res?.data ?? {}
					const rows = data.results ?? (Array.isArray(data) ? data : [])
					this.rowdata = rows.map((row) => ({
						...row,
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
						"winupdate/items/export/",
						buildExportParams(this.query, this.appliedFilters),
						"winupdate-items-export.csv",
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
				<div class="row mb-3">
					<div class="col-md-3">
						<input
							v-model="assetFilter"
							class="form-control"
							:placeholder="$t('winupdate.filter_asset_id')"
							@keyup.enter="applyFilters"
						/>
					</div>
					<div class="col-md-3">
						<input
							v-model="kbFilter"
							class="form-control"
							:placeholder="$t('winupdate.filter_kb')"
							@keyup.enter="applyFilters"
						/>
					</div>
					<div class="col-md-3">
						<select v-model="statusFilter" class="form-select" @change="applyFilters">
							<option value="">{{ $t('winupdate.all_statuses') }}</option>
							<option value="succeeded">{{ $t('winupdate.status_succeeded') }}</option>
							<option value="failed">{{ $t('winupdate.status_failed') }}</option>
							<option value="in progress">{{ $t('winupdate.status_in_progress') }}</option>
							<option value="succeeded with errors">{{ $t('winupdate.status_succeeded_with_errors') }}</option>
							<option value="aborted">{{ $t('winupdate.status_aborted') }}</option>
						</select>
					</div>
					<div class="col-md-3 text-end">
						<button class="btn btn-primary" @click="applyFilters">
							{{ $t('generic.search') }}
						</button>
					</div>
				</div>

				<Alert v-if="errored" variant="danger" :message="errormsg" />
				<Datatable
					:rowdata="rowdata"
					:rowheader="rowheader"
					:nonsortablefields="nonsortable"
					translationkey="winupdate."
					:canrefresh="true"
					:cansearch="false"
					:canexport="false"
					:candelete="false"
					:server-side="true"
					:server-total-rows="total"
					:page-reset-key="pageResetKey"
					:isbusy="loading"
					title="winupdate/items"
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
					<!-- no per-row support action: the support URL is
					     identical on every row, so a per-row link only
					     added noise; the API still serves support_url -->
				</Datatable>
			</div>
		`,
	}
}
