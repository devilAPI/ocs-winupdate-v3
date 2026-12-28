"""Tests for the winupdate_setup management command."""

import pytest
from django.core.management import call_command
from django.core.management.base import CommandError

from inventory.section.models import Section
from inventory.template.models import Template

from extensions.winupdate.management.commands.winupdate_setup import (
    FIELD_SPECS,
    SECTION_NAME,
    collector_target,
)


@pytest.fixture
def win_template(db):
    return Template.objects.create(name="Windows", os="WIN")


@pytest.fixture
def deb_template(db):
    return Template.objects.create(name="Debian", os="DEB")


def test_collector_target_embeds_collector_as_base64():
    import base64

    target = collector_target()
    assert "FromBase64String" in target
    # the payload round-trips to the collector source
    encoded = target.split("FromBase64String('", 1)[1].split("')", 1)[0]
    decoded = base64.b64decode(encoded).decode("utf-8")
    assert "Microsoft.Update.Session" in decoded
    assert "Get-HotFix" in decoded


def test_setup_creates_section_and_fields(win_template, deb_template):
    call_command("winupdate_setup")

    # setup attaches the section to EVERY WIN template (core templates
    # included): assert per-template uniqueness instead of a global count
    for tpl in Template.objects.filter(os="WIN"):
        assert (
            Section.objects.filter(name=SECTION_NAME, template=tpl).count() == 1
        )
    section = Section.objects.get(name=SECTION_NAME, template=win_template)
    assert section.retrieval_method == "PW"
    assert section.retrieval_output == "JSON"
    assert section.is_active is True
    assert "FromBase64String" in section.target
    assert not Section.objects.filter(name=SECTION_NAME, template=deb_template).exists()
    assert section.fields.count() == len(FIELD_SPECS)
    for name, key, order in FIELD_SPECS:
        field = section.fields.get(name=name)
        assert field.retrieval_value == key
        assert field.order == order


def test_setup_is_idempotent(win_template):
    call_command("winupdate_setup")
    call_command("winupdate_setup")
    assert (
        Section.objects.filter(name=SECTION_NAME, template=win_template).count() == 1
    )


def test_setup_updates_existing_target(win_template):
    call_command("winupdate_setup")
    section = Section.objects.get(name=SECTION_NAME, template=win_template)
    section.target = "old"
    section.save()
    call_command("winupdate_setup")
    section.refresh_from_db()
    assert "FromBase64String" in section.target


def test_setup_requires_a_windows_template(deb_template):
    Template.objects.filter(os="WIN").delete()
    with pytest.raises(CommandError):
        call_command("winupdate_setup")


def test_setup_preserves_custom_fields_and_normalizes_execution(win_template):
    from inventory.field.models import Field

    call_command("winupdate_setup")
    section = Section.objects.get(name=SECTION_NAME, template=win_template)
    Field.objects.create(section=section, name="CUSTOM", retrieval_value="CUSTOM")
    known = section.fields.get(name="KB")
    known.override_target = True
    known.new_target = "old"
    known.options = {"legacy": True}
    known.save()
    section.options = {"legacy": True}
    section.save()

    call_command("winupdate_setup")

    section.refresh_from_db()
    known.refresh_from_db()
    assert section.options is None
    assert known.override_target is False
    assert known.new_target is None
    assert known.options is None
    assert section.fields.filter(name="CUSTOM").exists()


# ---- report identity fields + scheduler row -----------------------------------


def test_field_specs_include_report_identity_triple():
    """The shared collector/report contract adds exactly REPORT_ID,
    REPORT_ROWS, EVENT_ID at orders 15/16/17 after the classic 14 fields."""
    names = [name for name, _, _ in FIELD_SPECS]
    assert len(FIELD_SPECS) == 17
    assert names[14:] == ["REPORT_ID", "REPORT_ROWS", "EVENT_ID"]
    orders = {name: order for name, _, order in FIELD_SPECS}
    assert orders["REPORT_ID"] == 15
    assert orders["REPORT_ROWS"] == 16
    assert orders["EVENT_ID"] == 17
    # the classic 14 keep their orders
    assert orders["KB"] == 1 and orders["ERROR"] == 14


def test_setup_creates_hourly_scheduler_row(win_template):
    from automation.scheduler.models import Scheduler

    from extensions.winupdate.worker import SCHEDULER_NAME

    call_command("winupdate_setup")
    row = Scheduler.objects.get(name=SCHEDULER_NAME)
    assert row.recurrence == "hourly"
    assert row.active is True
    assert row.last_execution is None


def test_setup_scheduler_row_is_idempotent_and_preserves_state(win_template):
    from automation.scheduler.models import Scheduler
    from django.utils import timezone

    from extensions.winupdate.worker import SCHEDULER_DESCRIPTION, SCHEDULER_NAME

    call_command("winupdate_setup")
    row = Scheduler.objects.get(name=SCHEDULER_NAME)
    row.last_execution = timezone.now()
    row.save()

    call_command("winupdate_setup")
    call_command("winupdate_setup")
    assert Scheduler.objects.filter(name=SCHEDULER_NAME).count() == 1
    row.refresh_from_db()
    # re-running setup must not reset the schedule/backoff state ...
    assert row.last_execution is not None
    # ... nor an administrator's intentional schedule changes: only the
    # description is kept in sync on an existing row
    row.active = False
    row.recurrence = "daily"
    row.save()
    call_command("winupdate_setup")
    row.refresh_from_db()
    assert row.active is False
    assert row.recurrence == "daily"
    assert row.description == SCHEDULER_DESCRIPTION


def test_setup_rolls_back_everything_on_failure(win_template, monkeypatch):
    """Setup is atomic: a failure part-way (here: scheduler creation) leaves
    no section, field or scheduler rows behind."""
    from automation.scheduler.models import Scheduler

    def boom(*args, **kwargs):
        raise RuntimeError("scheduler table unavailable")

    # _ensure_scheduler creates the row on first run (schedule fields are
    # only set on create); a failure there must roll back the whole setup.
    monkeypatch.setattr(Scheduler.objects, "create", boom)
    with pytest.raises(RuntimeError):
        call_command("winupdate_setup")
    assert not Section.objects.filter(name=SECTION_NAME).exists()
    assert not Scheduler.objects.filter(name="winupdateIngest").exists()


def test_setup_verifies_task_import_and_rolls_back_on_failure(win_template, monkeypatch):
    """S5: setup verifies the runtime task registration resolves through
    core's import path; a failure rolls back section, fields and scheduler
    row (the command is atomic)."""
    from automation.scheduler.models import Scheduler
    from django.core.management.base import CommandError

    from extensions.winupdate.management.commands import winupdate_setup as setup_module

    def broken_import(dotted_path):
        raise ImportError("no module named 'automation.tasks.winupdateIngest'")

    monkeypatch.setattr(setup_module, "import_string", broken_import)
    with pytest.raises(CommandError):
        call_command("winupdate_setup")
    assert not Section.objects.filter(name=SECTION_NAME).exists()
    assert not Scheduler.objects.filter(name="winupdateIngest").exists()


def test_setup_task_import_verification_passes(win_template):
    """The runtime-registered task resolves through core's import path."""
    from django.utils.module_loading import import_string

    from extensions.winupdate.worker import SCHEDULER_NAME, WinupdateIngest

    call_command("winupdate_setup")
    assert import_string(f"automation.tasks.{SCHEDULER_NAME}") is WinupdateIngest
