from contextlib import AbstractContextManager
from datetime import timedelta
from types import SimpleNamespace
from unittest import mock

from hq.platform.core.testing import declare

from ...decisions import Doing
from ...findings.steps import ByHand, Do, Why
from ...tone import Tone
from . import Ago, Example, Examples, Raised, Says, on, played

DEVICES = "tailscale.device"
LOCK = "host.tailnet_lock"
PHONE_KEY = "tlpub:" + "a1" * 32
SERVER_KEY = "tlpub:" + "b2" * 32
NOBODYS_KEY = "tlpub:" + "c3" * 32


def expiring_in(days: int) -> Ago:
    return Ago(-timedelta(days=days))


def devices(*records: dict, lock: dict | None = None, given=None, raises: tuple[Says, ...] = ()) -> Example:
    readings = {DEVICES: tuple({"online": True, **record} for record in records)}
    if lock is not None:
        readings[LOCK] = ({"record": "lock", **lock},)
    return Example(readings=readings, given=given, raises=raises)


def a_ready_laptop() -> None:
    declare(
        "example-laptop",
        "machine",
        {"name": "example-laptop", "addresses": ["100.64.0.5"]},
        conditions=[{"type": "Ready", "status": True}],
        observed_generation=1,
    )


def logged_in(machine: str):
    """The playbook worker's login to ``machine``, as its newest scan says."""

    def given() -> AbstractContextManager:
        scan = SimpleNamespace(reaches=[{"machine": machine, "profile": "read"}])
        return mock.patch("hq.platform.application.playbook_reach.scan_result", return_value=scan)

    return given


def a_ready_laptop_logged_in() -> AbstractContextManager:
    a_ready_laptop()
    return logged_in("example-laptop")()


def a_declared_container() -> None:
    declare(
        "example-server-web",
        "portainer.container",
        {"connection_ref": "example-portainer", "host": "example-server", "name": "web"},
    )


def signers(*keys: str, enabled: bool = True, raises: tuple[Says, ...] = ()) -> Example:
    """A phone and a server on the tailnet, each holding its lock key, the
    lock trusting ``keys``. The server runs a declared container."""

    return devices(
        {"name": "example-phone", "os": "iOS", "addresses": ["100.64.0.2"], "lock_key": PHONE_KEY},
        {"name": "example-server", "os": "linux", "addresses": ["100.64.0.3"], "lock_key": SERVER_KEY},
        lock={"enabled": enabled, "signers": [{"key": key, "votes": 1} for key in keys]},
        given=a_declared_container,
        raises=raises,
    )


# A device with nothing wrong.
SOUND = devices({"name": "example-host", "client_version": "1.80.0", "key_expires": ""})

EXAMPLES = (
    Examples(
        "tailnet-key-expiring",
        fires=(
            # Inside the window: its day and what to do.
            devices(
                {"name": "example-edge", "addresses": ["100.64.0.7"], "key_expires": expiring_in(30)},
                raises=(on("example-edge", "Leaves the tailnet in 30\xa0days"),),
            ),
            # Close enough to be serious rather than routine.
            devices(
                {"name": "example-edge", "key_expires": expiring_in(3)},
                raises=(Raised(on("example-edge", "Leaves the tailnet in 3\xa0days"), severity=Tone.SERIOUS),),
            ),
            # A device HQ declares has its record's form beside signing in, not Tailscale's console.
            devices(
                {"node_id": "nEDGE", "name": "example-edge", "key_expires": expiring_in(30)},
                given=lambda: declare(
                    "example-edge-tailnet", DEVICES, {"node_id": "nEDGE", "name": "example-edge"}, enabled=True
                ),
                raises=(
                    Raised(
                        on("example-edge", "Leaves the tailnet in 30\xa0days"),
                        steps=(Do("Sign in to Tailscale again on example-edge.", label="Sign in again"),),
                    ),
                ),
            ),
            # Already past: the machine has left.
            devices(
                {"name": "example-edge", "key_expires": expiring_in(-2)},
                raises=(Raised(on("example-edge", "Has left the tailnet"), severity=Tone.SERIOUS),),
            ),
        ),
        quiet=(
            SOUND,
            # Far away.
            devices({"name": "example-edge", "key_expires": expiring_in(120)}),
            # Expiry disabled has no date.
            devices({"name": "example-server", "key_expires": ""}),
        ),
    ),
    Examples(
        "tailnet-device-locked-out",
        fires=(
            # Raised though the device reading leaves it out.
            devices(
                {"name": "example-host"},
                lock={
                    "enabled": True,
                    "locked_out": [{"node_id": "nLOCKED", "dns_name": "example-locked.example.ts.net"}],
                },
                raises=("Locked out of the tailnet",),
            ),
        ),
        quiet=(SOUND, devices({"name": "example-host"}, lock={"enabled": True})),
    ),
    Examples(
        "tailnet-device-unapproved",
        fires=(
            # Waiting for approval, and where to approve it.
            devices(
                {"name": "example-host", "authorized": False, "addresses": ["100.64.0.8"]},
                {"name": "example-other"},
                raises=(on("example-host"),),
            ),
        ),
        quiet=(SOUND,),
    ),
    Examples(
        "tailnet-lock-unsigned",
        fires=(
            # Tailscale's words, and the command that lists keys.
            devices(
                {"name": "example-host", "lock_error": "node key not signed"},
                raises=(on("example-host"),),
            ),
        ),
        quiet=(SOUND,),
    ),
    Examples(
        "tailnet-lock-server-signs",
        fires=(
            # A signing server, and how to remove its key.
            signers(PHONE_KEY, SERVER_KEY, raises=(on("example-server"),)),
        ),
        quiet=(
            # A signing phone.
            signers(PHONE_KEY),
            # A key no device holds is an unknown signer, not a server.
            signers(PHONE_KEY, NOBODYS_KEY),
            # With lock off, nothing signs.
            signers(SERVER_KEY, enabled=False),
        ),
    ),
    Examples(
        "tailnet-client-update",
        fires=(
            # On a machine HQ runs playbooks on, a playbook's to settle.
            devices(
                {"name": "example-host", "update_available": True, "client_version": "1.102.3-t0abc"},
                {"name": "example-laptop", "client_version": "1.102.4-t0def"},
                given=logged_in("example-host"),
                raises=(Raised(on("example-host"), presses=played("tailnet-client-update")),),
            ),
            # A client that did not say whether it updates itself is raised as one that does not.
            devices(
                {"name": "example-host", "os": "linux", "update_available": True, "auto_update": None},
                given=logged_in("example-host"),
                raises=(Raised(on("example-host"), presses=played("tailnet-client-update")),),
            ),
            # A device the tailnet calls by its owner's label is the machine HQ lists under its own name.
            devices(
                {"name": "Someone’s Laptop", "addresses": ["100.64.0.5"], "update_available": True},
                given=a_ready_laptop_logged_in,
                raises=(Raised(on("example-laptop"), presses=played("tailnet-client-update")),),
            ),
            # A workstation HQ has no login to, set not to update itself: no
            # press, and the commands that update it and keep it updated.
            devices(
                {"name": "example-workstation", "os": "linux", "update_available": True, "auto_update": False},
                raises=(
                    Raised(
                        on("example-workstation"),
                        steps=(
                            ByHand("Update Tailscale", "tailscale update", Why.OTHER_MACHINE),
                            ByHand("Update automatically", "tailscale set --auto-update", Why.OTHER_MACHINE),
                        ),
                        asks=Doing.YOURS,
                    ),
                ),
            ),
            # A Windows machine HQ has no login to updates from its own CLI.
            devices(
                {"name": "example-desktop", "os": "windows", "update_available": True},
                raises=(
                    Raised(
                        on("example-desktop"),
                        steps=(ByHand("Update Tailscale", "tailscale update", Why.OTHER_MACHINE),),
                        asks=Doing.YOURS,
                    ),
                ),
            ),
            # A Mac's client is updated by its own app.
            devices(
                {"name": "example-mac", "os": "macOS", "update_available": True},
                raises=(
                    Raised(
                        on("example-mac"),
                        steps=(
                            Do(
                                "Update Tailscale from its menu bar app, or from the App Store.",
                                label="Update Tailscale",
                            ),
                        ),
                        asks=Doing.YOURS,
                    ),
                ),
            ),
            # A phone's client is updated by its app store, which has no
            # command, and no playbook could ever log in to it: no press is
            # offered, and its step is its reader's.
            devices(
                {"name": "example-phone", "os": "iOS", "update_available": True, "client_version": "1.102.3"},
                {"name": "example-host", "os": "linux", "client_version": "1.102.4"},
                raises=(
                    Raised(
                        on("example-phone"),
                        steps=(Do("Update Tailscale from its app store.", label="Update Tailscale"),),
                        asks=Doing.YOURS,
                    ),
                ),
            ),
        ),
        quiet=(
            SOUND,
            # Offered an update on a release another device runs with none offered.
            devices(
                {"name": "example-host", "update_available": True, "client_version": "1.102.4-t0abc"},
                {"name": "example-laptop", "client_version": "1.102.4-t0def"},
            ),
            # A client set to update itself settles its own offer, whether or not HQ could.
            devices(
                {"name": "example-workstation", "os": "linux", "update_available": True, "auto_update": True},
                {"name": "example-host", "os": "linux", "update_available": True, "auto_update": True},
                given=logged_in("example-host"),
            ),
        ),
    ),
    Examples(
        "tailnet-routes-unapproved",
        fires=(
            # Routes offered and not approved, with the approval on the machine's page
            # of a device HQ declares.
            devices(
                {
                    "node_id": "nROUTER",
                    "name": "example-router",
                    "advertised_routes": ["192.0.2.0/24", "198.51.100.0/24"],
                    "enabled_routes": ["198.51.100.0/24"],
                },
                given=lambda: declare(
                    "example-router-tailnet", DEVICES, {"node_id": "nROUTER", "name": "example-router"}, enabled=True
                ),
                raises=(
                    Raised(on("example-router", "Offers 1 unapproved route"), presses=("tailnet.routes.approve",)),
                ),
            ),
            # An exit node not approved cannot be used; HQ approves none for a device it does not declare.
            devices(
                {"name": "example-router", "advertised_routes": ["0.0.0.0/0", "::/0"]},
                raises=(on("example-router", "Offers 2 unapproved routes"),),
            ),
        ),
        quiet=(SOUND,),
    ),
)
