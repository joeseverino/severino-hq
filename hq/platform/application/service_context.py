"""Everything else HQ holds about a service, gathered by the name it is.

No key joins HQ's densely related records (projects, content, assets,
documents) to its infrastructure, so without this a page about a running
service says what reconciled it and nothing about what it *is*. The join is the
name a project publishes at, a document describes, an audit entry changed:
every side already carries it, and storing the tie again would make two answers.
"""

from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from itertools import compress
from typing import TYPE_CHECKING, Any
from urllib.parse import urlparse

from hq.domains.control_plane.names import normalized_hostname
from hq.platform.application.labels import capfirst, dotted
lazy from hq.domains.control_plane.models import ApprovalRequest, OperationRequest
lazy from hq.domains.projects.models import Project
lazy from hq.platform.core.audit import audited_labels
lazy from hq.platform.core.network import split_host_port

from .absence import Unreadable
from .entity_links import entity_link, kind_label
from .freshness import NOT_READ
from .labels import Listed, say
from .linked import Linked
from .moments import Span, when
from .page_body import History, Section, listed
from .published_sites import projects_by_hostname
from .quoted import Quoted
from .tables import Cell, DataTable, Fact, Field, Row
from .tone import Phrase, Tone
from .ui import counted, ended
lazy from . import history, machines, worker_sections
lazy from .automation_runs import PREVIEW
lazy from .automation_workers import machines_cell
lazy from .containers.running import standings_on
lazy from .domains import HOST_TRAFFIC_DAYS, host_traffic
lazy from .github_estate import last_push, repository_for
lazy from .held_answer import reads_every_hold
lazy from .infrastructure import ResourceState
lazy from .pages import PageBadge, page_reader, reads_page
lazy from .path_dependencies import consequence_of
lazy from .reach import network_of
lazy from .records.timeline import record_timeline, row_timeline
lazy from .request.path import request_path
lazy from .run_reads import work_item
lazy from .security import Principal
lazy from .service_facets import CERTIFICATE_FACET
lazy from .work_runs import WorkRun, cancel_action, worked_for

if TYPE_CHECKING:
    from django.db.models import Model, QuerySet

    from hq.platform.core.models import AuditLog


def sections_for(service) -> tuple[Section, ...]:
    """Every section that has something to say about this service."""

    project = projects_by_hostname().get(service.hostname)
    found = []
    for resolve in SECTIONS:
        section = resolve(service, project)
        if section is not None and section.bodies:
            found.append(section)
    return tuple(found)


def _repository_label(url: str) -> str:
    """``owner/name`` rather than the whole URL, which is mostly scheme."""

    path = urlparse(url).path.strip("/")
    return path or url


def _activity(service, _project) -> Section | None:
    """What has recently happened to the things behind this name.

    Audit entries name the object they changed, and the objects behind a service
    are its resources, so the tie is the key each already carries. Kept to the
    resources rather than the whole log: this answers "what changed here", not
    "what changed".
    """

    return recent_changes(record_timeline(*(claim.resource_key for claim in service.claims)), limit=6, hide_who=True)


def recent_changes(
    of: QuerySet[AuditLog], *, limit: int, hide_who: bool = False, label: str = "Recent changes"
) -> Section | None:
    """The latest audit entries ``of`` a record's story (``records.timeline``),
    as a section drawn as the audit log draws its rows; None when there are
    none. Every page that shows what changed on its thing asks it: a
    service's, a machine's of its declarations, and a record's
    (``RecordPageMixin.closing``), its ``label`` saying what ``of`` covers. What a
    held request asked is its own page's to say, so its entries are told to whoever reads that."""

    reader = page_reader()
    if reader is None or not reads_every_hold(reader):
        of = of.exclude(object_type=audited_labels()[ApprovalRequest])
    lines = history.recent(of, limit=limit)
    if not lines:
        return None
    return Section(label, History(tuple(lines), hide_who=hide_who))


def record_changes(row: Model) -> Section | None:
    """The latest changes to the record ``row``, on its own page; the audit log holds the rest."""

    return recent_changes(row_timeline(row), limit=8)


# The id of the section of a page's latest runs (``recent_work``).
RUNS_SECTION = "runs"


def recent_work(
    runs: Sequence[WorkRun], *, by_machine: bool, more_url: str, principal: Principal | None = None
) -> Section | None:
    """The latest ``runs`` as a section, each state in its word and tone; None
    when there are none, and for a ``principal`` Runs refuses."""

    if principal is None or not reads_page(principal, "jobs:list"):
        return None
    if not runs:
        return None
    # The page or the Machines column names each run's machines.
    said = [replace(run, evidence=replace(run.evidence, machines_said=True)) for run in runs]
    leads = ("Playbook",) if by_machine else ("Asked", "Machines")
    return Section(
        "Recent runs",
        _work_table(leads, _run_lead if by_machine else _playbook_lead, said, principal=principal),
        id=RUNS_SECTION,
        more=Linked("All runs", more_url) if more_url else None,
        follows=_following(runs),
    )


def operation_history(runs: Sequence[WorkRun], *, principal: Principal) -> Section | None:
    """The operations that changed a record, newest first; None when none did."""

    if not runs:
        return None
    return Section("History", _work_table(("Action",), _run_lead, runs, principal=principal), follows=_following(runs))


def change_table(
    runs: Iterable[WorkRun], *beside: tuple[_Cells, _Cells], principal: Principal, evidence: bool = True
) -> DataTable:
    """Changes to several records, each led by its record, then the work
    ``beside`` them that is no run, each its lead and its ``work_cells``.
    Without its ``evidence``, a change says it on its run's page alone."""

    leads = (Field("Record", kind="identifier"), "Change")
    return _work_table(leads, _change_lead, runs, *beside, principal=principal, result_in_state=True, evidence=evidence)


type _Cells = tuple[Cell, ...]
# What a row of work says after what leads it, in the order of ``work_cells``.
_WORK_COLUMNS = (
    Field("State"),
    Field("Result", drop=2),
    Field("Duration", drop=3),
    Field("By", drop=1),
    Field("Asked", drop=4),
)


def work_cells(state: Cell, note: str, asked: datetime, duration: str = "", by: str = "") -> _Cells:
    """What a piece of work says under ``_WORK_COLUMNS``: how it stands, how
    it ended, how long it took, who asked, and when it was asked."""

    return (state, Cell(note), Cell(duration), Cell(by), Cell(when(asked), muted=True))


def _work_table(
    leads: Sequence[str | Field],
    lead: Callable[[WorkRun], _Cells],
    runs: Iterable[WorkRun],
    *beside: tuple[_Cells, _Cells],
    principal: Principal,
    result_in_state: bool = False,
    evidence: bool = True,
) -> DataTable:
    """Every list of work but Runs' own: each run's ``lead`` under ``leads``,
    then what every run says, less what leads it. It ends with its Cancel
    where ``principal`` may cancel it, its ``evidence`` beneath where they may
    open Runs. ``result_in_state`` says how each ended beside its state, kept
    at every width, for a list of many records' changes; a list of one
    thing's runs lets it leave a narrow box."""

    said = [column.label not in leads and not (result_in_state and column.label == "State") for column in _WORK_COLUMNS]
    evident = evidence and reads_page(principal, "jobs:list")

    def cells(led: _Cells, says: _Cells) -> _Cells:
        state, note, *rest = says
        if result_in_state:
            note = replace(state, parts=Listed(None if note.says_nothing else note, join="spaced"))
        return (*led, *compress((state, note, *rest), said))

    def row(run: WorkRun) -> Row:
        says = work_cells(Cell.state(run.word), run.note, run.created_at, worked_for(run.duration), run.by.words)
        return Row(
            cells(lead(run), says),
            actions=tuple(filter(None, (cancel_action(work_item(run), principal),))),
            evidence=(run.evidence or None) if evident else None,
            # What keeps it open as it is drawn again.
            id=f"run-{run.id}",
        )

    columns = (
        replace(column, drop=0, css="key-col") if result_in_state and column.label == "Result" else column
        for column in compress(_WORK_COLUMNS, said)
    )
    return listed((*leads, *columns), (*map(row, runs), *(Row(cells(*each)) for each in beside)))


def _following(runs: Sequence[WorkRun]) -> str:
    """The read set a list of ``runs`` is drawn again from while one has yet to end."""

    return "run" if any(run.live for run in runs) else ""


def _run_lead(run: WorkRun) -> tuple[Cell, ...]:
    """What the run was, linked to its own page."""

    return (Cell(run.title, run.url),)


def _playbook_lead(run: WorkRun) -> tuple[Cell, ...]:
    """When it was asked, linked to its own page, and its machines: its
    playbook is the page's, so a preview is said beside."""

    previewed = Cell(str(PREVIEW.title)) if run.preview else None
    return (Cell(when(run.created_at), run.url, parts=Listed(previewed)), machines_cell(run.evidence.hosts))


def _change_lead(run: WorkRun) -> tuple[Cell, ...]:
    """The record it was of and the change. A record a change ended (a pull
    request its merge closed) is gone, the change kept. A playbook's record
    has its run's title, so the change is that it ran."""

    if not run.record:
        return (Cell("Record ended", muted=True), *_run_lead(run))
    change = OperationRequest.Action.RUN.label if run.procedure and not run.preview else run.title
    return (Cell.of(run.record), Cell(change, run.url))


def _traffic(service) -> Fact | None:
    """What this host actually served, for the hosts something measures.

    Joined by the hostname analytics stores a reading against. A service
    nothing measures has no traffic fact at all: "0 pageviews" would read as a
    dead site rather than an unmeasured one, which are opposite conclusions.
    """

    hostname = service.hostname
    if not hostname:
        return None
    measured = host_traffic({hostname}).get(normalized_hostname(hostname))
    if not measured:
        return None
    interval = measured.get("sample_interval") or 1
    # Carried rather than hidden: a figure extrapolated from one beacon in ten
    # is the best number available and still not a count.
    basis = "counted" if interval <= 1 else f"sampled 1 in {interval}"
    return Fact(
        str(dotted("Traffic", Span(timedelta(days=HOST_TRAFFIC_DAYS)))),
        counted(measured["pageviews"], "pageview"),
        detail=lines(counted(measured["visits"], "visit"), basis),
        icon="eye",
    )


# ----- Summary ---------------------------------------------------------------


def service_summary(service) -> tuple[Fact, ...]:
    """What it is, where it runs, and whether it is healthy.

    Not the path: the path section follows at once and draws it hop by hop,
    so a one-line copy here would say it twice.
    """

    what = _what(service)
    return tuple(
        item
        for item in (
            Fact(
                "Health",
                Phrase(service.health.label, service.tone),
                detail=_health_detail(service),
                icon="activity",
            ),
            # Where it runs only when there is no path to show it: the path
            # names the machine and the container hop by hop.
            None if service.path.routes else replace(_where(service.path), icon="server"),
            # Only when it says something: "declared" is true of nearly every
            # name on the board, and first on the page it tells nobody anything.
            Fact("What it is", what, icon="layers") if what else None,
            _certificate(service.path),
            _project(service),
            _traffic(service),
        )
        if item is not None
    )


def lines(*parts: str | Listed[str]) -> tuple[str | Listed[str], ...]:
    """The parts of a fact's detail that say something, each a line."""

    return tuple(part for part in parts if part)


def _health_detail(service) -> tuple[str | Listed[str], ...]:
    """What the health rests on, and what the container itself says: its
    uptime and its own health check."""

    # The uptime is the container's card on the path; the health check is the
    # evidence the verdict rests on.
    running = service.container
    # Not twice: a health check the verdict or its sentence already says.
    said = f"{service.health.label} {service.health.detail}".lower()
    found = running.check if running else None
    check = found.said if found is not None and found.said not in said else ""
    return lines(check, service.health.detail)


def _what(service) -> str:
    if service.is_hq:
        return "HQ's own service"
    if service.is_observed:
        seen = ", ".join(
            dict.fromkeys(
                f"{hop.source.label} {hop.name}".strip() if hop.source else hop.name for hop in service.path.observed
            )
        )
        return f"Read through {ended(seen)} Not in HQ's config." if seen else "Read"
    # Declared or not is what Health already says ("Nothing declared"), so
    # repeating it here would be the same fact twice.
    return ""


def _where(path) -> Fact:
    """Where a request for the name ends: another name, a reading, a machine, or unknown."""

    end = path.ends_at
    if path.redirects_to:
        link = entity_link("service", path.redirects_to)
        return Fact("Where it runs", replace(link, label=f"Redirects to {path.redirects_to}"))
    if end is not None and end.step == "hq" and path.machine:
        # HQ's own name ends at HQ; where it runs is the machine HQ is on.
        return Fact("Where it runs", entity_link("machine", path.machine), lines(end.detail))
    if end is not None and end.step in ("served", "external", "origin", "hq"):
        said = Quoted(f"{end.label} {end.name}".strip())
        return Fact("Where it runs", replace(end.link, label=said) if end.link else said, lines(end.detail))
    if path.machine:
        detail = _container_detail(path.machine, path.answers.container)
        return Fact("Where it runs", entity_link("machine", path.machine), detail)
    return Fact("Where it runs", Unreadable("not found"), lines(path.gaps[0] if path.gaps else ""))


def _container_detail(machine: str, container: str) -> tuple[str | Listed[str], ...]:
    """The container, and whether what it runs is current and safe."""

    if not container:
        return ()

    standing = standings_on(machine).get(container)
    return lines(f"Container {container}", standing.summary if standing else "")


def _certificate(path) -> Fact | None:
    """The certificate a client is served, when a hop reads one."""

    certificate = next(
        (
            hop.certificate
            for route in path.routes[:1]
            for hop in route.hops
            if hop.certificate is not None and not hop.certificate.unread and hop.certificate.name
        ),
        None,
    )
    if certificate is None:
        return None
    name = Quoted(certificate.name)
    link = replace(certificate.link, label=name) if certificate.link else name
    return Fact("Certificate", link, lines(certificate.issuer, certificate.left), icon="lock")


def _project(service) -> Fact | None:
    """The project that publishes it: where its code is, when it last moved,
    and what the GitHub App says is open or not yet deployed."""

    link = service.project_link
    if link is None:
        return None

    project = Project.objects.filter(slug=service.project["slug"]).only("repository_url").first()
    repo = repository_for(project.repository_url) if project and project.repository_url else None
    parts = (
        *(
            _repository_detail(repo)
            or (_repository_label(project.repository_url) if project and project.repository_url else "",)
        ),
        say(t"pushed {when(pushed)}") if project and (pushed := last_push(project)) else "",
    )
    return Fact("Project", replace(link, label=service.project["name"]), lines(*parts), icon="commit")


def _repository_detail(repo) -> tuple[str | Listed[str], ...]:
    if repo is None:
        return ()

    parts = [repo.short]
    if repo.pull_requests:
        parts.append(counted(len(repo.pull_requests), "open pull request", "open pull requests"))
    if repo.undeployed:
        parts.append(f"{repo.default_branch} is ahead of production")
    return lines(*parts)


@dataclass(frozen=True, slots=True)
class PartRow:
    """One part of a service, with everything the page knows about it.

    A hop of the path, joined by its resource to the declaration that supplies
    it (its health, and where to edit it) and to what changing it would do. A
    declaration no hop reaches is a row too, with no hop, so nothing the
    service is made of goes unshown.
    """

    hop: Any = None
    claim: Any = None
    consequence: str = ""
    # The declaration behind the certificate this hop serves, when HQ holds one.
    certificate_claim: Any = None
    # ``(label, tone)`` from whatever reading covers a hop no declaration
    # supplies: a machine's presence, the tailnet link, a container's state.
    observed_health: tuple[str, Tone] | None = None
    # Where the hop's value was read, when the hop itself carries none: the
    # tailnet link is the machine's tailnet device, a forward the proxy's.
    read_from: Any = None
    # The hop's detail, unless a neighboring row says it: a proxy's forward
    # target is the "Forwards to" row after it, a machine's address the
    # network row before it.
    detail: str = ""

    @property
    def label(self) -> str:
        return self.hop.label if self.hop is not None else kind_label(self.claim.kind)

    @property
    def health(self) -> tuple[str, Tone] | None:
        """``(label, tone)``; read from an out-of-date reading, what it
        was when last read, in no tone of its own."""

        found: tuple[str, Tone] | None
        if self.claim is not None:
            found = (self.claim.health["label"], ResourceState(self.claim.health["state"]).tone)
        else:
            found = self.observed_health
        if found is not None and found[0] != NOT_READ and self.read_from is not None and self.read_from.stale:
            return (f"{found[0]} when last read", Tone.NEUTRAL)
        return found


def part_rows(service, route) -> tuple[PartRow, ...]:
    """Each hop of ``route`` joined to its declaration, its health and its
    consequence, then the declarations no hop reached."""

    claims = {claim.url: claim for claim in service.claims}
    # Indexed in the whole walk, whose neighbors say what a row leaves out.
    shown = {id(hop) for hop in route.step_hops}
    rows = [_part_row(route.hops, index, claims) for index, hop in enumerate(route.hops) if id(hop) in shown]
    used = {item.url for row in rows for item in (row.claim, row.certificate_claim) if item is not None}
    rows.extend(PartRow(claim=claim) for url, claim in claims.items() if url not in used)
    return tuple(rows)


def _part_row(hops, index: int, claims: dict[str, Any]) -> PartRow:
    """The row of ``hops[index]``, joined to the declarations in ``claims``."""

    hop = hops[index]
    claim = claims.get(hop.link.url) if hop.link and hop.link.url else None
    certificate = hop.certificate
    certificate_claim = claims.get(certificate.link.url) if certificate is not None and certificate.link else None
    neighbors = {
        _shown(item)
        for item in (hops[index - 1] if index else None, hops[index + 1] if index + 1 < len(hops) else None)
        if item is not None
    }
    return PartRow(
        hop=hop,
        claim=claim,
        consequence=consequence_of(hop),
        certificate_claim=certificate_claim,
        observed_health=None if claim is not None else _observed_health(hops, index),
        read_from=hop.source or _read_from(hops, index),
        detail="" if str(hop.detail) in neighbors else str(hop.detail),
    )


def _shown(hop) -> str:
    """What a hop's row shows as its value: its link's name, else its own."""

    if hop.link is not None and hop.link.url:
        return hop.link.label
    return hop.name or str(hop.detail)


def _read_from(hops, index: int):
    """The reading behind a hop that is derived from its neighbor: a tailnet
    link from the machine's tailnet device, a forward from its proxy."""

    step = hops[index].step
    if step == "network" and _on_the_tailnet(hops[index]):
        after = _next_step(hops, index, "machine")
        return after.source if after is not None else None
    if step == "upstream":
        before = _previous_step(hops, index, "ingress")
        return before.source if before is not None else None
    return None


def _next_step(hops, index: int, step: str):
    """The first hop after ``index`` at ``step``, or None."""

    return next((item for item in hops[index + 1 :] if item.step == step), None)


def _previous_step(hops, index: int, step: str):
    """The last hop before ``index`` at ``step``, or None."""

    return next((item for item in reversed(hops[:index]) if item.step == step), None)


def _observed_health(hops, index: int) -> tuple[str, Tone] | None:
    """A hop's health from the reading that covers it, when no declaration does."""

    reader = _HEALTH_READERS.get(hops[index].step)
    return reader(hops, index) if reader is not None else None


def _machine_health(hops, index: int) -> tuple[str, Tone] | None:
    """A machine's own state pill."""

    found = machines.machine(hops[index].name)
    return (capfirst(found.state), found.state.tone) if found else None


def _route_health(hops, index: int) -> tuple[str, Tone] | None:
    """A route read from the proxy that serves it."""

    return ("In place", Tone.NEUTRAL) if hops[index].source else None


def _on_the_tailnet(hop) -> bool:
    """Whether a network hop is the tailnet, the one link HQ reads: the
    machine's tailnet device says nothing of its home-network link."""

    return network_of(str(hop.detail)) == "tailnet"


def _link_health(hops, index: int) -> tuple[str, Tone] | None:
    """A tailnet hop's link, read from the tailnet presence of the machine the
    address belongs to: the next machine hop."""

    if not _on_the_tailnet(hops[index]):
        return None
    after = _next_step(hops, index, "machine")
    found = machines.machine(after.name) if after else None
    if found is None or found.presence is None:
        return None
    if found.presence.online is None:
        return NOT_READ, Tone.NEUTRAL
    return ("Connected", Tone.GOOD) if found.presence.online else ("Disconnected", Tone.SERIOUS)


def _container_health(hops, index: int) -> tuple[str, Tone] | None:
    """A container's state, or for a forward the state of the container behind
    it, as the machine before it last saw it running."""

    hop = hops[index]
    container = hop if hop.step == "container" else _next_step(hops, index, "container")
    on = _previous_step(hops, index, "machine")
    found = machines.machine(on.name) if on else None
    if container is None or found is None:
        return None
    running = next((item for item in found.containers if item.name == container.name), None)
    if running is None:
        return None
    return (capfirst(running.state), running.state.tone)


# The step each reading covers, and how its health is read.
_HEALTH_READERS: dict[str, Callable[[Any, int], tuple[str, Tone] | None]] = {
    "machine": _machine_health,
    "network": _link_health,
    "ingress": _route_health,
    "upstream": _container_health,
    "container": _container_health,
}


def routes_for(service, request) -> tuple:
    """The routes the page draws: the walked ones, except that on HQ's own name,
    viewed through that very name, the first is the route this request took,
    each hop joined to what the request showed (``request.path.request_path``).

    Only then: a request for another name traveled a different path and proves
    nothing about this one. The evidence itself is the connection page's.
    """

    routes = service.path.routes
    asked = normalized_hostname(split_host_port(request.get_host())[0])
    if asked != service.hostname or not routes:
        return routes
    walked = request_path(request).path
    if walked.primary is None:
        return routes
    return (walked.primary, *routes[1:])


# The list of sections, stated once, each a function from a service to rows:
# what HQ knows next is one function and one entry, and the page renders it
# without learning anything. A section that has nothing to say returns nothing
# and does not appear, so the page grows a band only when HQ has one.
def _worker(service, project) -> Section | None:
    return worker_sections.worker(service, project)


def _deployments(service, project) -> Section | None:
    return worker_sections.deployments(service, project)


SECTIONS: tuple[Callable[[object, object], Section | None], ...] = (
    _deployments,
    _activity,
    _worker,
)


def missing_facets(service: Any) -> list[Any]:
    """The parts nothing declares: missing, each with how to add it, or found
    running and not declared, with what taking it on would mean. What is
    declared is a row of the parts table."""

    # A name served somewhere HQ does not reach is routed and certified there,
    # so nothing HQ could add for those parts would be the one it is served by.
    elsewhere = not service.served_here
    return [
        facet
        for facet in service.facets
        if facet.missing and not (elsewhere and (facet.routes or facet.id == CERTIFICATE_FACET))
    ]


def service_badges(reach: Mapping[str, Any], *, own: bool) -> tuple[Any, ...]:
    """Beside the hostname: who can reach it (its record's ``exposure.reach``),
    and whether HQ may change it."""

    found = []
    if reach["label"]:
        tone = Tone.GOOD if reach["tailnet_only"] else Tone.NEUTRAL
        found.append(PageBadge(reach["label"], tone, reach["detail"]))
    if own:
        found.append(PageBadge("Read-only", title="HQ's own name: changed by deploying HQ"))
    return tuple(found)
