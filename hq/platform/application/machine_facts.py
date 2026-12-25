"""What the tailnet says of a machine, each fact once."""

from dataclasses import replace
from typing import TYPE_CHECKING, Any

lazy from hq.domains.control_plane.observations.tailscale import TailnetDeviceRecord

from .answers.machine import MachineRecord, PeeringPart, PresencePart
from .card_items import Answer
from .display_words import Code
from .entity_links import EntityLink, entity_link
from .freshness import NOT_READ, last_read
from .hq_self import LABEL as HQ_LABEL
from .labels import Listed, human_bytes, lower_first, say
from .linked import Linked
from .machine_context import labeled_addresses, reached_through
from .moments import expiry_words, moment, when
from .policy_links import PolicyNames, names_said
from .quoted import Quoted
from .routes import reverse
from .tables import Cell, Fact, Said, codes, labeled
from .tailnet import TAILNET_KIND
from .tone import Phrase, Tone
from .ui import counted

if TYPE_CHECKING:
    from collections.abc import Sequence

    from .containers.tally import Tally
    from .machines import Machine
    from .pages import PageAction


def _state(device: PresencePart) -> Said:
    if device["online"] is None:
        return Listed(NOT_READ, last_read(device["observed_at"]))
    if device["online"]:
        return "Connected"
    if (seen := moment(device["last_seen"])) is None:
        return "Not connected"
    return Listed("Not connected, last seen", Cell(moment=seen, form="day"), join="spaced")


def _reached_hq(device: PresencePart) -> Said:
    """When a request last came to HQ from it. Never of the machine HQ runs
    on: its controller reaches HQ without a request, so its last one says
    nothing about whether it is there."""

    arrival = None if device["observer"] else device["reached_hq"]
    return say(t"{when(moment(arrival['last_seen']))}, {Phrase(arrival['how'])}") if arrival else None


def _runs(device: PresencePart) -> Said:
    """Its system, and the release of its client without the build it was cut from."""

    system, version = Quoted(device["os"]), device["client_version"].partition("-")[0]
    if not version:
        return system
    client = Cell(Quoted(f"Tailscale {version}"), title=device["client_version"])
    behind = Cell("(update available)", name=True) if device["update_available"] else None
    itself = device["auto_update"]
    return Listed(
        system, Listed(client, None if itself else behind, join="spaced"), "Updates itself" if itself else None
    )


def _exit_node(device: PresencePart) -> Said:
    """Offered and approved, never one of the two: until the coordination
    server approves a route, the machine goes on offering it and no device receives it."""

    if not device["advertised_routes"]:
        return None
    if not device["offers_exit_node"]:
        return "Not offered"
    return "Offered and approved" if device["exit_node_approved"] else Cell("Offered, not approved", name=True)


def _route(route: str, *, approved: bool) -> Cell:
    said = Cell("approved") if approved else Cell("not approved", name=True)
    return Cell(Code(route), readout=True, parts=Listed(said, join="spaced"))


def _lock(device: PresencePart) -> Said:
    if device["lock_error"]:
        return Answer(Phrase("Not signed", Tone.ATTENTION), (device["lock_error"],))
    return "Signing device" if device["signs_tailnet_lock"] else None


def _reached(record: MachineRecord) -> Said:
    """What reads it, with how each connection stands: several counted, each
    listed whole. One named for this machine is named by its kind, a word."""

    each = tuple(
        replace(reached_through(record, ref), detail=lower_first(record["troubled"].get(ref, "")))
        for ref in record["reached_by"]
    )
    if len(each) > 1:
        return Answer(counted(len(each), "connection"), each=each)
    return replace(Cell.saying(each[0]), readout=not each[0].title) if each else None


def _serves(serves: tuple[EntityLink, ...], hostnames: Sequence[str], listed: int) -> Said:
    """The names it answers for, HQ's page leading where HQ runs here: led to
    where the page lists them in a table, else several counted, each listed whole."""

    if listed:
        return Linked(counted(listed, "name"), "#names")
    hq = (EntityLink(HQ_LABEL, reverse("hq_self")),) if any(link.identity in hostnames for link in serves) else ()
    return Answer(counted(len(serves), "name"), each=hq + serves) if len(serves) > 1 else Listed(*serves, *hq)


def machine_band(
    machine: Machine, record: MachineRecord, serves: tuple[EntityLink, ...], listed: int, containers: Tally
) -> tuple[Fact, ...]:
    """What reaches a machine, what runs on it, and what it answers for;
    ``listed`` is how many names a table of its page holds."""

    roles = tuple(EntityLink(role.label, detail=role.detail) for role in machine.roles)
    named = roles[0].label if len(roles) == 1 else counted(len(roles), "role")
    return (
        Fact("Read through", _reached(record), icon="network"),
        Fact("Containers", containers.said if record["containers"] else None, icon="container"),
        Fact("Serves", _serves(serves, machine.hq_hostnames, listed), icon="globe"),
        Fact("Roles", Answer(named, each=roles) if roles else None, icon="server"),
    )


def peering_facts(peering: PeeringPart) -> tuple[Fact, ...]:
    """How the machine and HQ's stand to each other, as the daemon on HQ's reports it."""

    relay = Code(peering["relay"]) if peering["relay"] else None
    path: dict[str, tuple[str, tuple[Said, ...]]] = {
        "direct": (
            "Direct",
            (Code(peering["direct_endpoint"]), Listed("Fallback relay", relay, join="spaced") if relay else None),
        ),
        "relayed": ("Relayed", (Listed("Through", relay, join="spaced"),)),
    }
    traffic = Listed(f"{human_bytes(peering['rx_bytes'])} in", f"{human_bytes(peering['tx_bytes'])} out")
    shaken = say(t"Completed {when(peering['last_handshake'])}")
    return (
        Fact("Handshake", Listed(shaken, "active" if peering["active"] else None)),
        Fact("Path", *path.get(peering["path"], ("None yet", ()))),
        Fact("Traffic", traffic),
        Fact("Node key", Code(peering["public_key"])),
    )


def tailnet_facts(record: MachineRecord, approve: PageAction | None) -> tuple[Fact, ...]:
    """The machine as its tailnet's device: where it answers, how it stands,
    what it runs and offers, and who the policy lets in at each port."""

    device = record["presence"]
    if device is None:
        return ()
    held: dict[str, Any] = {
        "record": TailnetDeviceRecord(name=device["tailnet_name"], addresses=(device["tailnet_address"],))
    }
    named = record["tailnet_device"] or device["tailnet_name"]
    link = entity_link(TAILNET_KIND, named, **({"label": device["tailnet_name"]} if record["tailnet_device"] else held))
    dns = entity_link(TAILNET_KIND, device["dns_name"], **held) if device["dns_name"] else None
    names = PolicyNames()
    ports = labeled(
        (
            str(port["port"]),
            Listed(port["serves"] or None, names_said(names.of(port["open_to"])) if port["open"] else "Loopback only"),
        )
        for port in device["openings"]
    )
    expires, enabled = moment(device["key_expires"]), device["enabled_routes"] or ()
    unapproved = Answer(Phrase("No", Tone.ATTENTION), ("It cannot connect until you approve it",))
    return (
        Fact(
            "Addresses", labeled((label, Cell(address, readout=True)) for label, address in labeled_addresses(record))
        ),
        Fact("Device", link),
        Fact("MagicDNS", Cell(link=dns, readout=True) if dns else None),
        Fact("State", _state(device)),
        Fact("Last reached HQ", _reached_hq(device)),
        Fact("Node key", expiry_words(expires) if expires else "Does not expire"),
        Fact("Runs", _runs(device)),
        # Each said only when true: a row saying "no" on every machine's page is how a page stops being read.
        Fact("Tailscale SSH", "Enabled" if device["ssh_enabled"] else None),
        Fact("Shields", Answer("Up", ("Blocks all inbound connections",)) if device["blocks_incoming"] else None),
        Fact("Belongs to", "Another tailnet (shared in)" if device["external"] else None),
        Fact("Authorized", unapproved if device["authorized"] is False else None),
        Fact("Tailnet lock", _lock(device)),
        Fact("Exit node", _exit_node(device)),
        Fact(
            "Routes",
            tuple(_route(route, approved=route in enabled) for route in device["advertised_routes"] or ()),
            press=approve if device["unapproved_routes"] else None,
        ),
        Fact("Tags", codes(device["tags"] or ())),
        Fact("Ports", ports),
    )
