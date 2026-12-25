"""Whether one machine on the tailnet may reach another, and on which port.

HQ does not evaluate the policy: Tailscale does, during the sweep, and HQ only
checks set membership against its answer, since a second implementation of an
access policy would be believed as much as the real one and wrong unnoticed. So
a verdict is what the policy says, never what Tailscale did, and a question the
sweep cannot answer says so rather than guessing.
"""

import json
import re
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from hq.domains.control_plane.observations.host import TAILNET_LOCK_KIND, HostTailnetLockRecord, LockedOutDevice
from hq.domains.control_plane.observations.tailscale import (
    PolicyAppConnector,
    PolicyDns,
    PolicyGrant,
    PolicyGroup,
    PolicyService,
    PolicySettings,
    PolicySSHRule,
    PolicyTag,
    PolicyTest,
    TailnetDeviceRecord,
    TailnetPolicyRecord,
    TailnetReachRule,
)
from hq.domains.control_plane.provider_adapters.tailscale import TAILNET_KIND, TAILNET_POLICY_KIND
lazy from hq.domains.control_plane.models import ManagedResource
lazy from hq.domains.control_plane.observations.hq import ARRIVAL_KIND

from .arrivals import Arrival
from .checks import Need, Reading
from .moments import span
from .quoted import Quoted
from .tone import Tone
from .ui import ended
lazy from .arrivals import arrivals
lazy from .facts import last_held, records_of, sightings, stored_snapshot, stored_snapshots
lazy from .hq_self import own_machine
lazy from .infrastructure import enabled_resources
lazy from .locate import container_hosts
lazy from .paths import reads_whole
lazy from .tailnet_ports import port_on, port_order

# The settings row naming the tailnet's resolvers, by address.
RESOLVES_THROUGH = "Resolves through"
# The setting row that says whether a new device waits for approval.
NEW_DEVICES = "New devices"
# The setting row that says which nodes may publish to the internet.
FUNNEL = "Funnel"
# The setting row that says whether tailnet lock is on, and the one after it
# naming the devices that can sign.
TAILNET_LOCK = "Tailnet lock"
SIGNING_DEVICES = "Signing devices"


class Device(TailnetDeviceRecord):
    """A tailnet device as it was read, with what HQ's other readings say of it."""

    # Names the policy gives this device's addresses, which is the policy's
    # decision and no property of the device.
    aliases: tuple[str, ...] = ()
    # When it last reached HQ, and how.
    reached_hq: Arrival | None = None
    observed_at: datetime | None = None
    # None while the tailnet has not answered since it was read.
    online: bool | None = False  # type: ignore[assignment]  # a device not read now is neither
    # The controller that took the reading.
    controller_id: str = ""

    @property
    def principals(self) -> frozenset[str]:
        """Every name a rule could admit this device by: owner, tag or alias.

        A policy naming an alias of one of the device's addresses admits the
        machine rather than whoever is signed in on it, so counting only owners
        and tags reports a device the policy plainly admits as refused.
        """

        return frozenset({self.user or "", *(self.tags or ()), *self.aliases} - {""})

    @property
    def selector(self) -> str:
        """What a policy rule names this one device by: an alias the policy
        gives one of its addresses, else its tailnet address."""

        return self.aliases[0] if self.aliases else self.tailnet_address


@dataclass(frozen=True, slots=True, kw_only=True)
class Verdict:
    """One answer, and the reason it is that answer."""

    allowed: bool
    known: bool
    detail: str
    via: tuple[str, ...] = ()
    # The rules that decided it, so the answer shows its own reasoning and an
    # operator can go and change the thing that produced it.
    rules: tuple[TailnetReachRule, ...] = ()
    # False where the port is allowed and bound only to loopback, so reaches nothing.
    reaches: bool = True

    @property
    def label(self) -> str:
        if not self.known:
            return "Cannot say"
        return "Allowed" if self.allowed else "Not allowed"

    @property
    def tone(self) -> Tone:
        if not self.known:
            return Tone.NEUTRAL
        if not self.allowed:
            return Tone.SERIOUS
        return Tone.GOOD if self.reaches else Tone.NEUTRAL


def devices() -> dict[str, Device]:
    """Every device the last sweep described, by its key."""

    # Every reading, from the one query that already fetches them together.
    # The policy names addresses and the device reading names devices; only
    # joined do they say which aliases admit which machine.
    aliases_at: dict[str, list[str]] = {}
    for _snapshot, policy in last_held(TailnetPolicyRecord):
        for alias, address in policy.hosts.items():
            if alias and address:
                aliases_at.setdefault(address, []).append(alias)
    arrived = arrivals()
    found: dict[str, Device] = {}
    stored = stored_snapshot(TAILNET_KIND)
    for held in sightings(TailnetDeviceRecord):
        record = held.record
        if not record.name:
            continue
        aliases = {alias for address in record.addresses for alias in aliases_at.get(address, ())}
        found[record.key] = Device.model_construct(
            **{
                **vars(record),
                "aliases": tuple(sorted(aliases)),
                "reached_hq": arrived.get(record.key),
                "observed_at": held.read_at,
                "online": record.online if held.now else None,
                "controller_id": stored.controller_id if stored else "",
            }
        )
    return found


# What each default route is: everything, in one family, through this device.
_EXIT = {"0.0.0.0/0": "exit node, all IPv4", "::/0": "exit node, all IPv6"}


def route_words(route: str) -> str:
    """A route as a person reads it: a default route as the exit node it makes the device."""

    return f"{route} ({_EXIT[route]})" if route in _EXIT else route


def routes_waiting(declared: ManagedResource) -> Reading:
    """Whether the device ``declared`` keeps settings of offers a route the
    tailnet has not approved, as its last read said: one that offers none is
    known to only while that read stands."""

    device = devices().get(str(declared.spec.get("node_id", "")))
    if device is not None and device.unapproved_routes:
        return Reading.met()
    if device is None or device.advertised_routes is None or not reads_whole((TAILNET_KIND,)):
        return Reading.unavailable()
    return Reading.unmet()


ROUTES_WAITING = Need("routes-waiting", routes_waiting, "The device offers no route that waits for approval")


def observed_addresses() -> dict[str, str]:
    """Every address HQ sees for itself, and what saw it.

    Read from the two sweeps that report where a machine answers: the tailnet
    names every address it hands out, and a container sweep names the host it
    found containers on. Neither is a machine declaration, which is the point,
    these are the addresses nobody needs to type.
    """

    found = {address: "seen on the tailnet" for device in devices().values() for address in device.addresses}
    for address in container_hosts().values():
        found.setdefault(address, "seen when containers were read")
    found.pop("", None)
    return found


def device_at(address: str, known: dict[str, Device] | None = None) -> Device | None:
    """The device answering at an address, where the tailnet knows of one.

    ``known`` lets a caller that already read the inventory hand it in. One
    surface asks three of these questions about the same sweep, and reading it
    once per question is three identical queries for one answer.
    """

    wanted = str(address or "").strip()
    if not wanted:
        return None
    return next(
        (found for found in (known if known is not None else devices()).values() if wanted in found.addresses),
        None,
    )


def observer(known: dict[str, Device] | None = None) -> Device | None:
    """The device whose daemon took the reading: the one HQ runs on."""

    return next(
        (found for found in (known if known is not None else devices()).values() if found.observer),
        None,
    )


def alias_owners(known: dict[str, Device] | None = None) -> dict[str, str]:
    """Each policy alias a device carries, mapped to that device's label.

    A device with an IPv4 and an IPv6 address is usually named twice in the
    policy, once per address; both become the one device a person knows.
    """

    known = devices() if known is None else known
    return {alias: device.label for device in known.values() for alias in device.aliases}


def as_devices(names, owners: dict[str, str]) -> tuple[str, ...]:
    """Policy names, with host aliases replaced by their device, each once."""

    return tuple(dict.fromkeys(owners.get(name, name) for name in names))


def by_device(destinations, owners: dict[str, str]) -> tuple[str, ...]:
    """``alias:port`` destinations, as one ``device: ports`` entry per device."""

    ports_of: dict[str, set[str]] = {}
    for destination in destinations:
        name, _, port = str(destination).rpartition(":")
        # Only a port after the colon makes it one: "autogroup:internet" is a name.
        if not name or not _PORT.fullmatch(port):
            name, port = str(destination), ""
        ports_of.setdefault(owners.get(name, name), set()).add(port)
    return tuple(
        f"{device}: {', '.join(sorted((p for p in ports if p), key=port_order))}" if any(ports) else device
        for device, ports in ports_of.items()
    )


_PORT = re.compile(r"\*|[0-9]+(?:-[0-9]+)?")


def ports() -> tuple[int, ...]:
    """Every port the sweep asked about, so the form offers exactly those."""

    return tuple(sorted({asked.port for device in devices().values() for asked in device.reach or ()}))


def may_reach(source: str, target: str, port: int, known: dict[str, Device] | None = None) -> Verdict:
    """Whether the policy admits ``source`` to ``target`` on ``port``, each a device's key.

    Three answers, not two. "Cannot say" is a real outcome and is kept distinct
    from "not allowed": a device nothing has swept, or a port nobody asked
    about, is a gap in what HQ was told rather than a decision the policy made.
    """

    known = devices() if known is None else known
    who_asks = known.get(source)
    who_answers = known.get(target)
    if who_asks is None or who_answers is None:
        missing = source if who_asks is None else target
        return Verdict(
            allowed=False,
            known=False,
            detail=ended(f"No device in the last read of the tailnet has the ID {missing}"),
        )
    if not who_asks.principals:
        return Verdict(
            allowed=False,
            known=False,
            detail=f"{who_asks.label} has no user or tag, so no rule can match it.",
        )
    reach = who_answers.reaching(port)
    if reach is None:
        return Verdict(
            allowed=False,
            known=False,
            detail=f"Port {port} on {who_answers.label} was not checked.",
        )
    # The sweep stored Tailscale's own answer for each device and port, with
    # groups already flattened to the users in them, so this is set membership.
    matched = tuple(sorted(who_asks.principals & set(reach.who)))
    owners = alias_owners(known)
    if matched:
        held = port_on(target, port)
        where = f", where {held.held}" if held is not None and held.loopback_only() else ""
        return Verdict(
            allowed=True,
            known=True,
            detail=ended(f"Allowed: {', '.join(as_devices(matched, owners))} to {who_answers.label} on {port}" + where),
            via=matched,
            rules=reach.rules,
            reaches=not where,
        )
    return Verdict(
        allowed=False,
        known=True,
        detail=f"No rule allows {', '.join(as_devices(sorted(who_asks.principals), owners))} "
        f"to {who_answers.label} on {port:d}. Allowed: "
        f"{ended(', '.join(as_devices(reach.who, owners)))}",
        rules=reach.rules,
    )


POLICY_KIND = TAILNET_POLICY_KIND


@dataclass(frozen=True, slots=True)
class Policy:
    """The policy as HQ last read it, in the shape a page renders."""

    groups: tuple[PolicyGroup, ...] = ()
    tags: tuple[PolicyTag, ...] = ()
    grants: tuple[PolicyGrant, ...] = ()
    tests: tuple[PolicyTest, ...] = ()
    # Tailscale's settings and DNS; every value None where they were not read.
    settings: PolicySettings = field(default_factory=PolicySettings)
    # Alias -> address, as the policy defines them.
    hosts: dict = field(default_factory=dict)
    dns: PolicyDns = field(default_factory=PolicyDns)
    # The controller's machine's own reading of tailnet lock, which the API
    # the rest is read from does not hold.
    lock: HostTailnetLockRecord | None = None
    services: tuple[PolicyService, ...] = ()
    app_connectors: tuple[PolicyAppConnector, ...] = ()
    ssh_rules: tuple[PolicySSHRule, ...] = ()
    # The grants as the document writes them, every key kept: what a fix
    # quotes back, where ``grants`` holds only what the reading extracted.
    written_grants: tuple[dict, ...] = ()
    # The node attribute targets holding funnel, which Funnel needs; None
    # where the reading does not say.
    funnel: tuple[str, ...] | None = None
    # Access rules in the older ``acls`` form, which a policy may still use
    # instead of grants or beside them.
    acls: tuple[dict, ...] = ()
    # When the policy was read; None for the empty one nothing swept.
    observed_at: datetime | None = None

    @property
    def facts(self) -> tuple[tuple[str, str], ...]:
        """The tailnet's own settings, in the order they matter to an operator.

        Read rather than declared, and phrased as what is true rather than as
        a field name: ``devicesKeyDurationDays: 180`` is a number, and "keys
        last 180 days" is the thing somebody came to find out.
        """

        rows: list[tuple[str, str]] = []
        if self.dns.dns:
            rows.append((RESOLVES_THROUGH, Quoted(", ".join(self.dns.dns))))
        rows.append(("MagicDNS", "On" if self.dns.magicDNS else "Off"))
        if days := self.settings.devicesKeyDurationDays:
            rows.append(("Device keys expire after", span(days)))
        rows.append(
            (
                NEW_DEVICES,
                "Need approval" if self.settings.devicesApprovalOn else "Join without approval",
            )
        )
        rows.append(
            (
                "New users",
                "Need approval" if self.settings.usersApprovalOn else "Join without approval",
            )
        )
        rows.append(
            (
                "Client updates",
                "Automatic" if self.settings.devicesAutoUpdatesOn else "Manual",
            )
        )
        rows.append(
            (
                "Policy edited in",
                "Outside Tailscale" if self.settings.aclsExternallyManagedOn else "Tailscale",
            )
        )
        if self.funnel is not None:
            rows.append(
                (
                    FUNNEL,
                    f"Allowed for {', '.join(self.funnel)}" if self.funnel else "Off: no node has the funnel attribute",
                )
            )
        # Only when the reading exists. A tailnet whose daemon never answered
        # should say nothing here rather than report lock as off, which is a
        # claim about the tailnet rather than about the reading.
        if self.lock:
            rows.append((TAILNET_LOCK, "On" if self.lock.enabled else "Off"))
        return tuple(rows)

    @property
    def locked_out(self) -> tuple[LockedOutDevice, ...]:
        """Devices tailnet lock is currently filtering out of the tailnet."""

        return self.lock.locked_out if self.lock else ()

    @property
    def known(self) -> bool:
        return bool(self.groups or self.tags or self.grants)


def declaration() -> str:
    """The key of the policy declaration, when one has been adopted.

    What turns every rule on the page from something to read into something to
    change: with it, each row can point at the form that edits the document it
    came from.
    """

    # From the read every estate page already shares, in its order.
    return next((resource.key for resource in enabled_resources() if resource.kind == POLICY_KIND), "")


def proposed_grant(source: str, target: str, port: int) -> dict:
    """The grant that would allow a thing the policy currently refuses.

    Offered rather than applied. It is written in the terms the policy already
    uses: a tag where the machine carries one, the owner where it does not,
    because a grant naming a raw address would work once and then be wrong the
    first time an address moved.
    """

    known = devices()
    who = known.get(source)
    what = known.get(target)
    if who is None or what is None:
        return {}
    return {
        "src": [who.tags[0] if who.tags else who.user or ""],
        "dst": [what.tags[0] if what.tags else what.user or ""],
        "ip": [f"tcp:{port}"],
    }


def snapshots() -> dict[str, list]:
    """The tailnet readings, and HQ's record of which devices reached it, by
    kind, from the one read of every stored snapshot: what each machine
    reports, the policy, what lock is filtering out, and when each device
    last reached HQ."""

    stored = stored_snapshots()
    return {kind: list(stored.get(kind, ())) for kind in (TAILNET_KIND, POLICY_KIND, TAILNET_LOCK_KIND, ARRIVAL_KIND)}


def policy() -> Policy:
    """What the tailnet's policy says, or an empty one if nothing swept it,
    with the last lock reading either way."""

    lock = next((record for _snapshot, record in last_held(HostTailnetLockRecord)), None)
    for read_at, held in last_held(TailnetPolicyRecord):
        document = _document(held.document)
        return Policy(
            groups=held.groups,
            tags=held.tags,
            grants=held.grants,
            tests=held.tests,
            acls=tuple(rule for rule in document.get("acls") or () if isinstance(rule, dict)),
            settings=held.settings or PolicySettings(),
            hosts=held.hosts,
            dns=held.dns or PolicyDns(),
            lock=lock,
            services=held.services,
            app_connectors=held.app_connectors,
            ssh_rules=held.ssh_rules,
            written_grants=tuple(grant for grant in document.get("grants") or () if isinstance(grant, dict)),
            funnel=held.funnel,
            observed_at=read_at,
        )
    return Policy(lock=lock)


def _document(document: str) -> dict:
    """The policy document a reading carries, parsed, or {} when it cannot be.

    The parsed lists in a reading are what the controller chose to extract;
    the document is the whole policy, with its ``acls`` rules and every key
    a grant carries.
    """

    try:
        parsed = json.loads(document or "{}")
    except ValueError:
        return {}
    return parsed if isinstance(parsed, dict) else {}


def policy_allowing(document: str, *, source: str, target: str, port: int) -> str:
    """The same policy with one path opened, as given where it already admits the path. A policy test denying the path
    moves with the grant, or Tailscale would refuse the whole document.
    """

    parsed = json.loads(document)
    if not _grant(parsed, source, target, f"tcp:{port}"):
        return document
    asserted = f"{target}:{port}"
    tests = [dict(test) for test in (parsed.get("tests") or ())]
    # A policy carries its own tests, and Tailscale runs them before accepting
    # a policy, refusing the whole document when one fails. A test asserting
    # this source may not reach this target on this port contradicts the grant,
    # so the grant alone would be rejected in full: the assertion moves with it.
    for test in tests:
        if _denies(test, source, asserted):
            _accept(test, asserted)
    parsed["tests"] = tests
    return json.dumps(parsed)


def _grant(parsed: dict[str, Any], source: str, target: str, wanted: str) -> bool:
    """Open ``wanted`` from ``source`` to ``target`` in the policy's grants, on
    the grant between the two when there is one; False where that already carries it."""

    grants = list(parsed.get("grants") or [])
    existing = next(
        (grant for grant in grants if source in (grant.get("src") or ()) and target in (grant.get("dst") or ())),
        None,
    )
    if existing is None:
        parsed["grants"] = [*grants, {"src": [source], "dst": [target], "ip": [wanted]}]
        return True
    ports = list(existing.get("ip") or ())
    if wanted in ports:
        return False
    # Appended rather than inserted: a reviewer reads the diff of the most
    # dangerous document in the estate, and an insertion renumbers every
    # element after it, so one added port would render as several changed lines.
    existing["ip"] = [*ports, wanted]
    parsed["grants"] = grants
    return True


def _denies(test: dict[str, Any], source: str, asserted: str) -> bool:
    """Whether a policy test asserts that ``source`` may not reach ``asserted`` over TCP."""

    return test.get("src") == source and test.get("proto", "tcp") == "tcp" and asserted in (test.get("deny") or ())


def _accept(test: dict[str, Any], asserted: str) -> None:
    """Move ``asserted`` from the test's denials to its acceptances, dropping
    a denial list it leaves empty."""

    denied = list(test["deny"])
    denied.remove(asserted)
    if denied:
        test["deny"] = denied
    else:
        test.pop("deny", None)
    accepted = list(test.get("accept") or ())
    if asserted not in accepted:
        test["accept"] = [*accepted, asserted]


# A fact on the tailnet connection: every port the policy opens on HQ's machine
# admits only named devices, users or tags, never anyone who joins.
HQ_ADMITS_ONLY_NAMED = "hq-admits-only-named"


def _policy_admits_only_named() -> bool:
    """Whether the tailnet policy admits only named principals to HQ's machine.

    False when it cannot say (no machine known to run HQ, no device for it, no
    policy read), so an unknown never silences the finding.
    """

    machine = own_machine()
    device = machine.presence if machine is not None else None
    if device is None or not device.reach:
        return False
    return not any(
        principal == "*" or principal.startswith("autogroup:") for reach in device.reach for principal in reach.who
    )


def posture_facts() -> tuple[tuple[str, str], ...]:
    """Policy settings worth a finding, as topology facts on the tailnet connection.

    Whether the policy admits only named principals to HQ's machine, and each
    weakness: devices joining unapproved, and a granted group or tag that no
    member or device holds.
    """

    found = policy()
    entries: list[tuple[str, str]] = []
    if _policy_admits_only_named():
        entries.append((HQ_ADMITS_ONLY_NAMED, "yes"))
    # Tailnet lock is approval by signature: every peer filters a new node out
    # until a signing key vouches for it, and the coordination server holds
    # none of those keys. Tailscale will not run device approval beside it, so
    # approval read as off under lock asks for something that cannot be on.
    unlocked = not found.lock.enabled if found.lock else reads_whole((TAILNET_LOCK_KIND,))
    if found.settings.devicesApprovalOn is False and unlocked:
        entries.append(("devices-join-unapproved", "Off"))
    rules: tuple[PolicyGrant | PolicySSHRule, ...] = (*found.grants, *found.ssh_rules)
    named = {name for rule in rules for name in (*rule.src, *rule.dst)}
    entries.extend(
        ("empty-group-granted", group.name) for group in found.groups if not group.members and group.name in named
    )
    entries.extend(("tag-granted-to-nobody", tag) for tag in unworn_tags(named))
    return tuple(entries)


def unworn_tags(named) -> tuple[str, ...]:
    """Tags a rule names that no device carries, once devices were read.

    A rule's destination names a tag with its ports (``tag:web:443``); the tag
    is the part before them. Nothing is said while no device was read, or the
    tags of one were not: a tag nobody was seen to wear would look unworn.
    """

    records = records_of(TailnetDeviceRecord)
    if not records or any(record.tags is None for record in records):
        return ()
    worn = {tag for record in records for tag in record.tags or ()}
    tags = {":".join(str(entry).split(":")[:2]) for entry in named if str(entry).startswith("tag:")}
    return tuple(sorted(tags - worn))
