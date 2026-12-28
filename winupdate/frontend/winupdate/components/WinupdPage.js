// Windows Update page: dashboard, machines, update history, actions, settings.
//
// Per-tab permissions (lib/tabPermissions.js): each tab requires its own
// backend permissions - dashboard needs state+item, machines needs state,
// history needs item. Unauthorized tabs are filtered out and the first
// authorized tab is activated (a requested ?tab= is honored when
// authorized). The hotfix permission gate is preserved: the localStorage
// cache fast path requires every permission; on any cache miss the page
// re-checks against the authoritative myaccount endpoint and refreshes the
// cache. Backend permissions remain authoritative.
import {
	WINUPDATE_ALL_PERMISSIONS,
	chooseActiveTab,
	filterAuthorizedTabs,
} from "../lib/tabPermissions.js"

export async function createComponent(api) {
	const PageHeader = api.getComponent("PageHeader")
	const Alert = api.getComponent("Alert")
	const Loader = api.getComponent("Loader")

	const DashboardMod = await api.importModule("/extensions/winupdate/components/WinupdDashboard.js")
	const WinupdDashboard = await DashboardMod.createComponent(api)
	const MachinesMod = await api.importModule("/extensions/winupdate/components/WinupdMachines.js")
	const WinupdMachines = await MachinesMod.createComponent(api)
	const HistoryMod = await api.importModule("/extensions/winupdate/components/WinupdHistory.js")
	const WinupdHistory = await HistoryMod.createComponent(api)
	const ActionsMod = await api.importModule("/extensions/winupdate/components/WinupdActions.js")
	const WinupdActions = await ActionsMod.createComponent(api)
	const SettingsMod = await api.importModule("/extensions/winupdate/components/WinupdSettings.js")
	const WinupdSettings = await SettingsMod.createComponent(api)

	const TABS = [
		{ key: "dashboard", label: "winupdate.tab_dashboard" },
		{ key: "machines", label: "winupdate.tab_machines" },
		{ key: "history", label: "winupdate.tab_history" },
		{ key: "actions", label: "winupdate.tab_actions" },
		{ key: "settings", label: "winupdate.tab_settings" },
	]

	return {
		name: "WinupdPage",

		components: {
			PageHeader,
			Alert,
			Loader,
			WinupdDashboard,
			WinupdMachines,
			WinupdHistory,
			WinupdActions,
			WinupdSettings,
		},

		data() {
			return {
				activeTab: null,
				// ?tab= requested via the route; honored once permissions are
				// known and only when authorized
				requestedTab: null,
				visibleTabs: [],
				permissionsLoading: true,
				canView: false,
				errored: false,
				errormsg: null,
			}
		},

		created() {
			const wanted = this.$route.query.tab
			if (wanted && TABS.some((t) => t.key === wanted)) this.requestedTab = wanted
			this.checkPermissions()
		},

		methods: {
			// Applies a granted permission set: filters the tabs, picks the
			// active one, and sets the page-level error when nothing is
			// authorized.
			applyPermissions(granted) {
				this.visibleTabs = filterAuthorizedTabs(TABS, granted)
				const active = chooseActiveTab(this.visibleTabs, this.requestedTab)
				if (!active) {
					this.canView = false
					this.errormsg = this.$t("message.dont_have_right_to_see")
					this.errored = true
					return
				}
				this.canView = true
				this.errored = false
				this.errormsg = null
				this.activeTab = active
			},

			// Do not mount data-loading children until the permission gate has
			// completed. Backend permissions remain authoritative.
			async checkPermissions() {
				// Fast path: the cache grants every permission, so every tab is
				// authorized and no authoritative recheck is needed.
				if (api.hasPermissions(WINUPDATE_ALL_PERMISSIONS)) {
					this.applyPermissions(new Set(WINUPDATE_ALL_PERMISSIONS))
					this.permissionsLoading = false
					return
				}
				// Cache miss on at least one permission: re-check against the
				// authoritative myaccount endpoint and refresh the cache.
				try {
					const account = await api.http.get("myaccount/")
					const perms = new Set(account?.data?.full_permissions || [])
					if (typeof localStorage !== "undefined") {
						try {
							localStorage.setItem("permissions", [...perms].join(","))
						} catch (e) {
							/* storage unavailable: ignore */
						}
					}
					this.applyPermissions(perms)
				} catch (e) {
					this.canView = false
					this.errormsg =
						e?.response?.status === 403
							? this.$t("message.dont_have_right_to_see")
							: e.message
					this.errored = true
				} finally {
					this.permissionsLoading = false
				}
			},
		},

		template: `
			<div id="winupdate-page" class="container-xl">
				<PageHeader :page-title="$t('winupdate.page_title')" />
				<div class="page-body winupdate-page">
					<Loader v-if="permissionsLoading" />
					<Alert v-else-if="errored" variant="danger" :message="errormsg" />
					<template v-else-if="canView">
						<ul class="nav nav-tabs mb-3">
							<li v-for="tab in visibleTabs" :key="tab.key" class="nav-item">
								<a
									class="nav-link"
									:class="{ active: activeTab === tab.key }"
									href="#"
									@click.prevent="activeTab = tab.key"
								>
									{{ $t(tab.label) }}
								</a>
							</li>
						</ul>
						<WinupdDashboard v-if="activeTab === 'dashboard'" />
						<WinupdMachines v-else-if="activeTab === 'machines'" />
						<WinupdHistory v-else-if="activeTab === 'history'" />
						<WinupdActions v-else-if="activeTab === 'actions'" />
						<WinupdSettings v-else-if="activeTab === 'settings'" />
					</template>
				</div>
			</div>
		`,
	}
}
