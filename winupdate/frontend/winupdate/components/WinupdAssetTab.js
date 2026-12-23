// Widget for the core asset detail page: injects a native-looking
// "Windows Update" TAB into the page's tab bar.
//
// The core has no slot for adding tabs to the asset detail page (only
// 'inventory.asset.detail.afterAccountInfo', which renders at the bottom
// of the Information tab), and core files must not be modified. So this
// component mounts through that slot and then DOM-adopts itself: it
// appends a tab button to the page's [role=tablist] and moves its own
// element into the .tab-content container as a tab pane, coordinating
// active states with the core's bootstrap-vue-next tabs.
//
// The tab is only injected when the machine actually reports Windows
// Update data (non-Windows machines keep their tab bar untouched).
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
			assetId: { immediate: true, handler: "load" },
		},

		data() {
			return {
				loading: false,
				errored: false,
				errormsg: null,
				state: null,
				items: [],
				injected: false,
			}
		},

		methods: {
			async load() {
				if (!this.assetId) return
				this.loading = true
				this.errored = false
				try {
					const res = await api.http.get("winupdate/machines/", {
						params: { asset: this.assetId },
					})
					this.state = (res?.data?.results ?? res?.data ?? [])[0] ?? null
					if (!this.state) return // no winupdate data: no tab
					const res2 = await api.http.get("winupdate/items/", {
						params: { asset: this.assetId, limit: 15 },
					})
					this.items = res2?.data?.results ?? res2?.data ?? []
					this.injectTab()
				} catch (e) {
					this.errormsg = e.message
					this.errored = true
				} finally {
					this.loading = false
				}
			},

			// ---- tab injection -------------------------------------------------
			injectTab() {
				if (this.injected || typeof document === "undefined") return
				const paneContainer = this.$el.closest(".tab-content")
				const tablist = document.querySelector('[role="tablist"]')
				if (!paneContainer || !tablist || !this.$el) {
					// asset page layout not found: stay in place (bottom slot)
					return
				}

				// tab button, styled like the core's ocs-menu-tab items
				const li = document.createElement("li")
				li.className = "nav-item ocs-menu-tab"
				li.setAttribute("role", "presentation")
				const btn = document.createElement("button")
				btn.type = "button"
				btn.className = "nav-link"
				btn.setAttribute("role", "tab")
				btn.setAttribute("aria-selected", "false")
				btn.textContent = this.$t("winupdate.machine_section_title")
				btn.addEventListener("click", () => this.activateSelf())
				li.appendChild(btn)
				tablist.appendChild(li)

				// pane: adopt this component's own root element
				const pane = document.createElement("div")
				pane.className = "tab-pane card-body"
				pane.setAttribute("role", "tabpanel")
				pane.setAttribute("aria-labelledby", "")
				pane.style.display = "none"
				pane.appendChild(this.$el)
				paneContainer.appendChild(pane)

				this._btn = btn
				this._pane = pane
				this._li = li
				this.injected = true

				// clicking any real tab must hide our pane again (and repair
				// the active classes if the core model did not change, e.g.
				// re-clicking the tab that was active before ours)
				this._onRealTab = (event) => {
					if (!this.injected) return
					const realBtn = event.target.closest('[role="tab"]')
					if (!realBtn || realBtn === this._btn) return
					this.deactivateSelf()
					// let bootstrap-vue-next react first, then make sure the
					// clicked tab's pane is actually visible
					setTimeout(() => {
						const paneId = realBtn.getAttribute("aria-controls")
						const target = paneId
							? document.getElementById(paneId)
							: null
						if (target && !target.classList.contains("active")) {
							target.classList.add("active", "show")
						}
						realBtn.classList.add("active")
						realBtn.setAttribute("aria-selected", "true")
					}, 0)
				}
				tablist.addEventListener("click", this._onRealTab, true)
			},

			activateSelf() {
				if (!this.injected) return
				const tablist = this._btn.closest('[role="tablist"]')
				// deactivate all real tabs
				tablist.querySelectorAll('[role="tab"]').forEach((b) => {
					if (b !== this._btn) {
						b.classList.remove("active")
						b.setAttribute("aria-selected", "false")
					}
				})
				// hide all real panes
				this._pane.parentElement
					.querySelectorAll('[role="tabpanel"]')
					.forEach((p) => {
						if (p !== this._pane) {
							p.classList.remove("active", "show")
							p.style.display = "none"
						}
					})
				this._btn.classList.add("active")
				this._btn.setAttribute("aria-selected", "true")
				this._pane.style.display = ""
				this._pane.classList.add("active", "show")
				this.$el.scrollIntoView({ block: "start" })
			},

			deactivateSelf() {
				if (!this.injected) return
				this._btn.classList.remove("active")
				this._btn.setAttribute("aria-selected", "false")
				this._pane.classList.remove("active", "show")
				this._pane.style.display = "none"
			},

			fmtDate(value) {
				return value
					? new Date(value).toLocaleString(this.$i18n.locale)
					: "-"
			},
		},

		beforeUnmount() {
			if (!this.injected) return
			const tablist = this._btn?.closest?.('[role="tablist"]')
			if (tablist && this._onRealTab) {
				tablist.removeEventListener("click", this._onRealTab, true)
			}
			this._li?.remove()
			// if our pane is active, re-show the first core pane
			if (this._pane?.classList.contains("active")) {
				const first = this._pane.parentElement.querySelector(
					'[role="tabpanel"]'
				)
				first?.classList.add("active", "show")
				tablist?.querySelector('[role="tab"]')?.classList.add("active")
			}
			this._pane?.remove()
			this.injected = false
		},

		template: `
			<div class="winupdate-asset-tab">
				<Alert v-if="errored" variant="danger" :message="errormsg" />
				<template v-else-if="state">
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
				<Loader v-else-if="loading" />
			</div>
		`,
	}
}
