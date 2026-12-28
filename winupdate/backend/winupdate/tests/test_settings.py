"""Tests for the Settings-tab diagnostics endpoint (`/winupdate/settings/`).

The endpoint is deliberately narrow: extension version + three core deployment
knobs + the agent frequency. It must be readable by any authenticated user,
must never expose inventory data, and must degrade to nulls (never 500) when
the core config rows are missing or malformed.
"""

import pytest
from django.contrib.auth.models import User
from rest_framework.test import APIRequestFactory, force_authenticate

from extensions.winupdate.views import WinupdSettingsView
from config.models import Config


@pytest.fixture
def user(db):
    return User.objects.create_user("settingsuser", "s@a.a", "pw")


def _get(view_user):
    request = APIRequestFactory().get("/winupdate/settings/")
    if view_user is not None:
        force_authenticate(request, user=view_user)
    return WinupdSettingsView.as_view()(request)


def test_anonymous_is_rejected(db):
    response = _get(None)
    assert response.status_code in (401, 403)


def test_plain_authenticated_user_gets_the_diagnostics(db, user):
    response = _get(user)
    assert response.status_code == 200
    body = response.data
    assert set(body) == {"installed_version", "deployment", "agent"}
    # no inventory/asset data may leak through a settings request
    assert "machines" not in body
    assert "recent_failed" not in body
    assert body["installed_version"] == "" or isinstance(
        body["installed_version"], str
    )


def test_enabled_extension_version_is_reported(db, user):
    from django.apps import apps

    extension_model = apps.get_model("extension", "Extension")
    extension_model.objects.update_or_create(
        django_app="winupdate",
        defaults={"name": "WinUpdate", "version": "9.9.9", "enabled": True},
    )
    body = _get(user).data
    assert body["installed_version"] == "9.9.9"


def test_core_deployment_and_agent_config_are_exposed(db, user):
    Config.objects.update_or_create(
        name="deployment",
        defaults={
            "value": [
                {"name": "enabled", "value": True},
                {"name": "execution_timeout", "value": 1800},
                {"name": "deployment_timeout", "value": 600},
                {"name": "auto_retry", "value": False},
                {"name": "max_retry", "value": 2},
                {"name": "period_latency", "value": 60},
            ]
        },
    )
    Config.objects.update_or_create(
        name="agent",
        defaults={"value": [{"name": "frequency", "value": 1}]},
    )
    body = _get(user).data
    assert body["deployment"] == {
        "enabled": True,
        "execution_timeout": 1800,
        "deployment_timeout": 600,
        "auto_retry": False,
        "max_retry": 2,
        "period_latency": 60,
    }
    assert body["agent"] == {"frequency_hours": 1}


def test_missing_or_malformed_config_degrades_to_nulls(db, user):
    Config.objects.filter(name__in=["agent", "deployment"]).delete()
    body = _get(user).data
    assert body["deployment"]["enabled"] is None
    assert body["agent"]["frequency_hours"] is None

    # a config row whose value is not a list of items must not raise
    Config.objects.update_or_create(name="deployment", defaults={"value": {"x": 1}})
    body = _get(user).data
    assert body["deployment"]["enabled"] is None
