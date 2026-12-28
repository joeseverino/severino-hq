from pathlib import Path
from typing import override

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError

from hq.platform.application import switched_on
from hq.platform.core import design_gallery


class Command(BaseCommand):
    help = (
        "Write the Design page and its page of each part's states to SEVERINO_DESIGN_GALLERY, as the image build does."
    )
    # The image build runs it as root before HQ's account owns anything, and
    # the model checks open the database, which would ship root's in /data.
    requires_system_checks = ()

    @override
    def add_arguments(self, parser):
        parser.add_argument("--output", type=Path, help="Where to write it instead of SEVERINO_DESIGN_GALLERY.")

    @override
    def handle(self, *args, **options):
        path = options["output"] or settings.SEVERINO_DESIGN_GALLERY
        if path is None:
            raise CommandError(
                "SEVERINO_DESIGN_GALLERY is unset, so this server draws the gallery live; name --output."
            )
        # Every part is drawn, whatever sections this database enables, and none is opened to ask.
        switched_on.hold(switched_on.EVERY)
        size = design_gallery.write(path)
        self.stdout.write(f"{path}: {size} bytes")
