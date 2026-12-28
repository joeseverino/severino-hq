from typing import override

from django.apps import AppConfig


class DocsIndexConfig(AppConfig):
    name = "hq.domains.docs_index"
    label = "docs_index"
    verbose_name = "Documentation Index"

    @override
    def ready(self):
        from hq.platform.core.audit import register_audit

        from .models import DocumentationRecord
        from .services import AUDIT_TYPE

        register_audit(DocumentationRecord, AUDIT_TYPE)
