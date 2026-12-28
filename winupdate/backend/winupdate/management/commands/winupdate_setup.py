"""One-time setup: create the WinUpd WIN template section.

The collector (collector.ps1) is embedded into the section target as a
base64 payload: the agent executes template sections with
powershell.exe -Command, and the target column is a TextField, so no
client-side staging or bootstrap deployment package is needed (unlike
file-based collectors). Base64-embedding sidesteps every quoting problem
(command-line quotes, statement separators) the one-liner approach has.
"""

import logging
from pathlib import Path

from automation.scheduler.models import Scheduler
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction
from django.utils.module_loading import import_string
from inventory.field.models import Field
from inventory.section.models import Section
from inventory.template.models import Template

from ...worker import SCHEDULER_DESCRIPTION, SCHEDULER_NAME, WinupdateIngest

logger = logging.getLogger("extensions.winupdate")

SECTION_NAME = "WinUpd WIN"
OS_KEYS = ["WIN"]

COLLECTOR_PATH = Path(__file__).resolve().parents[2] / "collector.ps1"

# template field name -> (json row key, order)
FIELD_SPECS = [
    ("KB", "KB", 1),
    ("TITLE", "TITLE", 2),
    ("DATE", "DATE", 3),
    ("OPERATION", "OPERATION", 4),
    ("STATUS", "STATUS", 5),
    ("RESULT_CODE", "RESULT_CODE", 6),
    ("SUPPORT_URL", "SUPPORT_URL", 7),
    ("DESCRIPTION", "DESCRIPTION", 8),
    ("SOURCE", "SOURCE", 9),
    ("LAST_SEARCH", "LAST_SEARCH", 10),
    ("LAST_INSTALL", "LAST_INSTALL", 11),
    ("PENDING_REBOOT", "PENDING_REBOOT", 12),
    ("SERVICE_STATE", "SERVICE_STATE", 13),
    ("ERROR", "ERROR", 14),
    # shared collector/report contract: report + event identity triple
    ("REPORT_ID", "REPORT_ID", 15),
    ("REPORT_ROWS", "REPORT_ROWS", 16),
    ("EVENT_ID", "EVENT_ID", 17),
]


def collector_target():
    """The PowerShell collector as an inline base64 template-section target."""
    import base64

    source = COLLECTOR_PATH.read_text(encoding="utf-8-sig")
    encoded = base64.b64encode(source.encode("utf-8")).decode("ascii")
    return (
        "[System.Text.Encoding]::UTF8.GetString("
        "[System.Convert]::FromBase64String('" + encoded + "')) "
        "| Invoke-Expression"
    )


class Command(BaseCommand):
    help = (
        "Provision the winupdate extension: WinUpd WIN template section "
        "with the inline PowerShell collector."
    )

    @transaction.atomic
    def handle(self, *args, **options):
        target = collector_target()
        templates = list(
            Template.objects.select_for_update().filter(os__in=OS_KEYS).order_by("id")
        )
        if not templates:
            raise CommandError(
                f"no template with os in {OS_KEYS} found; cannot provision "
                f"'{SECTION_NAME}'"
            )
        for template in templates:
            section = Section.objects.select_for_update().filter(
                name=SECTION_NAME, template=template
            ).first()
            created = section is None
            if section is None:
                section = Section.objects.create(
                    name=SECTION_NAME,
                    template=template,
                    retrieval_method="PW",
                    retrieval_output="JSON",
                    target=target,
                    is_active=True,
                    options=None,
                )
            else:
                section.options = None
                section.retrieval_method = "PW"
                section.retrieval_output = "JSON"
                section.target = target
                section.template = template
                section.is_active = True
                section.save()
            self.stdout.write(
                f"{'created' if created else 'updated'} template section "
                f"'{SECTION_NAME}' on '{template.name}' (os={template.os})"
            )
            self._ensure_fields(section)
        self._ensure_scheduler()
        self.stdout.write(self.style.SUCCESS("winupdate setup done."))

    def _ensure_scheduler(self):
        """Ensure the hourly winupdateIngest Scheduler row exists (idempotent)
        and verify the runtime task registration resolves through core's
        import path. Schedule fields (active, recurrence, hour, day_*,
        is_protected) are set only on CREATE: re-running setup must never
        reset an administrator's intentional schedule changes (e.g. a row
        disabled for maintenance or re-tuned to daily). On an existing row
        only the description is kept in sync. last_execution is never touched.
        A verification failure raises CommandError, which rolls back the
        whole (atomic) setup - section, fields and scheduler row alike.
        """
        scheduler = Scheduler.objects.select_for_update().filter(
            name=SCHEDULER_NAME
        ).first()
        if scheduler is None:
            scheduler = Scheduler.objects.create(
                name=SCHEDULER_NAME,
                description=SCHEDULER_DESCRIPTION,
                active=True,
                recurrence="hourly",
                hour=None,
                day_of_week=None,
                day_of_month=None,
                is_protected=False,
            )
            created = True
        else:
            created = False
            if scheduler.description != SCHEDULER_DESCRIPTION:
                scheduler.description = SCHEDULER_DESCRIPTION
                scheduler.save(update_fields=["description"])
        try:
            task_class = import_string(f"automation.tasks.{SCHEDULER_NAME}")
        except ImportError as exc:
            raise CommandError(
                f"automation task '{SCHEDULER_NAME}' does not resolve through "
                f"core's import path: {exc}"
            )
        if task_class is not WinupdateIngest:
            raise CommandError(
                f"automation task '{SCHEDULER_NAME}' resolved to "
                f"{task_class!r}, expected the runtime-registered WinupdateIngest"
            )
        self.stdout.write(
            f"{'created' if created else 'exists (schedule left untouched)'} "
            f"scheduler row '{SCHEDULER_NAME}' (task import verified)"
        )

    def _ensure_fields(self, section):
        for name, retrieval_value, order in FIELD_SPECS:
            _, created = Field.objects.update_or_create(
                section=section,
                name=name,
                defaults={
                    "override_target": False,
                    "new_target": None,
                    "options": None,
                    "retrieval_value": retrieval_value,
                    "retrieval_method": None,
                    "retrieval_output": None,
                    "order": order,
                },
            )
            self.stdout.write(
                f"{'created' if created else 'updated'} section field '{name}'"
            )
