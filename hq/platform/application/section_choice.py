"""The switches of the host's optional sections: one choice for everyone, made
on HQ's own page.

A section is disabled until somebody enables it, and then reads as an extension
that is not installed: ``plugins.composition`` leaves it out of what every page
and call is composed from.
"""

from collections.abc import Iterable
from dataclasses import dataclass
from typing import Annotated, Literal, TypedDict

from django.core.exceptions import ImproperlyConfigured
from django.db import transaction
from pydantic import Field

from hq.domains.control_plane.provider_adapters import CONNECTIONS
lazy from hq.platform.core.audit import say_on_save
lazy from hq.platform.core.models import SectionChoice

from .command_fields import Choices, Describe
from .contracts import Effect
from .host_sections import HOST_DOMAINS
from .integration_specs import CapabilitySpec
from .security import Capability, Principal
from .switched_on import catch_up, held
lazy from .host_work import declare_readings

SET_SECTION = "section.set"


@dataclass(frozen=True, slots=True)
class SectionSwitch:
    """The sections that are enabled and disabled together, by the menu group they stand in."""

    group: str
    sections: tuple[str, ...]


# Every switch there is, in the menu's order. What names none cannot be off.
SWITCHES = tuple(
    SectionSwitch(group, tuple(each.label for each in HOST_DOMAINS if each.switch == group))
    for group in dict.fromkeys(each.switch for each in HOST_DOMAINS if each.switch)
)
GROUPS = tuple(each.group for each in SWITCHES)

if unknown := {group for kind in CONNECTIONS.values() for group in kind.sections}.difference(GROUPS):
    raise ImproperlyConfigured(f"A connection serves sections with no switch: {', '.join(sorted(unknown))}.")


@dataclass(frozen=True, slots=True)
class SectionCommand:
    """A group of sections, and whether it is on."""

    section: Annotated[
        str,
        Choices(zip(GROUPS, GROUPS, strict=True)),
        Describe(api="The menu group whose sections to enable or disable."),
    ]
    on: Annotated[bool, Field(title="Enabled"), Describe(api="Whether they are enabled.")]


class SectionSet(TypedDict):
    """Whether the sections are on, as the call left them."""

    ok: Literal[True]
    section: Annotated[str, Describe("The menu group whose sections were enabled or disabled.")]
    on: Annotated[bool, Describe("Whether they are enabled now.")]


def set_section(command: SectionCommand, *, principal: Principal) -> SectionSet:
    """Set, not toggle, so a repeated request cannot undo itself."""

    with transaction.atomic():
        switch([command.section], on=command.on)
        transaction.on_commit(_composed_anew)
    return {"ok": True, "section": command.section, "on": command.on}


def _composed_anew() -> None:
    """What only the sections enabled now show is due at once, and what only the others do is read no more."""

    catch_up()
    declare_readings()


def switch(groups: Iterable[str], *, on: bool) -> None:
    """Store whether each of ``groups`` is on; its records are left as they are."""

    for group in groups:
        row = SectionChoice.objects.select_for_update().filter(pk=group).first() or SectionChoice(section=group)
        if row.on != on:
            row.on = on
            say_on_save(row, f"{group} {'enabled' if on else 'disabled'}")
            row.save()


def capabilities() -> tuple[CapabilitySpec, ...]:
    return (
        CapabilitySpec(
            SET_SECTION,
            "Enable or disable a section of HQ for everyone. Its records are kept.",
            Effect.REMOTE_WRITE,
            Capability.ARRANGE_SECTIONS,
            SectionCommand,
            set_section,
            execution_notes=("Set the state rather than toggle it, so asking twice changes nothing.",),
            label="Enable or disable a section",
            variants=(("on", "Enable"), ("off", "Disable")),
        ),
    )


def switches() -> tuple[tuple[SectionSwitch, bool], ...]:
    """Each switch, and whether it is on."""

    on = held()
    return tuple((each, on is None or each.group in on) for each in SWITCHES)
