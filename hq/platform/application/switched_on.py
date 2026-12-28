"""The menu groups whose optional sections are on, as this process holds them.

Read once, and again only when a row of the choice is written, so no request
asks the database for it. What composes HQ by it is ``plugins.composition``;
the switches and the command that sets one are ``section_choice``'s.
"""

from contextlib import suppress

from django.apps import apps
from django.db import DatabaseError

from hq.platform.core.duties import Duty

# Every group, where no choice can have been made: before the models load, and
# on a database not yet migrated, which a system check or a generated reference
# composes HQ on.
type SwitchedOn = frozenset[str] | None
EVERY: SwitchedOn = None


class _ThisProcess:
    """What this process composes HQ by, once it has read it."""

    read = False
    on: SwitchedOn = EVERY


_THIS_PROCESS = _ThisProcess()


def held() -> SwitchedOn:
    """The groups that are on, as this process last read them, read now the first time."""

    return _THIS_PROCESS.on if _THIS_PROCESS.read else catch_up()


def catch_up() -> SwitchedOn:
    """Read the choice now; what was held stands where it cannot be read."""

    if not apps.ready:
        return EVERY
    # By its label: what routes HQ asks this, beneath every model that names a route.
    choice = apps.get_model("core", "SectionChoice")
    with suppress(DatabaseError):
        hold(frozenset(choice.objects.filter(on=True).values_list("section", flat=True)))
    return _THIS_PROCESS.on


def hold(on: SwitchedOn) -> None:
    """Compose this process by ``on``, as read or as a test says without a read."""

    _THIS_PROCESS.on, _THIS_PROCESS.read = on, True


def _heard() -> None:
    catch_up()


# Another process's switch, heard on the keeper's turn.
HEARD = Duty(("core.SectionChoice",), _heard)
