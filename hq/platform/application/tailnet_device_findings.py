"""Findings about each machine's own standing on the tailnet.

Facts with no symptom until somebody needs them: a node key that runs out on a
date set months earlier, a route advertised but never approved.
"""

from collections.abc import Callable
from dataclasses import dataclass
from datetime import timedelta
from functools import cmp_to_key
from typing import Any

from django.utils.text import get_text_list

from hq.domains.control_plane.consoles import tailscale_machine
from hq.domains.control_plane.names import normalized_hostname

from .action_links import Press
from .expiry import days_until
from .findings.model import TAILNET_CARD, Finding, FindingEstate, FindingRule
from .findings.steps import ByHand, Do, Plays, Why, Yours
from .images import compare, version
from .moments import Span, moment, when_day
from .projection import projected
from .reading_facts import by_node, stands
from .references import Kind
from .thresholds import Threshold
from .tone import Tone
from .topology_model import TopologyNode
from .ui import counted, ended
lazy from . import playbook_reach
lazy from .infrastructure import enabled_resources
lazy from .tailnet import TAILNET_KIND, Device, devices, policy
lazy from .tailnet_signers import signers
lazy from .topology_estate import machine_nodes, stood_for

# A node key lasts 180 days here, so a warning at 75 would sit in the queue for
# more of the cycle than not, and a queue that is always non-empty is one nobody
# reads. Forty-five days is several unhurried weekends; fourteen is the point at
# which it stops being a plan and starts being a date.
KEY_EXPIRY_ATTENTION_DAYS = Threshold(45, "days")
KEY_EXPIRY_SERIOUS_DAYS = Threshold(14, "days")


@dataclass(frozen=True, slots=True)
class TailnetDevice:
    """What the tailnet says of one device that a rule here reads.

    Judged against now, never as of when it was read: a key's expiry is a
    date, and the rest hold until the next reading says otherwise.
    """

    key_expires: str = ""
    unauthorized: bool = False
    lock_error: str = ""
    update: bool = False
    # Whether its client is set to update itself; None where Tailscale did not say.
    updates_itself: bool | None = None
    # The release it runs, and the newest any device reports, each numeric.
    running: str = ""
    newest: str = ""
    # Its operating system, as Tailscale names it ("linux", "macOS", "iOS").
    os: str = ""
    # Routes it offers that the tailnet has not approved.
    unapproved: tuple[str, ...] = ()
    # It offers itself as an exit node and that is not approved. The swept
    # fact, never a second reading of the route list: what makes a route an
    # exit route is Tailscale's to say, and the sweep already asked.
    exit_unapproved: bool = False
    # The device's page in the Tailscale admin console, where its key and approval are changed.
    console: str = ""


def declared_device(machine: str) -> str:
    """The key of the declaration of the tailnet device ``machine`` is, which
    a command about the device runs on: the tailnet's own name for it is no
    key. "" where HQ manages none."""

    return next(
        (
            resource.key
            for resource in enabled_resources()
            if resource.kind == TAILNET_KIND and stood_for(resource, machine_nodes()) == Kind.MACHINE.of(machine)
        ),
        "",
    )


def _release(reported: str) -> str:
    """The numeric release a client reports, "1.102.3-t0abc" as "1.102.3"."""

    return ".".join(str(part) for part in version(reported))


# Releases by number, so 1.80 and 1.80.0 are one release.
def _released(one: str, other: str) -> int:
    return compare(version(one), version(other))


_BY_RELEASE = cmp_to_key(_released)


def _row(presence: Device, newest: str, settled: frozenset[str]) -> TailnetDevice:
    running = _release(presence.client_version or "") or presence.client_version or ""
    return TailnetDevice(
        key_expires=presence.key_expires,
        unauthorized=presence.authorized is False,
        lock_error=presence.lock_error or "",
        # Tailscale offers an update to a device whose release another
        # device runs with none offered, so that offer is no evidence.
        # A client set to update itself settles its own offer.
        update=presence.update_available is True and running not in settled and presence.auto_update is not True,
        updates_itself=presence.auto_update,
        running=running,
        newest=newest,
        os=presence.os,
        unapproved=presence.unapproved_routes,
        exit_unapproved=presence.offers_exit_node is True and not presence.exit_node_approved,
        console=tailscale_machine(presence.addresses),
    )


@projected
def _device_rows() -> tuple[tuple[str, TailnetDevice], ...]:
    """Each device's row, by the name of the machine it belongs to, read once per projection."""

    present = devices()
    runs = [(presence.client_version or "", presence) for presence in present.values()]
    reported = [client for client, _presence in runs if version(client)]
    newest = _release(max(reported, key=_BY_RELEASE, default=""))
    # Each release a device runs with no update offered for it.
    settled = frozenset(
        _release(client) for client, presence in runs if version(client) and not presence.update_available
    )
    return tuple((name, _row(presence, newest, settled)) for name, presence in present.items())


def _signing_servers() -> tuple[tuple[str, str], ...]:
    """Each server tailnet lock trusts to sign, by its machine's name, with its key."""

    return tuple((signer.machine, signer.key) for signer in signers() if signer.server)


def add(nodes: dict[str, TopologyNode], machine: Callable[[Any], str]) -> None:
    """The node of each machine a device, a device tailnet lock keeps out,
    or a signing server belongs to."""

    # A device tailnet lock filters out is a fact about the tailnet rather than
    # about the device's presence: a locked-out node is left out of the device
    # reading, so asking each device would never find one.
    names = (
        *(name for name, _row in _device_rows()),
        *policy().locked_out,
        *(name for name, _key in _signing_servers()),
    )
    for name in names:
        stands(nodes, machine, "", name)


def _devices(estate: FindingEstate) -> tuple[tuple[TopologyNode, list[TailnetDevice]], ...]:
    return by_node(estate, (("", name, row) for name, row in _device_rows()))


def _each(estate: FindingEstate, says: Callable[[TopologyNode, TailnetDevice], Finding | None]) -> tuple[Finding, ...]:
    """One finding per machine, from the first of its devices ``says`` raises one for."""

    found = []
    for node, rows in _devices(estate):
        finding = next((said for row in rows if (said := says(node, row)) is not None), None)
        if finding is not None:
            found.append(finding)
    return tuple(found)


def _key_expiring(estate: FindingEstate) -> tuple[Finding, ...]:
    """A node key that runs out within the window, or has run out."""

    def says(node: TopologyNode, row: TailnetDevice) -> Finding | None:
        expires = moment(row.key_expires)
        # A device with key expiry disabled has no date, so it is silent here.
        if expires is None or (days := days_until(expires)) > KEY_EXPIRY_ATTENTION_DAYS.value:
            return None
        name = node.label
        return Finding(
            rule="tailnet-key-expiring",
            subject=node.id,
            severity=Tone.SERIOUS if days <= KEY_EXPIRY_SERIOUS_DAYS.value else Tone.ATTENTION,
            claim=f"Leaves the tailnet in {Span(timedelta(days=days))}" if days > 0 else "Has left the tailnet",
            gist=ended(f"{'Key expires' if days > 0 else 'Key expired'} {when_day(expires)}"),
            evidence=(("Key expires" if days > 0 else "Key expired", when_day(expires)),),
            fixes=(
                Do(
                    (
                        f"Sign in to Tailscale again on {name}, or turn off key expiry for it in the Tailscale admin "
                        "console."
                        if days > 0
                        else ended(f"Sign in to Tailscale again on {name}")
                    ),
                    notes=_console(row),
                    label="Sign in again",
                ),
            ),
        )

    return _each(estate, says)


def _console(row: TailnetDevice) -> tuple[str, ...]:
    """Where in the Tailscale admin console the step is done, when the device has an address to find it by."""

    return (row.console,) if row.console else ()


def _sign_key(name: str) -> tuple[ByHand, ...]:
    """Signing takes a tailnet lock key, which only a signing machine holds."""

    return (
        ByHand(
            "List waiting keys",
            "tailscale lock status",
            Why.OTHER_MACHINE,
            notes=(
                ended(f"Then, on a machine that can sign, run tailscale lock sign with the key it lists for {name}"),
            ),
        ),
    )


SIGN_IT = Do("On a machine that can sign, run tailscale lock sign with the machine's key.", label="Sign key")
ONLY_SIGNERS = "Only a machine holding a tailnet lock key can sign."


def _locked_out(estate: FindingEstate) -> tuple[Finding, ...]:
    """A device tailnet lock filters out, whose own status still reads healthy."""

    return tuple(
        Finding(
            rule="tailnet-device-locked-out",
            subject=node.id,
            severity=Tone.SERIOUS,
            claim="Locked out of the tailnet",
            gist="Its own status reads healthy.",
            evidence=(("Device status", "healthy"),),
            fixes=_sign_key(node.label),
        )
        for node, _names in by_node(estate, (("", name, name) for name in policy().locked_out))
    )


def _flagged(
    rule: str,
    severity: Tone,
    claim: str,
    picked: Callable[[TailnetDevice], object],
    said: Callable[[TopologyNode, TailnetDevice], dict[str, Any]],
) -> Callable[[FindingEstate], tuple[Finding, ...]]:
    """A detector raising ``claim`` once per machine whose device ``picked``
    holds, with what ``said`` adds of that device."""

    def found(estate: FindingEstate) -> tuple[Finding, ...]:
        return _each(
            estate,
            lambda node, row: (
                Finding(rule=rule, subject=node.id, severity=severity, claim=claim, **said(node, row))
                if picked(row)
                else None
            ),
        )

    return found


# A device the tailnet has not authorized, which reaches nothing.
_unauthorized = _flagged(
    "tailnet-device-unapproved",
    Tone.SERIOUS,
    "Waiting for tailnet approval",
    lambda row: row.unauthorized,
    lambda _node, row: {
        "fixes": (
            Do(
                "Approve it in the Tailscale admin console, under Machines.",
                notes=_console(row),
                label="Approve device",
            ),
        )
    },
)


# A device carrying a lock error, which nothing under tailnet lock reaches.
_lock_unsigned = _flagged(
    "tailnet-lock-unsigned",
    Tone.SERIOUS,
    "Not signed for tailnet lock",
    lambda row: row.lock_error,
    lambda node, row: {
        "gist": ended(f"Tailscale says: {row.lock_error}"),
        "evidence": (("Tailscale says", row.lock_error),),
        "fixes": _sign_key(node.label),
    },
)


def _server_signs(estate: FindingEstate) -> tuple[Finding, ...]:
    """A server whose key tailnet lock trusts to sign, so whoever takes it
    over can add devices to the tailnet."""

    return tuple(
        Finding(
            rule="tailnet-lock-server-signs",
            subject=node.id,
            severity=Tone.SERIOUS,
            claim="Can sign devices onto the tailnet",
            fixes=tuple(
                ByHand("Remove signing key", f"tailscale lock remove {key}", Why.OTHER_MACHINE) for key in keys
            ),
        )
        for node, keys in by_node(estate, (("", name, key) for name, key in _signing_servers()))
    )


def _update_said(row: TailnetDevice) -> str:
    if not row.running:
        return "Current version not reported."
    if row.newest and compare(version(row.newest), version(row.running)) > 0:
        return ended(f"Runs {row.running}; {row.newest} is out")
    return ended(f"Runs {row.running}")


def _update_steps(row: TailnetDevice) -> tuple[ByHand | Do, ...]:
    """How the device's own kind updates its client
    (https://tailscale.com/docs/features/client/update): the CLI on Linux and
    Windows, the app itself on a Mac, the app store on a phone or a TV; and on
    Linux, the setting that has it update itself."""

    system = row.os.casefold()
    if system in ("linux", "windows"):
        update = ByHand("Update Tailscale", "tailscale update", Why.OTHER_MACHINE)
        if system == "linux" and row.updates_itself is False:
            return (update, ByHand("Update automatically", "tailscale set --auto-update", Why.OTHER_MACHINE))
        return (update,)
    if system == "macos":
        return (Do("Update Tailscale from its menu bar app, or from the App Store.", label="Update Tailscale"),)
    return (Do("Update Tailscale from its app store.", label="Update Tailscale"),)


_UPDATED_BY_HAND = Yours(Do("Update Tailscale on the machine.", label="Update Tailscale"), "HQ has no login there.")


def _client_update(estate: FindingEstate) -> tuple[Finding, ...]:
    """A client left behind, which is how a fleet acquires versions nobody
    chose: a playbook's to settle on a machine HQ runs playbooks on, else its
    operator's, by the way its kind updates."""

    def says(node: TopologyNode, row: TailnetDevice) -> Finding | None:
        if not row.update:
            return None
        reached = playbook_reach.logged_in(normalized_hostname(node.label))
        return Finding(
            rule="tailnet-client-update",
            subject=node.id,
            severity=Tone.ATTENTION,
            claim="Tailscale update available",
            gist=_update_said(row),
            fixes=_update_steps(row),
            remedy=None if reached else _UPDATED_BY_HAND,
        )

    return _each(estate, says)


def _routes_unapproved(estate: FindingEstate) -> tuple[Finding, ...]:
    """Routes a machine offers that the tailnet hands to nobody."""

    def says(node: TopologyNode, row: TailnetDevice) -> Finding | None:
        unapproved = row.unapproved
        if not unapproved:
            return None
        return Finding(
            rule="tailnet-routes-unapproved",
            subject=node.id,
            severity=Tone.ATTENTION,
            claim=f"Offers {counted(len(unapproved), 'unapproved route', 'unapproved routes')}",
            gist=ended(get_text_list(list(unapproved), "and")),
            evidence=(
                ("Not approved", ", ".join(unapproved)),
                *((("Exit node", "not usable until its route is approved"),) if row.exit_unapproved else ()),
            ),
            # The approval the machine's own page offers.
            fixes=(Press("tailnet.routes.approve", declared),)
            if node.url and (declared := declared_device(node.label))
            else (),
        )

    return _each(estate, says)


# The rules this module raises, beside the detectors that decide them.
RULES: tuple[FindingRule, ...] = (
    FindingRule(
        "tailnet-key-expiring",
        "Tailnet key runs out",
        Tone.ATTENTION,
        _key_expiring,
        gathered=True,
        remedy=Yours(
            Do(
                "Sign in to Tailscale again on the machine, or turn off its key expiry in the admin console.",
                label="Sign in again",
            ),
            "HQ cannot sign the machine in.",
        ),
        card=TAILNET_CARD,
        bars={
            Tone.SERIOUS: f"a machine's tailnet key runs out within {KEY_EXPIRY_SERIOUS_DAYS}",
            Tone.ATTENTION: f"a machine's tailnet key runs out within {KEY_EXPIRY_ATTENTION_DAYS}",
        },
        clears=f"the key runs more than {KEY_EXPIRY_ATTENTION_DAYS} out, or key expiry is off",
        tools=("tailscale",),
    ),
    FindingRule(
        "tailnet-device-locked-out",
        "Locked out by tailnet lock",
        Tone.SERIOUS,
        _locked_out,
        gathered=True,
        remedy=Yours(SIGN_IT, ONLY_SIGNERS),
        card=TAILNET_CARD,
        bars={Tone.SERIOUS: "tailnet lock keeps a device off the tailnet"},
        tools=("tailscale",),
    ),
    FindingRule(
        "tailnet-device-unapproved",
        "Waiting for tailnet approval",
        Tone.SERIOUS,
        _unauthorized,
        gathered=True,
        remedy=Yours(
            Do("Approve it in the Tailscale admin console, under Machines.", label="Approve device"),
            "HQ cannot approve a device on the tailnet.",
        ),
        card=TAILNET_CARD,
        bars={Tone.SERIOUS: "a device waits for approval to join the tailnet"},
        tools=("tailscale",),
    ),
    FindingRule(
        "tailnet-lock-unsigned",
        "Not signed for tailnet lock",
        Tone.SERIOUS,
        _lock_unsigned,
        gathered=True,
        remedy=Yours(SIGN_IT, ONLY_SIGNERS),
        card=TAILNET_CARD,
        bars={Tone.SERIOUS: "a device has no tailnet lock signature"},
        tools=("tailscale",),
    ),
    FindingRule(
        "tailnet-lock-server-signs",
        "Server can sign for tailnet lock",
        Tone.SERIOUS,
        _server_signs,
        gathered=True,
        remedy=Yours(
            Do(
                "On another signing device, run tailscale lock remove with the server's key.",
                label="Remove signing key",
            ),
            "Only a signing device changes the keys tailnet lock trusts.",
        ),
        card=TAILNET_CARD,
        bars={Tone.SERIOUS: "tailnet lock trusts a server's key to sign"},
        tools=("tailscale",),
    ),
    FindingRule(
        "tailnet-client-update",
        "Tailnet client update",
        Tone.ATTENTION,
        _client_update,
        gathered=True,
        remedy=Plays(Do("Run tailscale update on the machine, as an administrator.", label="Update Tailscale")),
        card=TAILNET_CARD,
        bars={Tone.ATTENTION: "a newer Tailscale client is out for a device"},
        tools=("tailscale",),
    ),
    FindingRule(
        "tailnet-routes-unapproved",
        "Unapproved routes",
        Tone.ATTENTION,
        _routes_unapproved,
        gathered=True,
        remedy=Yours(
            Do(
                "Approve the routes you want on the machine's page, and stop offering the rest.",
                label="Approve routes",
            ),
            "Only you know which routes to approve.",
        ),
        card=TAILNET_CARD,
        bars={Tone.ATTENTION: "a machine offers routes nobody has approved"},
        tools=("tailscale",),
    ),
)
