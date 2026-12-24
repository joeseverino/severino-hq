from typing import override

from django.apps import AppConfig


class SearchIndexConfig(AppConfig):
    name = "hq.platform.search_index"
    label = "search_index"

    @override
    def ready(self):
        from . import signals  # noqa: F401 - imported to register its receivers
