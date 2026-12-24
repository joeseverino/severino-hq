from typing import override

from django.apps import AppConfig


class ReceiptsConfig(AppConfig):
    name = "hq.domains.receipts"
    label = "receipts"
    verbose_name = "Receipts"

    @override
    def ready(self):
        from hq.platform.core.audit import register_audit

        from .models import Receipt

        register_audit(Receipt, "Receipt")
