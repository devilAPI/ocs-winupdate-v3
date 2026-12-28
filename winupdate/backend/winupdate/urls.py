from django.urls import include, path
from rest_framework.routers import DefaultRouter

from .views import (
    WinupdActionViewSet,
    WinupdDashboardView,
    WinupdIngestView,
    WinupdItemsExportView,
    WinupdItemViewSet,
    WinupdMachinesExportView,
    WinupdSettingsView,
    WinupdStateViewSet,
)

router = DefaultRouter()
router.register(r"machines", WinupdStateViewSet, basename="winupdmachine")
router.register(r"items", WinupdItemViewSet, basename="winupditem")
router.register(r"actions", WinupdActionViewSet, basename="winupdaction")

urlpatterns = [
    # custom action paths must be registered BEFORE the router include:
    # the router detail route would otherwise swallow them
    path("dashboard/", WinupdDashboardView.as_view(), name="winupdate-dashboard"),
    path("settings/", WinupdSettingsView.as_view(), name="winupdate-settings"),
    path("ingest/", WinupdIngestView.as_view(), name="winupdate-ingest"),
    path(
        "machines/export/",
        WinupdMachinesExportView.as_view(),
        name="winupdate-machines-export",
    ),
    path(
        "items/export/",
        WinupdItemsExportView.as_view(),
        name="winupdate-items-export",
    ),
    path("", include(router.urls)),
]
