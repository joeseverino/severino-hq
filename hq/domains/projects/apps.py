from typing import override

from django.apps import AppConfig


class ProjectsConfig(AppConfig):
    name = "hq.domains.projects"
    label = "projects"
    verbose_name = "Projects & Labs"

    @override
    def ready(self):
        from hq.platform.core.audit import register_audit

        from .models import Project

        register_audit(Project, "Project")
