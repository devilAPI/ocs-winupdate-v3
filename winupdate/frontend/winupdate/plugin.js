// WinUpdate extension entry point.
// The core loader fetches this file and calls register(api) once the
// extension is enabled (see src/extensions/loader.js).
;(() => {
	window.OCS_EXTENSIONS = window.OCS_EXTENSIONS || {}

	window.OCS_EXTENSIONS["winupdate"] = {
		async register(api) {
			const locales = ["en", "fr", "de"]
			for (const loc of locales) {
				const data = await fetch(
					api.withBase(`extensions/winupdate/locales/${loc}.json`)
				).then((r) => r.json())
				api.mergeI18n(loc, data)
			}

			const AppLayout = api.getComponent("AppLayout")

			const pageMod = await api.importModule("/extensions/winupdate/components/WinupdPage.js")
			const WinupdPage = await pageMod.createComponent(api)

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

			// Machine detail tab. Core renders the tab from a synthetic category;
			// WinupdAssetTab teleports its content into the resulting pane.
			const tabMod = await api.importModule(
				"/extensions/winupdate/components/WinupdAssetTab.js"
			)
			api.registerSlot("inventory.asset.detail.afterAccountInfo", {
				component: async () => tabMod.createComponent(api),
			})

			installWinupdateDetailTab(api)
		},
	}

	// -------------------------------------------------------------------------
	// Asset detail: own top-level tab (no core patch and no manual tab DOM).
	//
	// The Detail page builds its b-tabs from the categories/ API. Append a
	// synthetic, client-side-only protected category to that one response so
	// core renders and manages a real b-tab. Other category consumers keep
	// seeing the real list. The ID is distinct from pkgmgr's 9000, and the HTTP
	// wrapper composes with other extensions' wrappers around the same client.
	const WINUPDATE_DETAIL_CATEGORY = {
		id: 9100,
		name: "Windows Update",
		is_protected: true,
		inventory_sections: [],
	}

	function winupdateDetailAssetId() {
		const match = window.location.pathname.match(
			/\/inventory\/asset\/([^/]+)\/?$/
		)
		return match ? match[1] : null
	}

	function isWinupdateDetailCategoriesCall(url, config, assetId) {
		if (typeof url !== "string" || !url.split("?")[0].endsWith("categories/")) {
			return false
		}
		// The Detail page always asks for expanded sections; other callers
		// either use no expand or a different one.
		if (config?.params?.expand !== "inventory_sections") return false
		// The extension slot exists on asset details, not network-device details.
		return assetId !== null
	}

	function installWinupdateDetailTab(api) {
		const http = api.http
		if (!http || http.__winupdateDetailTab) return
		http.__winupdateDetailTab = true

		// Core fetches the asset base immediately before categories. Reuse that
		// response to keep non-Windows tab bars untouched, without another request.
		let detailAssetId = null
		let detailAssetOs = ""
		const origGet = http.get.bind(http)
		http.get = (url, config) => {
			const assetId = winupdateDetailAssetId()
			const categoriesCall = isWinupdateDetailCategoriesCall(url, config, assetId)
			const baseMatch =
				typeof url === "string"
					? url.split("?")[0].match(/(?:^|\/)asset\/bases\/([^/]+)\/?$/)
					: null

			return origGet(url, config).then((res) => {
				try {
					if (baseMatch && assetId === baseMatch[1]) {
						detailAssetId = assetId
						detailAssetOs = res.data?.osname ?? ""
					}
					if (
						categoriesCall &&
						detailAssetId === assetId &&
						/windows/i.test(detailAssetOs)
					) {
						const d = res.data
						const list = Array.isArray(d)
							? d
							: d && Array.isArray(d.results)
								? d.results
								: null
						if (
							list &&
							!list.some((c) => c && c.id === WINUPDATE_DETAIL_CATEGORY.id)
						) {
							list.push({ ...WINUPDATE_DETAIL_CATEGORY, inventory_sections: [] })
						}
					}
				} catch (e) {
					// Never break the host application.
				}
				return res
			})
		}

		// Hide the "no inventory" fallback core renders inside our empty
		// synthetic category; our teleported UI is the pane's only visible content.
		if (!document.getElementById("winupdate-ext-style")) {
			const style = document.createElement("style")
			style.id = "winupdate-ext-style"
			style.textContent =
				".winupdate-ext-pane > *:not(.winupdate-ext-mount){display:none !important;}"
			document.head.appendChild(style)
		}
	}
})()
