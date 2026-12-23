// Widget for the core asset detail page: per-machine Windows Update state
// and recent update history.
//
// plugin.js injects a synthetic, client-side-only category (id 9100,
// internal name "WinUpd WIN") into the categories/ response the Detail page
// fetches (lib/detailTab.js, axios interceptors). Core renders a real b-tab
// for it. This component is mounted through the
// inventory.asset.detail.afterAccountInfo slot and teleports its UI into
// that tab's pane. Vue and bootstrap-vue-next retain ownership of all tab
// DOM and state.
//
// Fail-closed identification (lib/assetTab.js): the initial lookup matches
// the exact internal name within the asset's vertical tablist and requires
// EXACTLY ONE match. On duplicates or ambiguity nothing is marked, no
// hiding CSS class is added and no data is loaded - a real "Windows Update"
// category is never claimed. Only after unique identification are the
// button/pane marked (data-winupdate-tab/data-winupdate-pane="9100"), the
// pane hidden via the winupdate-ext-pane class, and the visible label
// replaced with the localized winupdate.machine_section_title. Later
// lookups use the marker.
//
// Data loading is gated on BOTH the unique pane existing AND the interceptor
// having injected the category for the current asset (Windows-only).
// Non-Windows assets therefore make zero WinUpdate API calls, and nothing is
// rendered without a pane (no bottom-of-page fallback content).
import {
	detailTabState,
	injectionMatchesAsset,
	onDetailTabEvent,
	WINUPDATE_DETAIL_CATEGORY_NAME,
} from "../lib/detailTab.js"
import {
	findMarkedTab,
	findUniqueCategoryTab,
	markCategoryTab,
	replaceTabLabel,
} from "../lib/assetTab.js"
import { LatestRequestGate, requestWithRetry } from "../lib/request.js"

export async function createComponent(api) {
	const Alert = api.getComponent("Alert")
	const Loader = api.getComponent("Loader")

	return {
		name: "WinupdAssetTab",

		components: { Alert, Loader },

		props: {
			assetId: { type: [String, Number], default: null },
		},

		watch: {
			assetId: { immediate: true, handler: "onAssetChange" },
			// re-apply the localized label after a locale switch
			"$i18n.locale"() {
				this.applyLabel()
			},
		},

		data() {
			return {
				loading: false,
				errored: false,
				errormsg: null,
				state: null,
				items: [],
				// DOM elements of the core-generated tab button/pane. Null
				// until fail-closed identification succeeded; without a pane
				// nothing is rendered anywhere.
				paneEl: null,
				buttonEl: null,
				// asset id (string) for which a load was already attempted
				loadedAssetId: null,
				// last label we applied to the tab button (locale changes)
				appliedLabel: null,
				// false until mounted: the immediate assetId watcher fires
				// before created()/mounted() and must not touch the DOM or
				// start requests
				active: false,
			}
		},

		created() {
			// non-reactive: abort/generation protection for overlapping loads
			this.gate = new LatestRequestGate()
			// non-reactive: DOM observer and interceptor-event subscription
			this.observer = null
			this.unsubscribeDetail = null
		},

		mounted() {
			this.active = true
			// The interceptor notifies when the category injection state
			// changes; this closes the gap where the DOM does not mutate
			// after an injection. No polling anywhere.
			this.unsubscribeDetail = onDetailTabEvent(() => this.locateTab())
			this.startObserving()
			this.locateTab()
		},

		beforeUnmount() {
			this.active = false
			this.unsubscribeDetail?.()
			this.unsubscribeDetail = null
			this.stopObserving()
			this.gate.cancel()
		},

		methods: {
			onAssetChange() {
				// Re-arm identification for the new asset. Data loads only
				// after the unique pane exists AND the interceptor injected
				// the category for THIS asset.
				this.gate?.cancel()
				this.state = null
				this.items = []
				this.loadedAssetId = null
				this.loading = false
				this.errored = false
				this.errormsg = null
				this.paneEl = null
				this.buttonEl = null
				if (!this.active) return
				this.startObserving()
				this.locateTab()
			},

			startObserving() {
				this.stopObserving()
				if (!this.active) return
				if (typeof MutationObserver === "undefined") return
				if (typeof document === "undefined") return
				const target = document.getElementById("detail") || document.body
				if (!target) return
				this.observer = new MutationObserver(() => this.locateTab())
				this.observer.observe(target, { childList: true, subtree: true })
			},

			stopObserving() {
				this.observer?.disconnect()
				this.observer = null
			},

			// `root` defaults to the document; injectable for tests.
			locateTab(root = typeof document !== "undefined" ? document : null) {
				if (!this.active) return
				if (!root) return
				// Fail-closed gate, checked BEFORE the fast path, marker
				// lookup, marking and Teleport: only ever touch the tab when
				// the interceptor injected the synthetic category for the
				// CURRENT asset. Otherwise a real "WinUpd WIN" category or a
				// stale marked pane from a previous asset could be hidden on
				// non-Windows assets or during navigation.
				if (!injectionMatchesAsset(detailTabState, this.assetId)) {
					this.paneEl = null
					this.buttonEl = null
					return
				}
				// fast path: already identified and still connected
				if (this.paneEl?.isConnected && this.buttonEl?.isConnected) {
					this.maybeLoad()
					return
				}
				this.paneEl = null
				this.buttonEl = null
				// later lookups use the marker; the initial lookup is the
				// fail-closed unique-name identification
				let found = findMarkedTab(root)
				if (!found) {
					const unique = findUniqueCategoryTab(
						root,
						WINUPDATE_DETAIL_CATEGORY_NAME
					)
					if (!unique) return // fail closed: no marker, no class, no load
					found = markCategoryTab(unique.button, unique.pane)
				}
				this.buttonEl = found.button
				this.paneEl = found.pane
				this.applyLabel()
				this.maybeLoad()
			},

			applyLabel() {
				const button = this.buttonEl
				if (!button?.isConnected) return
				const label = this.$t("winupdate.machine_section_title")
				if (
					replaceTabLabel(
						button,
						label,
						WINUPDATE_DETAIL_CATEGORY_NAME,
						this.appliedLabel
					)
				) {
					this.appliedLabel = label
				}
			},

			// Load only when the unique pane exists for the current asset and
			// the interceptor injected the category for this asset (Windows
			// only). Non-Windows assets never reach this point.
			maybeLoad() {
				const assetId = this.assetId
				if (!assetId) return
				if (!this.paneEl?.isConnected) return
				if (!injectionMatchesAsset(detailTabState, assetId)) return
				if (this.loadedAssetId === String(assetId)) return
				this.load()
			},

			async load() {
				const assetId = this.assetId
				if (!assetId) return
				this.loadedAssetId = String(assetId)
				const token = this.gate.begin()
				this.loading = true
				this.errored = false
				this.errormsg = null
				this.state = null
				this.items = []
				try {
					const res = await requestWithRetry(api.http, "winupdate/machines/", {
						params: { asset: assetId },
						signal: token.signal,
					})
					if (!this.gate.isCurrent(token)) return
					this.state = (res?.data?.results ?? res?.data ?? [])[0] ?? null
					if (!this.state) return
					const res2 = await requestWithRetry(api.http, "winupdate/items/", {
						params: { asset: assetId, limit: 15 },
						signal: token.signal,
					})
					if (!this.gate.isCurrent(token)) return
					this.items = res2?.data?.results ?? res2?.data ?? []
				} catch (e) {
					if (!this.gate.isCurrent(token)) return
					this.errormsg = e?.message ?? String(e)
					this.errored = true
				} finally {
					if (this.gate.finish(token)) {
						this.loading = false
						// The observer has done its job for this asset on every
						// terminal outcome of the current request: success, no
						// data, or error. Stale (superseded) requests must not
						// disconnect it - a newer request owns the lifecycle.
						this.stopObserving()
					}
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
				<div v-if="paneEl" class="winupdate-asset-tab winupdate-ext-mount">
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
