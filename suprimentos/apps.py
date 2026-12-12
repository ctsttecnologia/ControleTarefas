# suprimentos/apps.py
from django.apps import AppConfig


class SuprimentosConfig(AppConfig):
    default_auto_field = "django.db.models.BigAutoField"
    name = "suprimentos"
    verbose_name = "Suprimentos"

    def ready(self):
        from . import signals  # noqa: F401  — registra os receivers