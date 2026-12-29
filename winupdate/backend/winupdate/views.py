"""DRF endpoints for the winupdate extension, mounted at /api/winupdate/.

All read endpoints are read-only and never ingest: ingestion happens only in
the hourly winupdateIngest automation worker (worker.py) or through the
manual, scoped, strongly permissioned and throttled ingest endpoint. Item
reads are present=True only - tombstones are invisible in every current API
and count. Responses are bounded: lists are paginated, and the dashboard
machines array is a bounded page with next/previous links.

The machines/export/ and items/export/ endpoints provide scoped, permissioned,
streaming CSV exports with the same filters as the list endpoints, deterministic
ordering, no pagination and spreadsheet formula-injection mitigation.
"""

import csv
import logging
from datetime import datetime

from asset.inventory_base.models import InventoryBase
from asset.inventory_base.scope import AssetScopeMixin, visible_asset_ids_for
from django.db.models import Count, F, Min, Q
from django.http import StreamingHttpResponse
from rest_framework import serializers, viewsets
from rest_framework.exceptions import ValidationError
from rest_framework.pagination import LimitOffsetPagination
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.throttling import UserRateThrottle
from rest_framework.views import APIView

from permission.permissions import DefaultModelPermissions
from rest_framework.filters import search_smart_split

from .ingestion import ReportError, assets_with_section, ingest_asset
from .deployment import create_action, delete_action, kind_word, result_summary
from .models import WinupdAction, WinupdItem, WinupdState
from .serializers import (
    WinupdActionCreateSerializer,
    WinupdItemSerializer,
    WinupdStateSerializer,
)

logger = logging.getLogger("extensions.winupdate")

ITEM_SEARCH_FIELDS = ("kb", "title", "description", "asset__name")
MACHINE_SEARCH_FIELDS = ("asset__name",)

DASHBOARD_PAGE_DEFAULT = 100
DASHBOARD_PAGE_MAX = 1000
# Bound on pagination offsets: huge offsets are rejected (400) instead of
# being pushed into SQL OFFSET clauses.
MAX_PAGE_OFFSET = 1_000_000
DASHBOARD_RECENT_FAILED = 20
CSV_STREAM_CHUNK = 500
# Spreadsheet formula-injection prefixes (=, +, @), plus leading tab/CR/LF
# which spreadsheets also interpret as formula/start-of-cell markers. A bare
# leading '-' is NOT prefixed: it is common in legitimate data (machine names,
# KB-less titles) and is not a formula trigger in Excel or Google Sheets.
CSV_DANGEROUS_PREFIXES = ("=", "+", "@", "\t", "\r", "\n")


class WinupdatePagination(LimitOffsetPagination):
    default_limit = 100
    max_limit = 1000

    def paginate_queryset(self, queryset, request, view=None):
        # DRF otherwise evaluates COUNT(*) before get_offset(). Reject junk
        # before any data query, then let the normal implementation proceed.
        self.get_limit(request)
        self.get_offset(request)
        return super().paginate_queryset(queryset, request, view=view)

    def get_offset(self, request):
        try:
            offset = int(request.query_params.get(self.offset_query_param, 0))
        except (TypeError, ValueError):
            return 0
        if offset < 0:
            return 0
        if offset > MAX_PAGE_OFFSET:
            raise ValidationError({"offset": f"must not exceed {MAX_PAGE_OFFSET}"})
        return offset


class WinupdateIngestThrottle(UserRateThrottle):
    scope = "winupdate_ingest"
    rate = "6/min"


class WinupdateExportThrottle(UserRateThrottle):
    """Bounds unpaginated streaming exports (full filtered result sets)."""

    scope = "winupdate_export"
    rate = "30/min"


class WinupdateActionThrottle(UserRateThrottle):
    """Bounds action creation (each one builds a deployment package)."""

    scope = "winupdate_action"
    rate = "10/min"


class AssetIngestSerializer(serializers.Serializer):
    asset = serializers.IntegerField(min_value=1, max_value=9223372036854775807)


def _validated_asset_id(value):
    serializer = AssetIngestSerializer(data={"asset": value})
    serializer.is_valid(raise_exception=True)
    return serializer.validated_data["asset"]


class DashboardPermission(DefaultModelPermissions):
    def has_permission(self, request, view):
        return super().has_permission(request, view) and request.user.has_perm(
            "winupdate.view_winupditem"
        )


class IngestPermission(DefaultModelPermissions):
    """Ingest reads state and replaces both state and item snapshots."""

    REQUIRED = [
        "winupdate.view_winupdstate",
        "winupdate.add_winupditem",
        "winupdate.change_winupdstate",
        "winupdate.change_winupditem",
        "winupdate.delete_winupditem",
    ]

    def has_permission(self, request, view):
        return super().has_permission(request, view) and all(
            request.user.has_perm(perm) for perm in self.REQUIRED
        )


class MachinesExportPermission(DefaultModelPermissions):
    """Machines export reads state rows; requires the state view permission."""

    def has_permission(self, request, view):
        return super().has_permission(request, view) and request.user.has_perm(
            "winupdate.view_winupdstate"
        )


class ItemsExportPermission(DefaultModelPermissions):
    """Items export reads item rows; requires the item view permission."""

    def has_permission(self, request, view):
        return super().has_permission(request, view) and request.user.has_perm(
            "winupdate.view_winupditem"
        )


def _asset_is_visible(request, asset):
    visible = visible_asset_ids_for(request)
    if visible is None:
        return True
    return visible.filter(pk=asset.id).exists()


def _visible_assets_with_section(request):
    """assets_with_section() intersected with the user's visible assets.

    Kept for diagnostics and out-of-tree callers. The read endpoints
    deliberately never call it: GET requests must not sweep ingestion -
    ingestion belongs to the hourly worker and the manual ingest endpoint.
    """
    assets = assets_with_section()
    visible = visible_asset_ids_for(request)
    if visible is None:
        return assets
    return assets.filter(id__in=visible)


# --- shared filter helpers (list endpoints and exports use the same ones) ---


def _apply_asset_filter(qs, params):
    asset = str(params.get("asset") or "").strip()
    if asset:
        # guard: a non-numeric asset value would raise ValueError -> 500
        qs = qs.filter(asset_id=_validated_asset_id(asset))
    return qs


def _apply_item_filters(qs, params):
    qs = _apply_asset_filter(qs, params)
    status = params.get("status")
    if status:
        qs = qs.filter(status__iexact=status)
    source = params.get("source")
    if source:
        qs = qs.filter(source__iexact=source)
    kb = params.get("kb")
    if kb:
        qs = qs.filter(kb__iexact=kb)
    return qs


def _get_search_terms(params):
    """DRF SearchFilter.get_search_terms semantics, shared by the list
    endpoints and the exports: smart_split keeps quoted phrases together,
    commas split terms, quoted literals are unescaped."""
    raw = str(params.get("search") or "")
    return [term for term in search_smart_split(raw) if term]


def _apply_search(qs, params, fields):
    """SearchFilter semantics: terms are ANDed, fields within a term ORed."""
    for term in _get_search_terms(params):
        query = Q()
        for field in fields:
            query |= Q(**{f"{field}__icontains": term})
        qs = qs.filter(query)
    return qs


def _apply_ordering(qs, params, allowed, default):
    """OrderingFilter semantics on a whitelist; invalid fields are ignored.

    A unique 'id' tiebreaker is always appended so the ordering is
    deterministic - required for stable pagination and for exports.
    """
    ordering = str(params.get("ordering") or "").strip()
    fields = []
    if ordering:
        for term in ordering.split(","):
            term = term.strip()
            if not term:
                continue
            name = term[1:] if term.startswith("-") else term
            if name in allowed:
                fields.append(term)
    if not fields:
        fields = list(default)
    if not any(field.lstrip("-") == "id" for field in fields):
        fields.append("id")
    return qs.order_by(*fields)


def _bounded_page_params(request, default=DASHBOARD_PAGE_DEFAULT, maximum=DASHBOARD_PAGE_MAX):
    """Parse limit/offset for the dashboard machine page; bounded, 400 on junk."""

    def _parse(name, fallback):
        raw = str(request.query_params.get(name) or "").strip()
        if not raw:
            return fallback
        try:
            return int(raw)
        except ValueError:
            raise ValidationError({name: "must be an integer"})

    limit = _parse("limit", default)
    offset = _parse("offset", 0)
    if limit < 1:
        raise ValidationError({"limit": "must be at least 1"})
    if offset < 0:
        raise ValidationError({"offset": "must not be negative"})
    if offset > MAX_PAGE_OFFSET:
        raise ValidationError({"offset": f"must not exceed {MAX_PAGE_OFFSET}"})
    return min(limit, maximum), offset


def _page_link(request, offset, limit):
    params = request.query_params.copy()
    params["limit"] = str(limit)
    params["offset"] = str(offset)
    return request.build_absolute_uri(f"{request.path}?{params.urlencode()}")


class WinupdStateViewSet(AssetScopeMixin, viewsets.ReadOnlyModelViewSet):
    """Per-machine Windows Update state (read-only; refreshed by the worker).

    AssetScopeMixin restricts the queryset to the machines the requesting
    user may see (core per-asset authorization). Never ingests on GET.
    """

    asset_scope_field = "asset"
    queryset = (
        WinupdState.objects.select_related("asset")
        .annotate(asset_name=F("asset__name"))
        .all()
    )
    serializer_class = WinupdStateSerializer
    permission_classes = [DefaultModelPermissions]
    pagination_class = WinupdatePagination
    ordering = ["-last_scan", "id"]
    ordering_fields = [
        "asset_name",
        "last_search",
        "last_install",
        "last_scan",
        "pending_reboot",
        "service_state",
        "history_count",
        "failed_count",
    ]
    search_fields = MACHINE_SEARCH_FIELDS

    def get_queryset(self):
        qs = super().get_queryset()
        params = self.request.query_params
        qs = _apply_asset_filter(qs, params)
        qs = _apply_search(qs, params, self.search_fields)
        qs = _apply_ordering(qs, params, self.ordering_fields, self.ordering)
        return qs


class WinupdItemViewSet(AssetScopeMixin, viewsets.ReadOnlyModelViewSet):
    """Windows Update history entries across all machines (present only).

    AssetScopeMixin restricts the queryset to the machines the requesting
    user may see (core per-asset authorization). Never ingests on GET.
    """

    asset_scope_field = "asset"
    queryset = (
        WinupdItem.objects.select_related("asset")
        .annotate(asset_name=F("asset__name"))
        .filter(present=True)
    )
    serializer_class = WinupdItemSerializer
    permission_classes = [DefaultModelPermissions]
    pagination_class = WinupdatePagination
    ordering = ["-date", "kb", "id"]
    ordering_fields = ["kb", "date", "status", "asset_name"]
    search_fields = ITEM_SEARCH_FIELDS

    def get_queryset(self):
        qs = super().get_queryset()
        params = self.request.query_params
        qs = _apply_item_filters(qs, params)
        qs = _apply_search(qs, params, self.search_fields)
        qs = _apply_ordering(qs, params, self.ordering_fields, self.ordering)
        return qs


def _installed_version():
    """Version of this extension from the core registry ("" when unknown).

    Read-only and defensive: a registry that is missing (or not migrated) must
    never break a console request, so every failure resolves to "".
    """
    try:
        from django.apps import apps

        extension_model = apps.get_model("extension", "Extension")
        registry_row = extension_model.objects.filter(django_app="winupdate").first()
        return str(getattr(registry_row, "version", "") or "") if registry_row else ""
    except Exception:
        logger.debug("winupdate: could not read the registry version")
        return ""


def _core_config(name):
    """Return the parsed core config rows of `name` as {item_name: value}.

    Core stores the agent/deployment settings as a JSON list of
    {name, value, ...} items in config.Config. Missing rows or an unexpected
    shape resolve to {} so the settings endpoint degrades instead of failing.
    """
    try:
        from config.models import Config

        row = Config.objects.filter(name=name).first()
        if row is None or not isinstance(row.value, list):
            return {}
        return {
            item["name"]: item.get("value")
            for item in row.value
            if isinstance(item, dict) and item.get("name")
        }
    except Exception:
        logger.debug("winupdate: could not read core config %r", name)
        return {}


class WinupdSettingsView(APIView):
    """Read-only diagnostics for the Settings tab.

    Returns what an operator needs to diagnose the two failure modes this
    extension cannot otherwise explain: a deployment that never reaches the
    agents (deployment disabled, long inventory frequency) and a console
    running different code than the application server (version mismatch).

    Deliberately readable by any authenticated user: it exposes the extension
    version and three core deployment knobs, never inventory or asset data.
    """

    permission_classes = [IsAuthenticated]

    def get(self, request):
        deployment = _core_config("deployment")
        agent = _core_config("agent")
        return Response(
            {
                "installed_version": _installed_version(),
                "deployment": {
                    "enabled": deployment.get("enabled"),
                    "execution_timeout": deployment.get("execution_timeout"),
                    "deployment_timeout": deployment.get("deployment_timeout"),
                    "auto_retry": deployment.get("auto_retry"),
                    "max_retry": deployment.get("max_retry"),
                    "period_latency": deployment.get("period_latency"),
                },
                "agent": {
                    "frequency_hours": agent.get("frequency"),
                },
            }
        )


class WinupdDashboardView(APIView):
    """Aggregate dashboard: bounded machine page, status distribution, recent failures.

    Read-only: never ingests. Aggregates and recent failures count
    present=True items only. The machines array is a bounded page
    (limit/offset, default 100, max 1000) with next/previous links, so the
    response size does not grow with the fleet size.
    """

    permission_classes = [DashboardPermission]

    def get_queryset(self):
        return WinupdState.objects.all()

    def get(self, request):
        # Validate before aggregates, COUNT queries, or recent-row reads.
        limit, offset = _bounded_page_params(request)
        # per-asset authorization: only aggregate what the user may see
        visible = visible_asset_ids_for(request)
        states_qs = WinupdState.objects.select_related("asset")
        items_qs = WinupdItem.objects.filter(present=True)
        if visible is not None:
            states_qs = states_qs.filter(asset_id__in=visible)
            items_qs = items_qs.filter(asset_id__in=visible)

        counts = states_qs.aggregate(
            machine_count=Count("id"),
            reboot_pending_count=Count("id", filter=Q(pending_reboot=True)),
        )
        status_counts = dict(
            items_qs.order_by()
            .values_list("status")
            .annotate(n=Count("id"))
            .values_list("status", "n")
        )
        # Top 10 "missing updates": KBs with the most FAILED installs across
        # the visible machines (the collector reports history only - a failed
        # install is the machine missing that update). One row per KB with
        # the number of DISTINCT machines affected and a representative
        # (lexicographically smallest) title; deterministic ordering.
        top_missing = [
            {
                "kb": row["kb"],
                "title": row["title"] or "",
                "machines": row["machines"],
            }
            for row in (
                items_qs.filter(status__iexact="Failed")
                .exclude(kb="")
                .order_by()
                .values("kb")
                .annotate(machines=Count("asset", distinct=True), title=Min("title"))
                .order_by("-machines", "kb")[:10]
            )
        ]
        recent_failed = list(
            items_qs.filter(
                Q(status__iexact="Failed") | Q(status__iexact="Aborted")
            )
            .select_related("asset")
            .order_by("-date", "kb", "id")[:DASHBOARD_RECENT_FAILED]
        )

        total = counts["machine_count"]
        page = list(states_qs.order_by("-last_scan", "id")[offset : offset + limit])
        machines = [
            {
                "asset": s.asset_id,
                "asset_name": s.asset.name,
                "last_search": s.last_search,
                "last_install": s.last_install,
                "pending_reboot": s.pending_reboot,
                "service_state": s.service_state,
                "history_count": s.history_count,
                "failed_count": s.failed_count,
                "last_scan": s.last_scan,
            }
            for s in page
        ]
        next_link = (
            _page_link(request, offset + limit, limit)
            if offset + limit < total
            else None
        )
        previous_link = (
            _page_link(request, max(0, offset - limit), limit) if offset > 0 else None
        )
        # Installed extension version from the registry (empty string when
        # unknown); the console compares it against the latest GitHub
        # release for the update notice.
        installed_version = _installed_version()
        return Response(
            {
                "machines": machines,
                "machines_next": next_link,
                "machines_previous": previous_link,
                "machine_count": total,
                "reboot_pending_count": counts["reboot_pending_count"],
                "status_counts": status_counts,
                "recent_failed": WinupdItemSerializer(recent_failed, many=True).data,
                "top_missing": top_missing,
                "installed_version": installed_version,
            }
        )


class WinupdIngestView(APIView):
    """Force ingestion of one asset's stored WinUpd report (manual helper).

    Immediate, asset-scoped, strongly permissioned and throttled. Expected
    report errors (missing/legacy/partial/mismatched/error reports) return
    409; the last good snapshot is preserved and stays retryable.
    """

    permission_classes = [IngestPermission]
    throttle_classes = [WinupdateIngestThrottle]

    def get_queryset(self):
        return WinupdState.objects.all()

    def post(self, request):
        data = request.data if isinstance(request.data, dict) else {}
        asset_id = _validated_asset_id(data.get("asset"))
        asset = InventoryBase.objects.filter(id=asset_id).first()
        # same response for "does not exist" and "not yours": no existence
        # oracle for machines outside the user's asset scope
        if not asset or not _asset_is_visible(request, asset):
            return Response({"asset": ["not found"]}, 404)
        try:
            state = ingest_asset(asset)
        except ReportError as exc:
            return Response(
                {"detail": str(exc), "code": "invalid_report"}, status=409
            )
        return Response(WinupdStateSerializer(state).data)


# --- streaming CSV exports ---------------------------------------------------


def _csv_cell(value):
    """One CSV cell, with spreadsheet formula-injection mitigation.

    Cells beginning with = + @ or a leading tab/CR/LF are prefixed with an
    apostrophe so Excel and Google Sheets treat them as text instead of a
    formula or control marker.
    """
    if value is None:
        return ""
    if isinstance(value, datetime):
        text = value.isoformat()
    else:
        text = str(value)
    if text[:1] in CSV_DANGEROUS_PREFIXES:
        return "'" + text
    return text


class _Echo:
    """Pseudo-buffer: csv.writer returns the string passed to write()."""

    def write(self, value):
        return value


def _stream_csv(header, rows):
    """Yield CSV lines: the header first, then one line per row."""
    writer = csv.writer(_Echo())
    yield writer.writerow([_csv_cell(cell) for cell in header])
    for row in rows:
        yield writer.writerow([_csv_cell(cell) for cell in row])


class _BaseExportView(APIView):
    """Scoped, permissioned, streaming CSV export (unpaginated by design).

    The response streams one CSV line at a time. Driver cursor buffering is
    backend-dependent and is not claimed to be bounded on every database.
    Filters, search and ordering match the lists and always end with the unique
    id tiebreaker. Request throttling is per process with Django's default
    LocMemCache; a shared cache is required for fleet-global limits.
    """

    throttle_classes = [WinupdateExportThrottle]
    filename = "winupdate-export.csv"
    header = ()

    def get_queryset(self):
        raise NotImplementedError

    def get_rows(self, queryset):
        raise NotImplementedError

    def get(self, request):
        queryset = self.get_queryset()
        response = StreamingHttpResponse(
            _stream_csv(self.header, self.get_rows(queryset)),
            content_type="text/csv; charset=utf-8",
        )
        response["Content-Disposition"] = f'attachment; filename="{self.filename}"'
        return response


class WinupdMachinesExportView(_BaseExportView):
    """Streaming CSV export of machine states (same filters as machines list)."""

    permission_classes = [MachinesExportPermission]
    filename = "winupdate-machines-export.csv"
    header = (
        "asset",
        "asset_name",
        "last_search",
        "last_install",
        "pending_reboot",
        "service_state",
        "history_count",
        "succeeded_count",
        "failed_count",
        "last_scan",
        "last_error",
        "last_report_id",
        "inventory_last_update",
    )

    def get_queryset(self):
        qs = WinupdState.objects.select_related("asset").annotate(
            asset_name=F("asset__name")
        )
        visible = visible_asset_ids_for(self.request)
        if visible is not None:
            qs = qs.filter(asset_id__in=visible)
        params = self.request.query_params
        qs = _apply_asset_filter(qs, params)
        qs = _apply_search(qs, params, MACHINE_SEARCH_FIELDS)
        qs = _apply_ordering(
            qs, params, WinupdStateViewSet.ordering_fields, WinupdStateViewSet.ordering
        )
        return qs

    def get_rows(self, queryset):
        for state in queryset.iterator(chunk_size=CSV_STREAM_CHUNK):
            yield (
                state.asset_id,
                state.asset_name,
                state.last_search,
                state.last_install,
                state.pending_reboot,
                state.service_state,
                state.history_count,
                state.succeeded_count,
                state.failed_count,
                state.last_scan,
                state.last_error,
                state.last_report_id,
                state.inventory_last_update,
            )


class WinupdItemsExportView(_BaseExportView):
    """Streaming CSV export of present items (same filters as items list)."""

    permission_classes = [ItemsExportPermission]
    filename = "winupdate-items-export.csv"
    header = (
        "asset",
        "asset_name",
        "kb",
        "title",
        "date",
        "operation",
        "status",
        "result_code",
        "support_url",
        "description",
        "source",
        "first_seen",
        "last_seen",
        "event_id",
        "report_id",
    )

    def get_queryset(self):
        qs = (
            WinupdItem.objects.select_related("asset")
            .annotate(asset_name=F("asset__name"))
            .filter(present=True)
        )
        visible = visible_asset_ids_for(self.request)
        if visible is not None:
            qs = qs.filter(asset_id__in=visible)
        params = self.request.query_params
        qs = _apply_item_filters(qs, params)
        qs = _apply_search(qs, params, ITEM_SEARCH_FIELDS)
        qs = _apply_ordering(
            qs, params, WinupdItemViewSet.ordering_fields, WinupdItemViewSet.ordering
        )
        return qs

    def get_rows(self, queryset):
        for item in queryset.iterator(chunk_size=CSV_STREAM_CHUNK):
            yield (
                item.asset_id,
                item.asset_name,
                item.kb,
                item.title,
                item.date,
                item.operation,
                item.status,
                item.result_code,
                item.support_url,
                item.description,
                item.source,
                item.first_seen,
                item.last_seen,
                item.event_id,
                item.report_id,
            )


class WinupdActionPermission(DefaultModelPermissions):
    """Model permissions on WinupdAction, mapped to the request method.

    DefaultModelPermissions (core) maps GET -> view, POST -> add and
    DELETE -> delete on the view's queryset model, so the action
    endpoints stay inside the extension's own permission set:
    winupdate.view_winupdaction / .add_winupdaction / .delete_winupdaction.
    """


class WinupdActionViewSet(viewsets.ModelViewSet):
    """On-demand Windows Update actions (scan / install) per machine.

    POST creates one action and one core deployment package (namespace
    "WinUpd ", see deployment.py); the agent executes winupd-action.ps1 on
    its next contact and reports through the package's Result rows, which
    surface as the action's result_summary. DELETE removes the action and
    only the package this extension created (ownership re-verified).

    Per-asset authorization is enforced on every target at create time:
    each requested asset must be visible to the requesting user. Results
    are aggregated with a single GROUP BY per page (no per-action queries).
    """

    http_method_names = ["get", "post", "delete", "head", "options"]
    queryset = (
        WinupdAction.objects.select_related("created_by")
        .annotate(created_by_name=F("created_by__username"))
        .all()
    )
    serializer_class = None  # set per-method below
    permission_classes = [WinupdActionPermission]
    pagination_class = WinupdatePagination
    ordering = ["-created_at", "id"]
    throttle_classes = [WinupdateActionThrottle]
    throttle_scope = "winupdate_action"

    def get_serializer_class(self):
        from .serializers import WinupdActionSerializer

        if self.action in ("create",):
            return WinupdActionCreateSerializer
        return WinupdActionSerializer

    # --- result aggregation: one GROUP BY per page, never per row ---

    def _attach_summaries(self, actions):
        """Attach a result_summary dict to each action of the page."""
        from deployment.result.models import Result

        package_ids = [a.package_id for a in actions if a.package_id]
        counts = {}
        if package_ids:
            rows = (
                Result.objects.filter(package_id__in=package_ids)
                .values("package_id", "status")
                .annotate(n=Count("id"))
            )
            for row in rows:
                bucket = counts.setdefault(
                    row["package_id"], {"success": 0, "pending": 0, "error": 0}
                )
                if row["status"] == 0:
                    bucket["success"] += row["n"]
                elif row["status"] == 3:
                    bucket["error"] += row["n"]
                else:
                    bucket["pending"] += row["n"]
        for action in actions:
            summary = counts.get(action.package_id) or {
                "success": 0,
                "pending": 0,
                "error": 0,
            }
            summary["total"] = len(action.asset_ids or [])
            action.result_summary = summary
        return actions

    def list(self, request, *args, **kwargs):
        page = self.paginate_queryset(self.get_queryset())
        actions = page if page is not None else list(self.get_queryset()[:50])
        self._attach_summaries(actions)
        serializer = self.get_serializer(actions, many=True)
        data = serializer.data
        if page is not None:
            return self.get_paginated_response(data)
        return Response(data)

    def retrieve(self, request, *args, **kwargs):
        action = self.get_object()
        self._attach_summaries([action])
        return Response(self.get_serializer(action).data)

    def create(self, request, *args, **kwargs):
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        asset_ids = serializer.validated_data["asset_ids"]
        kind = serializer.validated_data["kind"]

        # Per-asset authorization: every requested target must be visible
        # to this user. Scoped users cannot reach assets outside their
        # scope through the deployment system.
        visible = visible_asset_ids_for(request)
        if visible is not None:
            allowed = set(
                visible.filter(id__in=asset_ids).values_list("id", flat=True)
            )
            denied = sorted(set(asset_ids) - allowed)
            if denied:
                raise ValidationError(
                    {"asset_ids": f"not visible to this account: {denied}"}
                )

        action = create_action(kind, asset_ids, user=request.user)
        self._attach_summaries([action])
        from .serializers import WinupdActionSerializer

        return Response(WinupdActionSerializer(action).data, status=201)

    def destroy(self, request, *args, **kwargs):
        action = self.get_object()
        delete_action(action)
        return Response(status=204)
