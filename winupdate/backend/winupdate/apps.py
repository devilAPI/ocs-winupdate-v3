"""AppConfig for the winupdate extension."""

import logging

from django.apps import AppConfig

logger = logging.getLogger("extensions.winupdate")


class WinupdateConfig(AppConfig):
    default_auto_field = "django.db.models.BigAutoField"
    name = "extensions.winupdate"
    verbose_name = "WinUpdate"

    def ready(self):
        # Runtime-only registration of the hourly winupdateIngest automation
        # task in the core automation.tasks namespace (no core file edits).
        # Defensive: a core without the automation app must not prevent the
        # extension from loading; the failure is logged loudly instead.
        try:
            from .worker import register_task

            register_task()
        except Exception:
            logger.exception("winupdate: could not register the automation task")
