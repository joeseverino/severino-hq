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
from .security import Principal
lazy from . import cadence
lazy from .connections.catalog import connection_added
lazy from .findings.controller import pocket_id_reading
lazy from .glance import dashboard_machines
lazy from .machines import machine_catalog
lazy from .page_reads import here
lazy from .pocket_id_manager import registration
lazy from .ui import ended


@dataclass(frozen=True, slots=True)
class SetupStep:
    id: str
    label: str
    why: str
    url: str
    done: bool
    # The same icon its tile on the dashboard carries.
    icon: str = ""


@projected
def steps(principal: Principal) -> tuple[SetupStep, ...]:
    """Every step offered, done or not; ``remaining`` is what a page shows.
    A step is offered once what it needs exists, and done by the fact the
    figure it leads to counts."""

    machines = bool(machine_catalog())
    manager = registration()
    found = (
        SetupStep(
            "controller",
            "Start the controller",
            "It reads your machines and services and applies the changes you make in HQ.",
            reverse("control_plane:controller"),
            cadence.controller_standing().known,
            icon="activity",
        ),
        SetupStep(
            "connection",
            "Add a connection",
            "Cloudflare, Tailscale, Portainer or your proxy: whatever HQ should read.",
            reverse("control_plane:connections"),
            connection_added(principal=principal),
            icon="link",
        ),
        SetupStep(
            "machine",
            "Choose a machine for the dashboard",
            "Its load and containers then show at the top of this page."
            if here(("portainer",))
            else "Its load then shows at the top of this page.",
            reverse("control_plane:machines"),
            bool(dashboard_machines()),
            icon="server",
        )
        if machines
        else None,
        SetupStep(
            "pocket-id-manager",
            "Register HQ's manager client in Pocket ID",
            "HQ then writes its API there: a permission for each command and each agent's grant.",
            reverse("control_plane:connections") + "#pocket-id",
            manager.registered,
            icon="lock",
        )
        if manager and manager.key_id
        else None,
        *_pocket_id_steps(),
    )
    return tuple(step for step in found if step is not None)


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
            icon="lock",
        )
        for owner in owners
    )
