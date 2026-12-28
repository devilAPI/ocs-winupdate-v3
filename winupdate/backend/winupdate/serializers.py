"""DRF serializers for the winupdate extension."""

from rest_framework import serializers

from .models import WinupdAction, WinupdItem, WinupdState


class WinupdStateSerializer(serializers.ModelSerializer):
    asset_name = serializers.CharField(source="asset.name", read_only=True)

    class Meta:
        model = WinupdState
        fields = [
            "id",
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
        ]


class WinupdItemSerializer(serializers.ModelSerializer):
    asset_name = serializers.CharField(source="asset.name", read_only=True)

    class Meta:
        model = WinupdItem
        fields = [
            "id",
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
            "present",
        ]


class WinupdActionSerializer(serializers.ModelSerializer):
    created_by_name = serializers.SerializerMethodField()

    class Meta:
        model = WinupdAction
        fields = [
            "id",
            "kind",
            "asset_ids",
            "package",
            "created_by_name",
            "created_at",
        ]

    def get_created_by_name(self, obj):
        return obj.created_by.username if obj.created_by_id else None

    def to_representation(self, instance):
        data = super().to_representation(instance)
        # attached by the viewset (one GROUP BY per page, never per row)
        summary = getattr(instance, "result_summary", None)
        if summary is not None:
            data["result_summary"] = summary
        return data


class WinupdActionCreateSerializer(serializers.Serializer):
    """Validates the create payload; target scope is checked in the view."""

    KINDS = ("scan", "install")

    kind = serializers.ChoiceField(choices=KINDS)
    asset_ids = serializers.ListField(
        child=serializers.IntegerField(min_value=1),
        allow_empty=False,
        max_length=50,
    )
