"""Findings about the controller's own work: kinds it stopped sweeping, records it skipped or never saw, and changes it keeps applying without effect."""

import re
from collections.abc import Iterator
from dataclasses import dataclass, replace
from datetime import date

lazy from django.utils.text import get_text_list
lazy from django.utils.timezone import localdate

from hq.domains.control_plane.models import Applied, ManagedResource
from hq.domains.control_plane.observations.host import CONTROLLER_UNIT, SECRETS_UNIT
from hq.domains.control_plane.observations.portainer import CONTAINER_KIND, EnvironmentRecord
from hq.domains.control_plane.provider_adapters.pocket_id import (
    API_RECORD as POCKET_ID_API,
    BUILT_IN_POLICY,
    PocketIDAPIStatus,
    PocketIDClient,
    PocketIDPolicy,
    PocketIDSecret,
)
from hq.domains.control_plane.providers import PROVIDERS, unswept
from hq.platform.core import sign_in_key

from .. import agent_access
from ..absence import NotRead
from ..action_links import READ_NOW_CAPABILITY, Press
from ..cadence import CONTROLLER_REFRESH, sweep_interval
from ..connections.credential_findings import UNREPORTED
from ..connections.rows import FORGET
from ..entity_links import kind_label, node_link, node_name
from ..freshness import LAST_READ, NOT_READ, OUT_OF_DATE, behind, freshness
from ..infrastructure import AUTHORED_KINDS, DRIFT_LABEL, enabled_resources
from ..instances import explained_by
from ..labels import capfirst, field_label, lower_first, plural, prose, say
from ..moments import Span, length, when, when_exact
from ..projection import projected
from ..reading_facts import OnEachConnection, refusals
from ..resource_capabilities import UPDATE_CAPABILITY
from ..tone import Phrase, Tone
from ..topology_model import TopologyNode, TopologyRecord
from ..ui import agreed, counted, ended
from .model import (
    RECONCILE,
    RUNS_DECLARED_UNITS,
    Finding,
    FindingEstate,
    FindingRule,
    Follows,
    Held,
    Joined,
    Level,
    LookInto,
    distinct,
    fact_values,
    matter_key,
    reconcile_remedy,
)
from .steps import ByHand, Do, Fix, Runs, Why, Yours
from .unit import FAILED as UNIT_FAILED, unit_failure
lazy from ..certificates import served
lazy from ..containers.standard import socket_holders
lazy from ..controller import doing_itself
lazy from ..facts import Emptied, emptied_through, records_of
lazy from ..inventory import still_listed
lazy from ..moments import moment
lazy from ..topology_estate import machine_node
lazy from .steps import on_unit


def _many(kind_key: str) -> str:
    """A type of record as a sentence starts with it: "Public DNS records"."""

    provider = PROVIDERS.get(kind_key)
    return provider.many if provider else plural(kind_label(kind_key))


def _when(label: str, at: date | str | None) -> tuple[str, str]:
    """A "last read" or "last seen" fact: how long ago, or never."""

    return (label, "never" if at is None else when(at))


def _skipped_by_a_sweep(estate: FindingEstate) -> tuple[Finding, ...]:
    """Last seen materially earlier than its kind's last read.

    A sweep confirms everything it matches in one pass, so a read and the
    records it found land together. One left behind was not slow, it was skipped,
    and being skipped is invisible in every other surface, because the thing
    keeps whatever it last said about itself.
    """

    found = []
    resources = {resource.key: resource for resource in enabled_resources()}
    records = tuple(estate.records())
    for held in records:
        node = held.record
        key = node.key
        if not _left_behind(estate, node):
            continue
        if (resource := resources.get(key)) is not None and still_listed(resource):
            continue
        newest = estate.latest_by_kind[node.kind_key]
        siblings = sum(
            1 for other in records if other.record.kind_key == node.kind_key and other.record.id in estate.observed
        )
        others = siblings - 1
        kind = (lower_first(kind_label(node.kind_key)), lower_first(_many(node.kind_key)))
        found.append(
            Finding(
                **held.placed,
                gist=say(
                    t"Last seen {when(node.observed_at)}{'; others read ' if others else '; last read '}{when(newest)}."
                ),
                evidence=(
                    _when("Last seen", node.observed_at),
                    _when("Others read" if others else LAST_READ, newest),
                    *((("Others", counted(others, *kind)),) if others else ()),
                ),
                steps=_skipped_remedies(node),
            )
        )
    return tuple(found)


def _left_behind(estate: FindingEstate, node: TopologyRecord) -> bool:
    """Whether a record HQ watches was last seen materially before its kind's last read."""

    return (
        node.managed
        and not node.on_demand
        and behind(estate.observed.get(node.id), estate.latest_by_kind.get(node.kind_key))
    )


# What reads Docker for an environment: Portainer itself for a local one, the
# agent on the machine for an agent environment. Each is found by the label its
# image carries (Portainer's and the agent's Dockerfiles), so the command names
# no container the empty read could not.
_PORTAINER = ("Portainer", "io.portainer.server=true")
_AGENT = ("the Portainer agent", "io.portainer.agent=true")
_AGENT_TYPES = frozenset({"agent", "edge agent"})
# A name Docker gives a container (moby's daemon/names RestrictedNamePattern),
# so one written into the command is one word to the shell.
_CONTAINER_NAME = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9_.-]+")


def _emptied_with(finding: Finding, estate: FindingEstate) -> tuple[str, ...]:
    """The finding of the environment whose empty read missed the container
    ``finding`` is about, by its key: one claim about the environment, never
    one per container."""

    if (thing := estate.things.get((finding.subject, finding.part))) is None:
        return ()
    key = thing.key
    return tuple(
        matter_key(READ_EMPTY, machine_node(emptied.part), environment.name if environment else "")
        for emptied in emptied_through(CONTAINER_KIND, "")
        if any(resource.key == key for resource in emptied.resources)
        for environment in (_environment_on(emptied),)
    )


def _environment_on(emptied: Emptied) -> EnvironmentRecord | None:
    """The Portainer environment the last read filed for ``emptied``'s machine, or none."""

    return next(
        (
            record
            for record in records_of(EnvironmentRecord)
            if record.host == emptied.part and record.connection_ref == emptied.connection_ref
        ),
        None,
    )


def _reader(docker_environment: EnvironmentRecord | None) -> tuple[str, str]:
    """What reads Docker for this environment, and the label that finds its container."""

    if docker_environment is None:
        return "", ""
    if docker_environment.local:
        return _PORTAINER
    return _AGENT if docker_environment.type in _AGENT_TYPES else ("", "")


def _restart(machine: str, environment: EnvironmentRecord | None) -> tuple[ByHand, ...]:
    """Restart the containers that mount Docker's socket on ``machine``, as its declarations
    name it (``socket_holders``), then what reads Docker through it: each
    holder keeps the socket Docker replaced, and the reader its link to it."""

    holders = sorted(name for host, name in socket_holders() if host == machine and _CONTAINER_NAME.fullmatch(name))
    reader, label = _reader(environment)
    commands = [f"docker restart {' '.join(holders)}"] if holders else []
    if reader:
        commands.append(f"docker restart $(docker ps -q --filter label={label})")
    if not commands:
        return ()
    return ByHand.on(
        machine,
        "Restart containers",
        commands[0] if not reader else f"sh -c '{' && '.join(commands)}'",
        Why.CHANNEL,
    )


READ_EMPTY = "environment-read-empty"
# When the sweep itself is the fault, every record of the kind looks missed.
# Saying it once about the kind beats saying it about each.
_OF_ITS_KIND = Follows("kind-never-swept", Joined.ITS_KIND, quiet=True)


def _its_connection(finding: Finding, estate: FindingEstate) -> tuple[str, ...]:
    """The finding that the connection reading the kind or the record
    ``finding`` is about does not answer, by its key: the one the record
    names, else the only one that reads its kind, never one of several."""

    held = estate.things.get((finding.subject, finding.part))
    provider = PROVIDERS.get(held.kind_key if held else finding.scope)
    named = next((each.connection_ref for each in enabled_resources() if held and each.key == held.key), "")
    through = [
        node.id
        for node in estate.nodes()
        if node.kind == "connection"
        and provider is not None
        and node.provider in provider.connection_providers
        and named in ("", node.connection_ref)
    ]
    return (matter_key("connection-not-answering", through[0]),) if len(through) == 1 else ()


def _environment_read_empty(estate: FindingEstate) -> tuple[Finding, ...]:
    """An environment whose containers were listed, answering with none.

    Docker restarting under Portainer leaves whatever mounted its socket
    holding one that no longer answers, and Portainer then lists nothing while
    every container runs on. Restarting what holds the socket brings it back.
    """

    seen = {node.id for node in estate.nodes()}
    records = estate.by_key()
    newest = estate.latest_by_kind.get(CONTAINER_KIND)
    found = []
    for emptied in emptied_through(CONTAINER_KIND, ""):
        machine = emptied.part
        if (subject := machine_node(machine)) not in seen:
            continue
        environment = _environment_on(emptied)
        name = environment.name if environment else ""
        restart = _restart(machine, environment)
        containers = sorted(
            (records[resource.key].record for resource in emptied.resources if resource.key in records),
            key=lambda node: node.label,
        )
        found.append(
            Finding(
                subject=subject,
                # A refresh reads the containers, which is what proves it.
                scope=CONTAINER_KIND,
                part=name,
                claim=(
                    f"Portainer's {name} environment lists no containers"
                    if name and name != machine
                    else "Portainer lists no containers"
                ),
                gist=say(t"Listed {counted(len(containers), 'container')} until {when(emptied.listed_at)}."),
                evidence=(
                    ("Environment", name or machine),
                    *((("Status", environment.status),) if environment and environment.status else ()),
                    ("Listed until", when(emptied.listed_at)),
                    *((_when(LAST_READ, newest),) if newest else ()),
                    *(("Not listed", node_link(node)) for node in containers),
                ),
                steps=(Press(READ_NOW_CAPABILITY), *restart),
            )
        )
    return tuple(found)


def _skipped_remedies(node: TopologyRecord) -> tuple[Press, ...]:
    """What to do about a record the last read missed, as the actions that do it.

    A record missing from a sweep is gone: HQ can create it again from its
    config. A container is either one that runs now and then, or one that is
    gone, and HQ cannot create a container; nor a record whose declaration
    only says what HQ watches. Removing the record destroys, so it is never
    a press here.
    """

    if node.kind_key == CONTAINER_KIND:
        return (Press(UPDATE_CAPABILITY, node.key, intent="Mark as occasional"),)
    provider = PROVIDERS.get(node.kind_key)
    if provider is not None and provider.declaration_only:
        return ()
    return tuple(replace(remedy, intent="Recreate it") for remedy in reconcile_remedy(node))


def _kind_never_swept(estate: FindingEstate) -> tuple[Finding, ...]:
    """A whole kind that nothing has observed lately, which the sibling
    comparison above cannot see: a kind with one record has nothing to be
    behind, and one where every record is equally stale looks consistent.
    """

    found = []
    # Deliberately blunt, an absolute clock against the interval HQ itself
    # declares, since that is the only thing left to compare against. Out of
    # date is ``freshness``'s word, so a page and this claim cannot disagree.
    for kind_key, newest in sorted(estate.latest_by_kind.items()):
        if not freshness(kind_key, newest).stale or unswept(kind_key):
            continue
        # Staleness is a statement about declarations, and a kind HQ declares
        # nothing of has none to be stale. An inventory also carries rows
        # written on their own schedule by something that is not the sweep;
        # against the sweep interval those are overdue on every read.
        if kind_key not in estate.declared_kinds:
            continue
        found.append(
            Finding(
                scope=kind_key,
                claim=say(t"{Phrase(_many(kind_key))} have not been read for {length(newest)}"),
                evidence=(
                    _when(LAST_READ, newest),
                    ("Read every", Span(sweep_interval())),
                ),
            )
        )
    # A kind with no observation at all has no newest to be behind, so the loop
    # above cannot see it. It is claimed once about the kind rather than once
    # per record, which would bury the queue in copies of one claim.
    for kind_key in sorted(estate.declared_kinds - set(estate.latest_by_kind)):
        if unswept(kind_key):
            continue
        found.append(
            Finding(
                scope=kind_key,
                claim=f"{_many(kind_key)} have never been read",
                evidence=(
                    _when(LAST_READ, None),
                    ("In HQ", str(estate.declared_counts.get(kind_key, 0))),
                    ("Read every", Span(sweep_interval())),
                ),
            )
        )
    return tuple(found)


def _controller_sweep_stale(estate: FindingEstate) -> tuple[Finding, ...]:
    """Several stale kinds sharing one controller are one upstream failure.

    Kind-level findings stay useful evidence for machines. An operator should
    not have to correlate them by timestamp and provider, though: topology
    already says which controller carries the connections that enable each
    kind. When at least two stale kinds converge there, HQ can name the cause,
    trace its impact, and offer the controller's existing safe read actions.
    """

    stale_kinds = {finding.scope for finding in _kind_never_swept(estate) if finding.scope}
    grouped: dict[str, set[str]] = {}
    for kind in stale_kinds:
        for controller in estate.controllers_by_kind.get(kind, frozenset()):
            grouped.setdefault(controller, set()).add(kind)
    by_id = {node.id: node for node in estate.nodes()}
    return tuple(
        _controller_stopped(estate, by_id[controller].label, controller, kinds)
        for controller, kinds in sorted(grouped.items())
        if len(kinds) >= 2 and controller in by_id
    )


def _controller_stopped(estate: FindingEstate, machine: str, controller: str, kinds: set[str]) -> Finding:
    """One card for a controller that has stopped reading several types of record."""

    last = max((estate.latest_by_kind[kind] for kind in kinds if kind in estate.latest_by_kind), default=None)
    read = get_text_list(sorted(_many(kind) for kind in kinds), "and")
    return Finding(
        subject=controller,
        gist=say(t"{Phrase(read)} last read {when(last)}.") if last else ended(f"{read} never read"),
        evidence=(
            ("Not read", ", ".join(sorted(_many(kind) for kind in kinds))),
            *((_when(LAST_READ, last),) if last else ()),
        ),
        affected_scopes=tuple(sorted(kinds)),
        look_into=_controller(machine),
    )


def _controller(machine: str) -> LookInto:
    """The controller's unit on its machine, which a playbook that investigates its finding reads."""

    return LookInto(machine=machine, service_unit=CONTROLLER_UNIT)


def _keep_live(node: TopologyRecord) -> Press:
    return Press("infrastructure.resource.accept_observed", node.key)


def drift_evidence(node: TopologyRecord) -> tuple[tuple[str, str], ...]:
    """When the drift was first seen, and what happened near then, from the
    facts the topology carries (``topology_facts.drifts``)."""

    since = fact_values(node, "drift-since")
    if not since:
        return ()

    first = moment(since[0])
    near = fact_values(node, "drift-near")
    return (
        ("Changed", when(first) if first else since[0]),
        *(("What else happened around then", item) for item in near),
        *(
            (("What else happened around then", "Nothing else was recorded in the six hours before or after."),)
            if not near
            else ()
        ),
    )


def _faults(estate: FindingEstate, otherwise: tuple[str, str]) -> Iterator[tuple[Held, str, str]]:
    """Each record HQ manages whose own condition says it is wrong, with what
    it says as a claim and a reason (``_fault_said``). Only a fault is drawn
    serious; a reading out of date, a change on its way and a deploy held for
    a reviewer say none, so their words never title a finding."""

    for held in estate.by_key().values():
        if held.record.managed and held.record.status == Tone.SERIOUS:
            yield held, *_fault_said(held.record, otherwise)


_REPORTS_ERROR = Level(Tone.SERIOUS, "the service reports an error")
# A failed unit's record is as urgent as its failure is (``unit_failure``).
_RUN_FAILED = Level(Tone.ATTENTION, "a job that runs again by itself reports its last run failed")


def _fault_level(estate: FindingEstate, node: TopologyRecord) -> Level:
    failed = unit_failure(estate, node)
    return _RUN_FAILED if failed is not None and failed.own_severity != Tone.SERIOUS else _REPORTS_ERROR


def _failed_unit(finding: Finding, estate: FindingEstate) -> tuple[str, ...]:
    """The finding of the failed unit whose record ``finding`` is about, by its key."""

    thing = estate.things.get((finding.subject, finding.part))
    failed = unit_failure(estate, thing) if thing is not None else None
    return (matter_key(UNIT_FAILED, failed.subject, failed.part),) if failed is not None else ()


# A fault the record's way explains is that way's finding's to say, while it raises one.
_OF_ITS_RENEWAL = Follows("certificate-renewal", explained_by, quiet=True)


def _fault_said(node: TopologyRecord, otherwise: tuple[str, str]) -> tuple[str, str]:
    """What the resource itself says is wrong, as a claim as far as its first
    sentence and what it says after that; a resource that says nothing, or
    too much for a claim, gets ``otherwise``'s claim, and one that says no more
    than its claim gets ``otherwise``'s reason."""

    said = node.detail.strip()
    if not said:
        return otherwise
    first, *rest = re.split(r"(?<=[.!?])\s", said, maxsplit=1)
    first = first.rstrip(".")
    # "what failed: the detail" is headed by what failed. "name: what is wrong
    # with it" is one statement, and its name alone would say nothing.
    lead, colon, after = first.partition(": ")
    if colon and " " in lead:
        first, rest = lead, [ended(after), *rest]
    if len(first) > 110:
        return otherwise[0], said
    return first, prose(*rest) or otherwise[1]


def _fault_remedies(node: TopologyRecord) -> tuple[Press, ...]:
    """Drift has two honest answers, and reconciling alone is the destructive one.

    Something changed the live record outside HQ. Reconciling pushes HQ's copy
    over it; keeping it copies the change into HQ. Which is right is the
    operator's call, so both are offered, the one that loses nothing first.
    """

    if _reports_itself(node):
        return ()
    restore = reconcile_remedy(node)
    if node.status_label != DRIFT_LABEL:
        return restore
    return (_keep_live(node), *restore)


def _reports_itself(node: TopologyRecord) -> bool:
    """Whether what is wrong is the thing's own report (``ProviderSpec.reported_fields``):
    no config of HQ's differs from it, and applying, keeping or restoring
    changes nothing about it."""

    provider = PROVIDERS.get(node.kind_key)
    return bool(provider and provider.reported_fields)


# What fixes a fault a resource reports, in words.
_FIX_THE_ERROR = Do("Open it, fix the error, then apply again.", label="Fix and apply")


def _fixed_where_reported(node: TopologyRecord) -> Yours | None:
    """How a fault that is the resource's own report is settled: where it reports it."""

    return Yours(_FIX_THE_ERROR, f"HQ cannot fix what {node_name(node)} reports.") if _reports_itself(node) else None


def _reporting_a_fault(estate: FindingEstate) -> tuple[Finding, ...]:
    """A resource whose own condition says it is wrong, now.

    `reconciled-but-still-wrong` covers the case where a reconcile has already
    been tried against this exact declaration. This is the rest: a fault the
    resource is reporting while a change is still outstanding, or one that is
    its own report, which no config of HQ's differs from, once HQ's own
    automatic work on it has ended (``controller.doing_itself``).
    """

    faults = [
        (held, claim, explanation)
        for held, claim, explanation in _faults(estate, ("Reports an error", ""))
        if held.record.applied is not Applied.CHECKED or _reports_itself(held.record)
    ]
    reports = {held.record.key for held, *_ in faults if _reports_itself(held.record)}
    doing = doing_itself(ManagedResource.objects.filter(key__in=reports)) if reports else frozenset()
    return tuple(
        Finding(
            **held.placed,
            claim=claim,
            crossed=_fault_level(estate, node),
            gist=explanation,
            evidence=drift_evidence(node),
            steps=_fault_remedies(node),
            remedy=_fixed_where_reported(node),
        )
        for held, claim, explanation in faults
        if (node := held.record).key not in doing
    )


def _editable(node: TopologyRecord) -> bool:
    """Whether a person writes the record's config, where HQ does not write it from its own settings."""

    return node.kind_key in AUTHORED_KINDS


def _to_edit(_finding: Finding, node: TopologyRecord | None) -> str:
    return node.key if node and _editable(node) else ""


def _reconciled_but_still_wrong(estate: FindingEstate) -> tuple[Finding, ...]:
    """Converged on paper, disagreeing in practice.

    Its last change is applied, so everything that asks "has anything changed?"
    answers no and nothing is queued, while the status says otherwise. That
    combination means the reconcile already ran against this exact declaration
    and the world still disagrees, so running it again will not help. This is
    the one shape where the declaration itself is the suspect.
    """

    return tuple(
        Finding(
            **held.placed,
            claim=claim,
            gist=explanation,
            evidence=drift_evidence(node),
            # Applying again is the one thing already known not to work, so its
            # declaration is changed. Where the live record was, the choice is
            # which side to keep.
            steps=(_keep_live(node), Press(UPDATE_CAPABILITY, node.key))
            if node.status_label == DRIFT_LABEL and _editable(node)
            else (),
        )
        for held, claim, explanation in _faults(estate, ("Still differs after HQ applied it", ""))
        if (node := held.record).applied is Applied.CHECKED and not _reports_itself(node)
    )


def _never_observed(estate: FindingEstate) -> tuple[Finding, ...]:
    """Declared, governed by something that could look, and never looked at.

    Gated twice on purpose. An inbound ``governs`` edge, because a resource
    nothing governs is uncovered rather than skipped: a different finding with
    a different answer. And an observed sibling, because without one the whole
    kind is unreached and that belongs to ``kind-never-swept``, said once.
    """

    return tuple(
        Finding(
            **held.placed,
            gist=say(t"Others of its kind read {when(estate.latest_by_kind[node.kind_key])}."),
            evidence=(_when("Last seen", None), _when("Others read", estate.latest_by_kind[node.kind_key])),
        )
        for held in estate.records()
        if (node := held.record).managed
        and not node.observed_at
        and not unswept(node.kind_key)
        and held.node.id in estate.governed
        # The kind has been read, so the sweep can see it and missed this
        # one. Without that, the gap is the kind's, and saying it per record
        # buries the one claim worth reading.
        and node.kind_key in estate.latest_by_kind
    )


def _unchecked(estate: FindingEstate) -> tuple[Finding, ...]:
    """A record whose kind HQ reads that reports no state of its own, or whose
    last reading is out of date, so HQ can vouch for it neither way. One the sweep missed, never found, read without
    the settings HQ set, or whose kind or connection was not read is those rules' to say,
    which this follows from."""

    return tuple(
        Finding(
            **held.placed,
            gist=(say(t"{LAST_READ} {when(node.observed_at)}.") if node.observed_at else "Never read.")
            if node.status_label != NotRead.HEAD
            else "Its reading reports no state of its own.",
            evidence=(_when(LAST_READ, node.observed_at or None),),
        )
        for held in estate.records()
        if (node := held.record).managed and (node.status_label in (NotRead.HEAD, OUT_OF_DATE) or _lapsed(node))
    )


def _lapsed(node: TopologyRecord) -> bool:
    """Whether a record is not read and its last reading is out of date: a
    try that failed since one still current leaves that one to judge by."""

    return node.status_label == NOT_READ and freshness(node.kind_key, moment(node.observed_at)).stale


def _weakly_verified(estate: FindingEstate) -> tuple[Finding, ...]:
    """Observed, and still asserting things the observation never confirmed.

    Drift is judged only across fields both sides carry, so a field the reading
    omits is not agreed: it is unjudged. A record can therefore be confirmed,
    read healthy, and be asserting a control nothing has ever checked. An
    unverified control is not a control, and staleness alone does not say so.
    """

    return tuple(
        Finding(
            **held.placed,
            claim=f"HQ could not confirm {counted(len(node.unconfirmed_fields), 'setting')}",
            gist=ended(f"Could not check {_settings(node)}"),
            evidence=(
                ("Could not check", _settings(node)),
                _when(LAST_READ, node.observed_at),
            ),
        )
        for held in estate.records()
        if (node := held.record).managed and node.unconfirmed_fields
    )


def _not_saved(estate: FindingEstate) -> tuple[Finding, ...]:
    """A fact the controller writes from a certificate onto a 1Password item
    (its fingerprint and files) that its last pass did not write, in the
    step's own words."""

    records = estate.by_key()
    return distinct(
        Finding(
            **held.placed,
            claim=f"Not saved to {fact.target}",
            gist=ended(fact.detail),
            evidence=(("Item", fact.target),),
        )
        for resource in enabled_resources()
        if (held := records.get(resource.key)) is not None and (certificate := served(resource))
        for fact in certificate.published_facts
        if fact.detail
    )


def _settings(node: TopologyRecord) -> str:
    """The settings HQ could not check, by the titles their form gives them."""

    provider = PROVIDERS.get(node.kind_key)
    fields = provider.spec_type.model_fields if provider else {}
    return ", ".join(
        lower_first(field_label(name, fields[name].title if name in fields else None))
        for name in node.unconfirmed_fields
    )


def lost_with(finding: Finding, estate: FindingEstate) -> tuple[str, ...]:
    """The findings that say the connection ``finding`` is about is no longer
    reported, by their keys: its own, or its controller's, which reports none."""

    held = estate.things.get((finding.subject, ""))
    if held is None or not fact_values(held, UNREPORTED):
        return ()
    carriers = (edge.source for edge in estate.topology.edges if edge.kind == "carries" and edge.target == held.id)
    return tuple(matter_key(LOST, node_id) for node_id in (held.id, *carriers))


LOST = "connections-lost"


def _connections_lost(estate: FindingEstate) -> tuple[Finding, ...]:
    """Each connection a controller reported and now leaves out, and a controller that reports none at all.

    A vault item deleted by mistake leaves its connection out of the report, and
    a machine whose runtime directory was cleared reports the empty set a new
    host would. HQ keeps each row, marked, so it is the one place that still
    knows there were connections; a host that never had one raises nothing. A
    person who removed one on purpose has HQ forget it.
    """

    by_id = {node.id: node for node in estate.nodes()}
    held: dict[str, list[TopologyNode]] = {}
    for edge in estate.topology.edges:
        connection = by_id.get(edge.target)
        if edge.kind == "carries" and edge.source in by_id and connection is not None:
            held.setdefault(edge.source, []).append(connection)
    found: list[Finding] = []
    for controller_id, connections in sorted(held.items()):
        node = by_id[controller_id]
        lost = sorted((each for each in connections if fact_values(each, UNREPORTED)), key=lambda each: each.label)
        whole = len(lost) == len(connections)
        for subject, about in ((node.id, lost),) if whole and lost else ((each.id, [each]) for each in lost):
            since = when(min(fact_values(each, UNREPORTED)[0] for each in about))
            found.append(
                Finding(
                    subject=subject,
                    claim="The controller reports no connections" if whole else "The controller no longer reports it",
                    gist=say(t"None since {since}.") if whole else say(t"Not reported since {since}."),
                    evidence=(
                        *(("Last reported", node_link(each)) for each in about),
                        ("None since" if whole else "Not reported since", since),
                    ),
                    # The refresh job reports them, which no read of HQ's starts.
                    steps=(
                        *_refresh_steps(node.label),
                        *(
                            Press(FORGET, each.connection_ref, intent=f"Forget {each.label}" if len(about) > 1 else "")
                            for each in about
                        ),
                    ),
                    look_into=LookInto(machine=node.label, service_unit=SECRETS_UNIT),
                )
            )
    return tuple(found)


def _refresh_steps(machine: str) -> tuple[Fix, ...]:
    """How the owner runs the refresh job again on its machine."""

    unit = SECRETS_UNIT
    return on_unit("infrastructure.resource.start", unit, machine, intent="Run refresh job")


def _report_refused(estate: FindingEstate) -> tuple[Finding, ...]:
    """A call of the controller's that the bridge refuses, until one is accepted.

    A refusal runs nothing of what it carried, so nothing else changes: its
    readings only age, and every surface reads them as a quiet estate. The
    refusal says where the call departs from the contract, never what it held.
    """

    return tuple(
        Finding(
            subject=node.id,
            part=refusal.action,
            claim=f"HQ refuses the controller's {refusal.action} report",
            gist=ended(refusal.detail),
            evidence=(
                ("Report", refusal.action),
                ("Reason", refusal.detail),
                ("Last refused", when(refusal.refused_at)),
            ),
            look_into=_controller(node.label),
        )
        for node, held in refusals(estate)
        for refusal in held
    )


def _controller_machines(estate: FindingEstate) -> dict[str, str]:
    """The machine whose controller holds each connection, by connection id."""

    by_id = {node.id: node for node in estate.nodes()}
    return {
        edge.target: by_id[edge.source].label
        for edge in estate.topology.edges
        if edge.kind == "carries" and edge.source in by_id
    }


# A connection HQ can open and cannot use: it passes every probe while the work
# sent through it refuses, every pass, for as long as nobody reads a log.
_WORK_THAT_KEEPS_FAILING = OnEachConnection(
    "work-unfinished",
    "Keeps failing",
    gist=lambda unfinished: ended(get_text_list(list(unfinished), "and")),
    look_into=lambda estate, node: _controller(_controller_machines(estate).get(node.id, "")),
)


# HQ's two clients and the claim-mapping policies in Pocket ID, as the
# pocket_id.api reconcile last read them, held to what HQ needs of each.

POCKET_ID_SIGN_IN = "HQ's sign-in client"
POCKET_ID_MANAGER = "HQ's manager client"
POCKET_ID_DEFAULT_POLICY = "Pocket ID's default claim-mapping policy"


@dataclass(frozen=True, slots=True)
class PocketIDLeft:
    """One thing left to set in Pocket ID: whose it is, what is wrong, the
    steps that set it, and whether HQ read it right before."""

    owner: str
    claim: str
    steps: tuple[Do, ...]
    drifted: bool


def public_key_step(public_key: str) -> Do:
    """The step that pins one of HQ's public keys on its client's federated credential."""

    return Do(
        "On the client's Credentials tab, under Advanced, choose Public keys, paste this Public key, press Add "
        "public key, and save with Replay protection on.",
        value=public_key,
        label="Public key",
    )


def _pocket_id_keys(client: PocketIDClient, owner: str, key_id: str, public_key: str) -> Iterator[PocketIDLeft]:
    # A key HQ does not know (a sign-in key no file or TPM holds here) is
    # judged by the credential pinning one key alone.
    other = [key for key in client.keys if key != key_id] if key_id else client.keys[1:]
    absent = bool(key_id) and key_id not in client.keys
    if not (other or client.addresses or absent):
        return
    held = client.held_keys == (key_id,) if key_id else bool(client.held_keys)
    # HQ's key goes on before another comes off: Pocket ID checks an
    # assertion against the first credential whose issuer matches.
    steps = [
        *((public_key_step(public_key),) if absent else ()),
        *(
            Do(
                "On the client's Credentials tab, under Advanced, remove this key and save.",
                value=key,
                label="Remove key",
            )
            for key in other
        ),
        *(
            Do(
                "On the client's Credentials tab, under Advanced, remove the credential that names this key set, and save.",
                value=address,
                label="Remove key set",
            )
            for address in client.addresses
        ),
    ]
    claim = "Pocket ID takes a key HQ does not sign with" if other or client.addresses else "Pocket ID lacks HQ's key"
    yield PocketIDLeft(owner, f"{claim}, where it took HQ's key alone before" if held else claim, tuple(steps), held)


def _pocket_id_replay(client: PocketIDClient, owner: str) -> Iterator[PocketIDLeft]:
    if client.replay or not (client.keys or client.addresses):
        return
    claim = "Replay protection is off"
    yield PocketIDLeft(
        owner,
        f"{claim}, where it was on before" if client.held_replay else claim,
        (
            Do(
                "On the client's Credentials tab, under Advanced, turn Replay protection on and "
                "save. Pocket ID then takes each assertion once.",
                label="Turn on Replay protection",
            ),
        ),
        client.held_replay,
    )


def _delete_secret(secret: PocketIDSecret) -> Iterator[Do]:
    # Pocket ID's Client secrets list shows each secret's first characters and
    # the day it was made; one carried over from before it kept the first
    # characters shows the day alone.
    if secret.prefix:
        yield Do(
            "On the client's Credentials tab, under Client secrets, delete the secret that starts with this.",
            value=secret.prefix,
            label="Delete secret",
        )
    elif (created := moment(secret.created)) is not None:
        yield Do(
            "On the client's Credentials tab, under Client secrets, delete the secret created on this day.",
            value=when_exact(localdate(created)),
            label="Delete secret",
        )


def _pocket_id_secrets(client: PocketIDClient, owner: str) -> Iterator[PocketIDLeft]:
    if not client.secrets:
        return
    claim = capfirst(f"{agreed(len(client.secrets), 'holds a secret', 'holds secrets')} HQ does not use")
    yield PocketIDLeft(
        owner,
        f"{claim}, where it held none before" if client.held_alone else claim,
        tuple(step for secret in client.secrets for step in _delete_secret(secret)),
        client.held_alone,
    )


def _pocket_id_claims(policy: PocketIDPolicy, owner: str) -> Iterator[PocketIDLeft]:
    if not policy.missing:
        return
    claim = "Agents' access tokens lack the claims their role is read from"
    built_in = policy.name == BUILT_IN_POLICY
    steps = (
        Do(
            "In Pocket ID, under Administration, Configuration, Features, turn on Claim mappings.",
            label="Claim mappings",
        ),
        Do(
            "Under Administration, Claim mappings, duplicate the Built-in Policy."
            if built_in
            else "Under Administration, Claim mappings, open this policy.",
            value="" if built_in else policy.name,
            label="Open policy",
        ),
        Do(
            "Turn on Access token in each of these mappings, keeping its scope and source, and save.",
            value=" ".join(policy.missing),
            label="Access token",
        ),
        *((Do("Make the copy default.", label="Make default"),) if built_in else ()),
    )
    yield PocketIDLeft(owner, f"{claim}, which they carried before" if policy.held else claim, steps, policy.held)


def pocket_id_roles(status: PocketIDAPIStatus) -> tuple[tuple[str, PocketIDClient], ...]:
    """HQ's two clients in Pocket ID, each by its role."""

    return ((POCKET_ID_SIGN_IN, status.sign_in_client), (POCKET_ID_MANAGER, status.manager_client))


def pocket_id_left(status: PocketIDAPIStatus, sign_in: sign_in_key.Standing) -> tuple[PocketIDLeft, ...]:
    """Everything left to set in Pocket ID, by its owner: HQ's sign-in client
    (held to ``sign_in``, the key HQ signs in with now), its manager client,
    the default policy, then each agent's own policy."""

    if not status.read:
        return ()
    found: list[PocketIDLeft] = []
    keys = {
        POCKET_ID_SIGN_IN: (sign_in.key_id, sign_in.public_key),
        POCKET_ID_MANAGER: (status.key_id, status.public_key),
    }
    for owner, client in pocket_id_roles(status):
        key_id, public_key = keys[owner]
        if client.found:
            found += [
                *_pocket_id_keys(client, owner, key_id, public_key),
                *_pocket_id_replay(client, owner),
                *_pocket_id_secrets(client, owner),
            ]
    found += _pocket_id_claims(status.policy, POCKET_ID_DEFAULT_POLICY)
    for agent in status.agents:
        found += _pocket_id_claims(agent.policy, f"{agent.client}'s claim-mapping policy")
    return tuple(found)


@dataclass(frozen=True, slots=True)
class PocketIDReading:
    """HQ's API record in Pocket ID, what its last apply read, and what is left."""

    resource: ManagedResource
    status: PocketIDAPIStatus
    left: tuple[PocketIDLeft, ...]


@projected
def pocket_id_reading() -> PocketIDReading | None:
    """What HQ last read of Pocket ID, judged against the key HQ signs in with
    (``sign_in_key.standing``); None before HQ declares its API there. Read
    once a request."""

    resource = agent_access.declared()
    if resource is None:
        return None
    status = agent_access.applied(resource)
    return PocketIDReading(resource, status, pocket_id_left(status, sign_in_key.standing()))


def _pocket_id_drifted(estate: FindingEstate) -> tuple[Finding, ...]:
    """Each thing HQ read right in Pocket ID before and reads wrong now."""

    reading = pocket_id_reading()
    held = estate.by_key().get(POCKET_ID_API)
    if reading is None or held is None:
        return ()
    return tuple(
        Finding(
            subject=held.placed["subject"],
            # Each thing left is an item of its own in the queue, which keys
            # an item by its rule, subject and part.
            part=f"{item.owner}: {item.claim}",
            claim=item.claim,
            part_label=item.owner,
            steps=item.steps,
        )
        for item in reading.left
        if item.drifted
    )


# The rules this module raises, beside the detectors that decide them.
RULES: tuple[FindingRule, ...] = (
    FindingRule(
        "report-refused",
        "Controller report refused",
        (Level(Tone.SERIOUS, "HQ refuses the controller's report, so nothing new is read"),),
        _report_refused,
        gathered=True,
        remedy=Yours(
            Do(
                "Deploy HQ so it and the controller match. If HQ still refuses the report, fix the reason it gives.",
                label="Deploy HQ",
            ),
            "HQ cannot change what the controller sends.",
        ),
    ),
    FindingRule(
        LOST,
        "A connection is no longer reported",
        (Level(Tone.SERIOUS, "the controller leaves out a connection it reported before"),),
        _connections_lost,
        remedy=Yours(
            Do(
                f"Check the machine's vault holds the connection items, run the refresh job, then press "
                f"{CONTROLLER_REFRESH.words()}.",
                label="Check vault items",
            ),
            "Only the machine's vault holds its connection items.",
        ),
    ),
    FindingRule(
        "work-that-keeps-failing",
        "Work that keeps failing",
        (Level(Tone.ATTENTION, "work through a connection that answers keeps failing"),),
        _WORK_THAT_KEEPS_FAILING,
        claim="Work through it keeps failing",
        remedy=Yours(
            Do("Read the controller's log and fix the error it reports.", label="Read controller log"),
            "HQ reads that the work fails, not why.",
        ),
    ),
    FindingRule(
        "controller-sweep-stale",
        "Controller stopped reading",
        (Level(Tone.SERIOUS, "one controller is behind on two or more types of record"),),
        _controller_sweep_stale,
        claim="The controller stopped reading",
        remedy=Runs(
            READ_NOW_CAPABILITY,
            otherwise=Yours(Do("Check the controller is running.", label="Check controller"), RUNS_DECLARED_UNITS),
        ),
    ),
    FindingRule(
        READ_EMPTY,
        "Docker lists no containers",
        (Level(Tone.SERIOUS, "a Docker environment that had containers lists none"),),
        _environment_read_empty,
        remedy=Yours(
            Do(
                "Restart the containers that mount Docker's socket, then Portainer or its agent.",
                label="Restart containers",
            ),
            "HQ restarts containers through Portainer, which cannot reach Docker there.",
        ),
        tools=("portainer",),
        follows=(_OF_ITS_KIND,),
    ),
    FindingRule(
        "skipped-by-a-sweep",
        "Missing from HQ's last read",
        (Level(Tone.SERIOUS, "the last read found the others but not it"),),
        _skipped_by_a_sweep,
        remedy=Yours(
            Do(
                "Stop tracking it if it is gone, or mark it as running only sometimes.",
                label="Stop tracking",
            ),
            "HQ cannot tell whether it was removed on purpose.",
        ),
        follows=(_OF_ITS_KIND, Follows(READ_EMPTY, _emptied_with, quiet=True)),
        unattended=True,
    ),
    FindingRule(
        "kind-never-swept",
        "Not read lately",
        (Level(Tone.SERIOUS, "a type of record has gone unread past its interval"),),
        _kind_never_swept,
        remedy=Runs(
            READ_NOW_CAPABILITY,
            otherwise=Yours(
                Do("Fix the connection that reads this type of record.", label="Fix connection"),
                "HQ cannot fix a connection that does not answer.",
            ),
        ),
        follows=(
            Follows("controller-sweep-stale", Joined.ITS_KIND, quiet=True),
            Follows("connection-not-answering", _its_connection),
        ),
    ),
    FindingRule(
        "reporting-a-fault",
        "Errors reported",
        (_REPORTS_ERROR, _RUN_FAILED),
        _reporting_a_fault,
        remedy=Yours(_FIX_THE_ERROR, "HQ cannot tell what to change from the error."),
        follows=(
            # Each says the same fault with more: the consumer's name, or why the unit failed and how to start it.
            Follows("unreachable-consumer", Joined.SAME_RECORD, quiet=True),
            Follows(UNIT_FAILED, _failed_unit, quiet=True),
            _OF_ITS_RENEWAL,
            Follows("deploy-running", explained_by, quiet=True),
        ),
    ),
    FindingRule(
        "reconciled-but-still-wrong",
        "Differs from HQ's config",
        (Level(Tone.SERIOUS, "HQ applied its config and the service still differs"),),
        _reconciled_but_still_wrong,
        remedy=Runs(
            UPDATE_CAPABILITY,
            target_of=_to_edit,
            otherwise=Yours(
                Do("Read the error on its page, then fix what it names.", label="Read error"),
                "HQ writes its config itself, so there is none to change.",
            ),
        ),
        follows=(
            _OF_ITS_RENEWAL,
            # A certificate one place lacks is said of the place, with what to do there.
            Follows("unreachable-consumer", Joined.SAME_RECORD, quiet=True),
            Follows("served-certificate-not-held", Joined.SAME_RECORD, quiet=True),
        ),
    ),
    FindingRule(
        "weakly-verified",
        "Unconfirmed settings",
        (Level(Tone.ATTENTION, "HQ cannot confirm a setting it applied"),),
        _weakly_verified,
        remedy=Runs(
            RECONCILE,
            otherwise=Yours(
                Do("Apply HQ's config to read them back.", label="Apply HQ's config"),
                "HQ cannot read this setting from the service.",
            ),
        ),
    ),
    FindingRule(
        "fact-not-saved",
        "Facts not saved",
        (Level(Tone.SERIOUS, "the controller could not write a fact where its record says to"),),
        _not_saved,
        gathered=True,
        remedy=Runs(
            RECONCILE,
            otherwise=Yours(
                Do(
                    "Fix the error the write reported, then apply HQ's config again.",
                    label="Fix and apply",
                ),
                "HQ cannot tell what to change from what the write said.",
            ),
        ),
    ),
    FindingRule(
        "never-observed",
        "Records never found",
        (Level(Tone.ATTENTION, "a record in HQ was never found on its service"),),
        _never_observed,
        claim="Never found",
        remedy=Runs(
            RECONCILE,
            otherwise=Yours(
                Do("Check its exact name on the service, or remove it from HQ.", label="Check name"),
                "HQ cannot tell whether it exists under another name.",
            ),
        ),
        follows=(_OF_ITS_KIND,),
        unattended=True,
    ),
    FindingRule(
        "resource-unchecked",
        "Records not checked",
        (Level(Tone.ATTENTION, "HQ has no way to check a record against its service"),),
        _unchecked,
        claim="Could not be checked",
        remedy=Runs(
            RECONCILE,
            otherwise=Yours(
                Do("Apply HQ's config to it to read it back.", label="Apply HQ's config"),
                "HQ does not change this type. Change it at its source.",
            ),
        ),
        follows=(
            _OF_ITS_KIND,
            Follows("connection-not-answering", _its_connection, quiet=True),
            *(
                Follows(rule, Joined.SAME_RECORD, quiet=True)
                # A renewal says how its certificate stands, however old the reading.
                for rule in ("weakly-verified", "never-observed", "certificate-renewal")
            ),
        ),
    ),
    FindingRule(
        "pocket-id-drifted",
        "Pocket ID changed from what HQ read before",
        (Level(Tone.SERIOUS, "HQ read it right in Pocket ID before and reads it wrong now"),),
        _pocket_id_drifted,
        remedy=Yours(
            Do("Set it in Pocket ID as the steps say.", label="Set in Pocket ID"),
            "HQ only reads Pocket ID's clients and policies, and never writes them.",
        ),
    ),
)
