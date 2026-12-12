"""What a new HQ still needs, in the order it is worth doing.

Derived, never stored: each step is done when HQ can see it is, so there is
nothing to tick off or forget to untick, and an HQ with every step done shows
none. A first project is not a step, since the dashboard's Projects card
already asks for it.
"""

from dataclasses import dataclass

from .projection import read_once
from .routes import reverse
from .security import Principal
lazy from . import cadence
lazy from .connections.catalog import connection_added
lazy from .glance import dashboard_machines
lazy from .machines import machine_catalog
lazy from .pocket_id_manager import registration


@dataclass(frozen=True, slots=True)
class SetupStep:
    id: str
    label: str
    why: str
    url: str
    done: bool
    # The same icon its tile on the dashboard carries.
    icon: str = ""


def steps(principal: Principal) -> tuple[SetupStep, ...]:
    """Every step offered, done or not; ``remaining`` is what a page shows.
    A step is offered once what it needs exists, and done by the fact the
    figure it leads to counts."""

    return read_once("getting_started.steps", lambda: _steps(principal))


def remaining(principal: Principal) -> tuple[SetupStep, ...]:
    return tuple(step for step in steps(principal) if not step.done)


def _steps(principal: Principal) -> tuple[SetupStep, ...]:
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
            "Its load and containers then show at the top of this page.",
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
    )
    return tuple(step for step in found if step is not None)
