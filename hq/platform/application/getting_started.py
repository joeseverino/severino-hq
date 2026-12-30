"""What a new HQ still needs, in the order it is worth doing.

Derived, never stored: each step is done when HQ can see it is, so there is
nothing to tick off or forget to untick, and an HQ with every step done shows
none. A first project is not a step, since the dashboard's Projects card
already asks for it.
"""

from dataclasses import dataclass

lazy from django.utils.text import slugify

from .labels import prose
from .projection import projected
from .routes import reverse
from .security import Capability, Principal
lazy from . import cadence
lazy from .connections.catalog import connection_added
lazy from .connections.setup import docs_url
lazy from .findings.pocket_id import pocket_id_reading
lazy from .glance import dashboard_machines
lazy from .machines import machine_catalog
lazy from .pocket_id_manager import manager_url, registration
lazy from .security_checks import by_tailnet
lazy from .ui import ended
lazy from .unit_flow import backup_waits


@dataclass(frozen=True, slots=True)
class SetupStep:
    id: str
    label: str
    why: str
    url: str
    done: bool
    # What taking it asks of a person, so nobody is offered one they cannot take.
    needs: Capability = Capability.MANAGE_INFRASTRUCTURE


@projected
def steps(principal: Principal) -> tuple[SetupStep, ...]:
    """Every step ``principal`` may take, done or not; ``remaining`` is what a page shows.
    A step is offered once what it needs exists, and done by the fact the
    figure it leads to counts."""

    machines = bool(machine_catalog())
    manager = registration()
    controlled = cadence.controller_possible()
    found = (
        SetupStep(
            "controller",
            "Start the controller",
            "It reads your machines and services and applies the changes you make in HQ.",
            reverse("control_plane:controller"),
            cadence.controller_standing().known,
        )
        if controlled
        else None,
        SetupStep(
            "connection",
            "Add a connection",
            "It brings your domains, containers and repositories into HQ.",
            reverse("control_plane:connections"),
            connection_added(principal=principal),
        )
        if controlled
        else None,
        SetupStep(
            "machine",
            "Choose a machine for the dashboard",
            "",
            reverse("control_plane:machines"),
            bool(dashboard_machines()),
            needs=Capability.ARRANGE_DASHBOARD,
        )
        if machines
        else None,
        SetupStep(
            "pocket-id-manager",
            "Register HQ's manager client in Pocket ID",
            "Lets HQ manage agent permissions.",
            manager_url(),
            manager.registered,
        )
        if manager and manager.key_id
        else None,
        SetupStep(
            "backup",
            "Set up backups",
            "Encrypted nightly backups.",
            docs_url("Backup.md", "enabling-it"),
            False,
        )
        if backup_waits()
        else None,
        *_pocket_id_steps(),
    )
    return tuple(step for step in found if step is not None and principal.permits(step.needs))


def install_guide() -> str:
    """The page of the install guide this HQ was set up from, by whether a tailnet is its private way in."""

    return docs_url("Install.md" if by_tailnet() else "Install-Without-Tailscale.md")


def remaining(principal: Principal) -> tuple[SetupStep, ...]:
    return tuple(step for step in steps(principal) if not step.done)


def _pocket_id_steps() -> tuple[SetupStep, ...]:
    """A step for each of HQ's clients and policies in Pocket ID with
    something HQ has never read right on it, done once nothing is left; what
    was right before and is wrong now is a finding instead."""

    reading = pocket_id_reading()
    if reading is None or not reading.status.read:
        return ()
    owners = dict.fromkeys(item.owner for item in reading.left)
    url = reverse("control_plane:connections") + "#pocket-id-reading"
    return tuple(
        SetupStep(
            f"pocket-id-{slugify(owner)}",
            f"Set up {owner} in Pocket ID",
            prose(*(ended(item.claim) for item in reading.left if item.owner == owner and not item.drifted)),
            url,
            done=not any(item.owner == owner and not item.drifted for item in reading.left),
        )
        for owner in owners
    )
