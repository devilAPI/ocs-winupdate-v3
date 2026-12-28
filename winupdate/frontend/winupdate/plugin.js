// WinUpdate extension entry point.
// The core loader fetches this file with a classic <script> tag and calls
// register(api) once the extension is enabled (see src/extensions/loader.js),
// so this file stays an IIFE without static imports; modules are loaded
// through api.importModule (dynamic import).
;(() => {
	window.OCS_EXTENSIONS = window.OCS_EXTENSIONS || {}

	window.OCS_EXTENSIONS["winupdate"] = {
		async register(api) {
			const locales = ["en", "fr", "de"]
			const loadLocale = async (loc) => {
				const response = await fetch(
					api.withBase(`extensions/winupdate/locales/${loc}.json`)
				)
				if (!response.ok) throw new Error(`HTTP ${response.status}`)
				api.mergeI18n(loc, await response.json())
			}
			// One bounded retry per locale: a transient fetch failure must
			// not leave raw i18n keys in the menu for the whole session.
			const loadLocaleWithRetry = async (loc) => {
				try {
					await loadLocale(loc)
				} catch (e) {
					await new Promise((resolve) => setTimeout(resolve, 1000))
					await loadLocale(loc)
				}
			}
			await Promise.all(
				locales.map(async (loc) => {
					try {
						await loadLocaleWithRetry(loc)
					} catch (e) {
						console.error(`[winupdate] failed to load ${loc} locale:`, e)
					}
				})
			)

			const AppLayout = api.getComponent("AppLayout")

			// Complete every failure-prone import before changing core registries.
			const pageMod = await api.importModule("/extensions/winupdate/components/WinupdPage.js")
			const WinupdPage = await pageMod.createComponent(api)
			const tabMod = await api.importModule(
				"/extensions/winupdate/components/WinupdAssetTab.js"
			)
			// A stable options object avoids remounting whenever the slot context
			// is reevaluated by ExtensionSlot.vue.
			const WinupdAssetTab = await tabMod.createComponent(api)

			// Own tab on the asset detail page. The mechanism lives in
			// lib/detailTab.js and uses composable axios interceptors (no
			// http.get monkey-patching), so it coexists with other
			// extensions such as pkgmgr that wrap the same client.
			const detailTabMod = await api.importModule(
				"/extensions/winupdate/lib/detailTab.js"
			)
			detailTabMod.installDetailTab(api)

			api.addRoute({
				path: "/winupdate",
				name: "WinupdPage",
				component: WinupdPage,
				meta: { layout: AppLayout, requireAuth: true },
			})

			api.addMenuItem({
				type: "header",
				index: "winupdate",
				headerKey: "winupdate.menu_title",
				link: "/winupdate",
				route: "WinupdPage",
				icon: "arrows-rotate",
			})

			api.registerSlot("inventory.asset.detail.afterAccountInfo", {
				component: WinupdAssetTab,
			})
		},
	}
})()
