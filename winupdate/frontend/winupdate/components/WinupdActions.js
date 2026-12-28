// Actions tab: trigger on-demand Windows Update actions (scan / install)
// per machine and follow their results.
//
// The backend creates one core deployment package per action (namespace
// "WinUpd "); the agent executes winupd-action.ps1 on its next contact.
// Results surface here as per-action success/pending/error counts, and the
// machines' update history shows the outcome at the next inventory.
//
// Read paths use the shared bounded-retry helper with abort/generation
// protection; the POST (non-idempotent) goes straight through api.http.
// Action buttons are permission-gated: the tab itself requires
// view_winupdaction, the trigger buttons add_winupdaction, deletion
// delete_winupdaction.
import { LatestRequestGate, requestWithRetry } from "../lib/request.js"

// bounded machine picker: the actions feature targets reporting machines
const PICKER_LIMIT = 1000

export async function createComponent(api) {
	const Alert = api.getComponent("Alert")
	const Loader = api.getComponent("Loader")

	return {
		name: "WinupdActions",

		components: { Alert, Loader },

		data() {
			return {
				loading: false,
				errored: false,
				errormsg: null,
				machines: [],
				machinesCapped: false,
				selected: {},
				actions: [],
				submitting: false,
				canAdd: false,
				canDelete: false,
			}
		},

		computed: {
			selectedIds() {
				return this.machines
					.filter((m) => this.selected[m.id])
					.map((m) => m.id)
			},
			allSelected() {
				return (
					this.machines.length > 0 &&
					this.machines.every((m) => this.selected[m.id])
				)
			},
		},

		created() {
			// non-reactive: abort in-flight requests on unmount
			this.gate = new LatestRequestGate()
			this.canAdd = api.hasPermissions(["winupdate_add_winupdaction"])
			this.canDelete = api.hasPermissions(["winupdate_delete_winupdaction"])
		},

		beforeUnmount() {
			this.gate.cancel()
		},

		mounted() {
			this.load()
		},

		methods: {
			async load() {
				const token = this.gate.begin()
				this.loading = true
				this.errored = false
				this.errormsg = null
				try {
					const [machines, actions] = await Promise.all([
						requestWithRetry(api.http, "winupdate/machines/", {
							params: { limit: PICKER_LIMIT },
							signal: token.signal,
						}),
						requestWithRetry(api.http, "winupdate/actions/", {
							params: { limit: 50 },
							signal: token.signal,
						}),
					])
					if (!this.gate.isCurrent(token)) return
					const machineData = machines?.data ?? {}
					const machineRows = machineData.results ?? []
					this.machines = machineRows.map((m) => ({
						id: m.asset,
						name: m.asset_name,
					}))
					this.machinesCapped =
						typeof machineData.count === "number" &&
						machineData.count > this.machines.length
					const actionRows = (actions?.data ?? {}).results ?? []
					this.actions = actionRows
				} catch (e) {
					if (!this.gate.isCurrent(token)) return
					this.errored = true
					this.errormsg = e?.message || "error"
				} finally {
					if (this.gate.finish(token)) this.loading = false
				}
			},

			toggleAll() {
				const select = !this.allSelected
				for (const m of this.machines) {
					this.selected[m.id] = select
				}
			},

			// POST is non-idempotent: no retry, one in-flight guard only.
			async submit(kind) {
				const targets = this.selectedIds
				if (!targets.length || this.submitting) return
				if (kind === "install") {
					const ok = window.confirm(
						this.$t("winupdate.action_confirm_install", {
							count: targets.length,
						})
					)
					if (!ok) return
				}
				this.submitting = true
				this.errored = false
				this.errormsg = null
				try {
					await api.http.post("winupdate/actions/", {
						kind,
						asset_ids: targets,
					})
					this.selected = {}
					await this.load()
				} catch (e) {
					const detail = e?.response?.data
					this.errored = true
					if (detail && typeof detail === "object") {
						const first = Object.values(detail)[0]
						this.errormsg = Array.isArray(first)
							? String(first[0])
							: String(first ?? e.message)
					} else {
						this.errormsg = e?.message || "error"
					}
				} finally {
					this.submitting = false
				}
			},

			async removeAction(id) {
				if (this.submitting) return
				if (!window.confirm(this.$t("winupdate.action_confirm_delete"))) return
				this.submitting = true
				try {
					await api.http.delete(`winupdate/actions/${id}/`)
					await this.load()
				} catch (e) {
					this.errored = true
					this.errormsg = e?.response?.data?.detail || e?.message || "error"
				} finally {
					this.submitting = false
				}
			},

			kindLabel(kind) {
				return kind === "install"
					? this.$t("winupdate.action_kind_install")
					: this.$t("winupdate.action_kind_scan")
			},
		},

		template: `
			<div>
				<Alert v-if="errored" variant="danger" :message="errormsg" />
				<Loader v-else-if="loading" />

				<template v-else>
					<div class="card mb-3">
						<div class="card-header">{{ $t('winupdate.action_trigger') }}</div>
						<div class="card-body">
							<p class="text-muted small">{{ $t('winupdate.action_hint') }}</p>
							<div v-if="!machines.length" class="text-muted">
								{{ $t('winupdate.action_no_machines') }}
							</div>
							<template v-else>
								<div
									v-if="machinesCapped"
									class="alert alert-warning py-2 small"
								>
									{{ $t('winupdate.action_machines_capped', { limit: machines.length }) }}
								</div>
								<div class="table-responsive" style="max-height: 300px; overflow-y: auto;">
									<table class="table table-sm table-hover align-middle mb-2">
										<thead>
											<tr>
												<th style="width: 2rem">
													<input
														class="form-check-input"
														type="checkbox"
														:checked="allSelected"
														:aria-label="$t('winupdate.action_select_all')"
														@change="toggleAll"
													/>
												</th>
												<th>{{ $t('winupdate.action_machine') }}</th>
											</tr>
										</thead>
										<tbody>
											<tr v-for="m in machines" :key="m.id">
												<td>
													<input
														class="form-check-input"
														type="checkbox"
														v-model="selected[m.id]"
													/>
												</td>
												<td>{{ m.name }}</td>
											</tr>
										</tbody>
									</table>
								</div>
								<div class="d-flex gap-2 align-items-center">
									<button
										class="btn btn-primary btn-sm"
										:disabled="!canAdd || !selectedIds.length || submitting"
										@click="submit('scan')"
									>
										{{ $t('winupdate.action_scan') }}
									</button>
									<button
										class="btn btn-warning btn-sm"
										:disabled="!canAdd || !selectedIds.length || submitting"
										@click="submit('install')"
									>
										{{ $t('winupdate.action_install') }}
									</button>
									<span v-if="selectedIds.length" class="ms-1 small text-muted">
										{{ $t('winupdate.action_selected', { count: selectedIds.length }) }}
									</span>
									<span
										v-else-if="!canAdd"
										class="ms-1 small text-muted"
									>{{ $t('message.dont_have_right_to_see') }}</span>
								</div>
							</template>
						</div>
					</div>

					<div class="card">
						<div class="card-header d-flex justify-content-between align-items-center">
							<span>{{ $t('winupdate.action_history') }}</span>
							<button
								class="btn btn-sm btn-outline-secondary"
								:disabled="submitting"
								@click="load"
							>
								{{ $t('winupdate.action_refresh') }}
							</button>
						</div>
						<div class="card-body p-0">
							<div v-if="!actions.length" class="p-3 text-muted">
								{{ $t('winupdate.action_none') }}
							</div>
							<table v-else class="table table-sm align-middle mb-0">
								<thead>
									<tr>
										<th>{{ $t('winupdate.action_col_kind') }}</th>
										<th>{{ $t('winupdate.action_col_created') }}</th>
										<th>{{ $t('winupdate.action_col_by') }}</th>
										<th class="text-end">{{ $t('winupdate.action_col_targets') }}</th>
										<th class="text-end">{{ $t('winupdate.action_success') }}</th>
										<th class="text-end">{{ $t('winupdate.action_pending') }}</th>
										<th class="text-end">{{ $t('winupdate.action_error') }}</th>
										<th v-if="canDelete"></th>
									</tr>
								</thead>
								<tbody>
									<tr v-for="a in actions" :key="a.id">
										<td>
											<span
												class="badge"
												:class="a.kind === 'install' ? 'text-bg-warning' : 'text-bg-primary'"
											>{{ kindLabel(a.kind) }}</span>
										</td>
										<td>{{ new Date(a.created_at).toLocaleString() }}</td>
										<td>{{ a.created_by_name || '-' }}</td>
										<td class="text-end">{{ (a.result_summary && a.result_summary.total) || (a.asset_ids || []).length }}</td>
										<td class="text-end text-success">{{ a.result_summary ? a.result_summary.success : 0 }}</td>
										<td class="text-end text-muted">{{ a.result_summary ? a.result_summary.pending : 0 }}</td>
										<td class="text-end text-danger">{{ a.result_summary ? a.result_summary.error : 0 }}</td>
										<td v-if="canDelete" class="text-end">
											<button
												class="btn btn-sm btn-outline-danger"
												:disabled="submitting"
												@click="removeAction(a.id)"
											>
												{{ $t('winupdate.action_delete') }}
											</button>
										</td>
									</tr>
								</tbody>
							</table>
						</div>
					</div>
				</template>
			</div>
		`,
	}
}
