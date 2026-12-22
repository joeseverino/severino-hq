"""The theme a person has chosen: system, light or dark.

A preference about drawing, so it never reaches a spec or the controller. The
page reads it to render `data-theme` on `<html>` server-side, which is what
lets a chosen theme paint on the first frame with no script.
"""

from dataclasses import dataclass
from typing import Annotated, Literal, TypedDict

from django.db import transaction
from django.utils import timezone

from hq.platform.application.security import Principal, person
from hq.platform.core.models import Appearance
lazy from hq.platform.core.audit import say_on_save

from .command_fields import Choices, Describe
from .describe import listed
from .ui import ended

Theme = Appearance.Theme
# Each theme as the menu offers it: its value, its name and the icon its button draws.
THEME_CHOICES = tuple(
    (value, label, {Theme.LIGHT.value: "sun", Theme.DARK.value: "moon"}.get(value, "laptop"))
    for value, label in Theme.choices
)

SET_THEME = "appearance.theme.set"


def theme_for(user) -> str:
    """The theme to draw for ``user``; anybody signed out follows the system."""

    if user is None or not user.is_authenticated:
        return Theme.SYSTEM
    chosen = Appearance.objects.filter(user=user).values_list("theme", flat=True).first()
    return chosen or Theme.SYSTEM


@dataclass(frozen=True, slots=True)
class ThemeCommand:
    """The theme to draw your pages in."""

    theme: Annotated[str, Choices(Theme.choices), Describe(api="The theme to draw your pages in.")]


class ThemeSet(TypedDict):
    """The theme your pages are drawn in, as the call left it."""

    ok: Literal[True]
    theme: Annotated[str, Describe(ended(f"The theme now set: {listed(Theme.values)}"))]


def set_theme(command: ThemeCommand, *, principal: Principal) -> ThemeSet:
    """Set, not cycle, so a repeated request cannot undo itself. People only."""

    user = person(principal)
    theme = command.theme

    with transaction.atomic():
        row = Appearance.objects.select_for_update().filter(user=user).first() or Appearance(user=user)
        if row.theme == theme:
            return {"ok": True, "theme": theme}
        row.theme = theme
        row.changed_at = timezone.now()
        say_on_save(row, f"Theme set to {Theme(theme).label}")
        row.save()
    return {"ok": True, "theme": theme}
