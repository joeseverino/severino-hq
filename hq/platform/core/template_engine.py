"""HQ's template engine: Django's, without the tags and filters that write a
moment in a template's own words, with a loader that refuses what no
template may write.

A page shows a moment through ``when`` alone, so a template that asks for
``date``, ``time``, ``timesince``, ``timeuntil`` or ``{% now %}`` fails as it
compiles: "Invalid filter: 'date'". A template of HQ that writes a shape of
``hand_drawn.SHAPES`` fails as it loads.
"""

import os
from pathlib import Path
from typing import Any, override

from django.template import TemplateSyntaxError
from django.template.backends.django import DjangoTemplates
from django.template.base import Origin
from django.template.library import Library
from django.template.loaders import filesystem
lazy from django.conf import settings

lazy from hq.platform.core.hand_drawn import hand_drawn

# What each builtin library loses, by the module Django names it with: a
# moment is written by ``when``, a count by ``counted``, whose phrase agrees
# its verb as ``pluralize`` cannot, and a byte count by ``bytes``.
WITHHELD = {
    "django.template.defaultfilters": frozenset(
        {"date", "time", "timesince", "timeuntil", "pluralize", "filesizeformat"}
    ),
    "django.template.defaulttags": frozenset({"now"}),
}


def _without(library: Library, names: frozenset[str]) -> Library:
    kept = Library()
    kept.tags = {name: tag for name, tag in library.tags.items() if name not in names}
    kept.filters = {name: found for name, found in library.filters.items() if name not in names}
    return kept


class Templates(DjangoTemplates):
    """The ``DjangoTemplates`` backend, its builtins without ``WITHHELD``."""

    # Every engine shares each builtin module's one ``register``
    # (``Engine.get_template_builtins`` through ``library.import_library``),
    # and a parser takes its tags and filters from this engine's list
    # (``Parser.add_library``). So the list holds copies, and the modules stay
    # whole for any other engine: Django's own error page is drawn by one, and
    # it prints a date.
    @override
    def __init__(self, params):
        super().__init__(params)
        engine = self.engine
        engine.template_builtins = [
            _without(library, WITHHELD[path]) if path in WITHHELD else library
            for path, library in zip(engine.builtins, engine.template_builtins, strict=True)
        ]


def ours() -> tuple[str, ...]:
    """The host's template directories, read at each use; an extension ships none."""

    backends: list[dict[str, Any]] = settings.TEMPLATES
    return tuple(f"{Path(directory)}{os.sep}" for backend in backends for directory in backend.get("DIRS", ()))


class FilesystemLoader(filesystem.Loader):
    """Django's filesystem loader, refusing what no template may write (``hand_drawn``)."""

    @override
    def get_contents(self, origin: Origin) -> str:
        contents = super().get_contents(origin)
        if found := hand_drawn(contents):
            name = os.fsdecode(origin.template_name or origin.name)
            raise TemplateSyntaxError("; ".join(f"{name}:{line}: {said}" for line, said in found))
        return contents
