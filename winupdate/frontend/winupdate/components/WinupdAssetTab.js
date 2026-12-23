// Widget for the core asset detail page: per-machine Windows Update state
// and recent update history.
//
// The platform has no extension slot for whole tabs on the asset detail page,
// so plugin.js injects a synthetic "Windows Update" category into the
// categories/ response for the Detail page. Core then renders a real b-tab for
// it. This component is mounted through the
// inventory.asset.detail.afterAccountInfo slot and teleports its UI into that
// tab pane. Vue and bootstrap-vue-next retain ownership of all tab DOM and
// state. Data can render inline as a fallback; without a generated pane and
// without data, nothing is rendered (non-Windows assets stay untouched).
export async function createComponent(api) {
	const Alert = api.getComponent("Alert")
	const Loader = api.getComponent("Loader")

	const CATEGORY_NAME = "Windows Update"

	return {
		name: "WinupdAssetTab",

		components: { Alert, Loader },

		props: {
			assetId: { type: [String, Number], default: null },
		},

		watch: {
			assetId: { immediate: true, handler: "load" },
		},

		data() {
			return {
				loading: false,
				errored: false,
				errormsg: null,
				state: null,
				items: [],
				// DOM element of the core-generated tab pane. Null until found;
				// Teleport is then disabled and only data-bearing UI falls back inline.
				paneEl: null,
				locateTimer: null,
				locateTries: 0,
			}
		},

		mounted() {
			this.locateTab()
		},

		beforeUnmount() {
			if (this.locateTimer) {
				clearTimeout(this.locateTimer)
				this.locateTimer = null
			}
		},

		methods: {
			categoryTitle() {
				try {
					if (this.$te("category." + CATEGORY_NAME)) {
						return this.$t("category." + CATEGORY_NAME)
					}
				} catch (e) {
					/* fall through */
				}
				return CATEGORY_NAME
			},

			locateTab() {
				if (this.paneEl || this.locateTries >= 20) return
				try {
					const title = this.categoryTitle()
					const links = document.querySelectorAll(".nav-pills .nav-link")
					for (const link of links) {
						if ((link.textContent || "").trim() !== title) continue
						const pane = document.getElementById(
							link.getAttribute("aria-controls") || ""
						)
						if (pane) {
							pane.classList.add("winupdate-ext-pane")
							this.paneEl = pane
						}
						break
					}
				} catch (e) {
					/* keep inline fallback */
				}
				if (!this.paneEl) {
					// The detail page may still be loading its categories.
					this.locateTries++
					this.locateTimer = setTimeout(() => this.locateTab(), 500)
				}
			},

			async load() {
				if (!this.assetId) return
				this.loading = true
				this.errored = false
				try {
					const res = await api.http.get("winupdate/machines/", {
						params: { asset: this.assetId },
					})
					this.state = (res?.data?.results ?? res?.data ?? [])[0] ?? null
					this.items = []
					if (!this.state) return
					const res2 = await api.http.get("winupdate/items/", {
						params: { asset: this.assetId, limit: 15 },
					})
					this.items = res2?.data?.results ?? res2?.data ?? []
				} catch (e) {
					this.errormsg = e.message
					this.errored = true
				} finally {
					this.loading = false
				}
			},

			fmtDate(value) {
				return value
					? new Date(value).toLocaleString(this.$i18n.locale)
					: "-"
			},
		},

		template: `
			<Teleport :to="paneEl" :disabled="!paneEl">
				<div v-if="paneEl || state" class="winupdate-asset-tab winupdate-ext-mount">
					<div v-if="loading" class="ocs-loader"><Loader /></div>
					<Alert v-else-if="errored" variant="danger" :message="errormsg" />
					<Alert
						v-else-if="!state"
						variant="info"
						:message="$t('winupdate.no_data_for_machine')"
					/>
					<template v-else>
						<div class="detail-section">
							<div class="detail-section-header">
								<h2 class="detail-section-title">
									{{ $t('winupdate.machine_section_title') }}
								</h2>
							</div>
							<div class="datagrid">
								<div class="d-flex flex-wrap">
									<dl class="row mb-0 me-5">
										<dt class="col-sm-6">{{ $t('winupdate.last_search') }}</dt>
										<dd class="col-sm-6">{{ fmtDate(state.last_search) }}</dd>
										<dt class="col-sm-6">{{ $t('winupdate.last_install') }}</dt>
										<dd class="col-sm-6">{{ fmtDate(state.last_install) }}</dd>
										<dt class="col-sm-6">{{ $t('winupdate.pending_reboot') }}</dt>
										<dd class="col-sm-6">
											{{ state.pending_reboot ? $t('generic.yes') : $t('generic.no') }}
										</dd>
									</dl>
									<dl class="row mb-0">
										<dt class="col-sm-6">{{ $t('winupdate.service_state') }}</dt>
										<dd class="col-sm-6">{{ state.service_state || '-' }}</dd>
										<dt class="col-sm-6">{{ $t('winupdate.history_count') }}</dt>
										<dd class="col-sm-6">{{ state.history_count }}</dd>
										<dt class="col-sm-6">{{ $t('winupdate.failed_count') }}</dt>
										<dd class="col-sm-6">{{ state.failed_count }}</dd>
									</dl>
								</div>
							</div>
						</div>

						<div class="detail-section" v-if="items.length">
							<div class="detail-section-header">
								<h2 class="detail-section-title">
									{{ $t('winupdate.recent_updates') }}
								</h2>
							</div>
							<table class="table table-striped">
								<thead>
									<tr>
										<th>{{ $t('winupdate.kb') }}</th>
										<th>{{ $t('winupdate.title') }}</th>
										<th>{{ $t('winupdate.date') }}</th>
										<th>{{ $t('winupdate.status') }}</th>
									</tr>
								</thead>
								<tbody>
									<tr v-for="row in items" :key="row.id">
										<td>{{ row.kb || '-' }}</td>
										<td>{{ row.title }}</td>
										<td>{{ row.date || '-' }}</td>
										<td>{{ row.status }}</td>
									</tr>
								</tbody>
							</table>
						</div>
					</template>
				</div>
			</Teleport>
		`,
	}
}
