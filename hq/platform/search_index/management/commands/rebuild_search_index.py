import json
from typing import override

from django.core.management.base import BaseCommand
from django.db import DEFAULT_DB_ALIAS

from hq.platform.application.resources import resource_search_definitions
from hq.platform.search_index import in_place
from hq.platform.search_index.services import reproject


class Command(BaseCommand):
    help = (
        "Build HQ's full-text search again from its records: each index in one transaction, the drawn rows in batches."
    )

    @override
    def handle(self, *args, **options):
        self.stdout.write(
            json.dumps(
                {
                    **reproject(),
                    "in_place": in_place.install(resource_search_definitions(), DEFAULT_DB_ALIAS, again=True),
                },
                sort_keys=True,
            )
        )
