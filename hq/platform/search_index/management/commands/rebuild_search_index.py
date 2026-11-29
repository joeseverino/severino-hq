import json
from typing import override

from django.core.management.base import BaseCommand

from hq.platform.search_index.services import reproject


class Command(BaseCommand):
    help = "Draw the HQ full-text search projection again from its records, in batches."

    @override
    def handle(self, *args, **options):
        self.stdout.write(json.dumps(reproject(), sort_keys=True))
