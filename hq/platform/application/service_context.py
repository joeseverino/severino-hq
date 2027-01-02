"""Everything else HQ holds about a service, gathered by the name it is.

No key joins HQ's densely related records (projects, content, assets,
documents) to its infrastructure, so without this a page about a running
service says what reconciled it and nothing about what it *is*. The join is the
name a project publishes at, a document describes, an audit entry changed:
every side already carries it, and storing the tie again would make two answers.
"""

from collections.abc import Callable, Collection, Iterable, Iterator, Mapping, Sequence
from dataclasses import replace
from datetime import datetime, timedelta
from itertools import compress
from typing import TYPE_CHECKING, Any
from urllib.parse import urlparse

from django.utils.text import get_text_list

from hq.domains.control_plane.names import normalized_hostname
from hq.platform.application.labels import capfirst, dotted, lower_first
lazy from hq.domains.control_plane.models import (
    UNENDED,
    ApprovalRequest,
    OperationRequest,
    WorkflowEnd,
)
lazy from hq.domains.projects.models import Project
lazy from hq.platform.core.audit import audited_labels
lazy from hq.platform.core.network import split_host_port

from .absence import Unreadable
from .entity_links import entity_link, kind_label
from .freshness import NOT_READ
from .labels import Commit, Listed, say
from .linked import Linked
from .moments import Span, when
from .page_body import History, Section, listed
from .published_sites import projects_by_hostname
from .quoted import Quoted
from .tables import Cell, DataTable, Fact, Field, Row
from .tone import Phrase, Tone
from .ui import counted
lazy from . import history, machines, worker_sections
lazy from .automation_runs import PREVIEW
lazy from .automation_workers import machines_cell
lazy from .containers.running import standings_on
lazy from .domains import HOST_TRAFFIC_DAYS, host_traffic
lazy from .github_estate import last_push, repository_for
lazy from .held_answer import all_waiting, reads_every_hold
lazy from .infrastructure import ResourceState
lazy from .instance_rows import asker, carried, ended_at, moves_said, pull_request, steps_said
lazy from .pages import PageBadge, page_reader, reads_page
lazy from .path_model import ANSWERS, CONTAINERS, Hop, Route
lazy from .reach import network_of
lazy from .records.timeline import record_timeline, row_timeline
lazy from .request.path import request_path
lazy from .resource_context import untold_keys
lazy from .run_reads import work_item
lazy from .security import Principal
lazy from .sequences import named
lazy from .service_facets import CERTIFICATE_FACET, RUNTIME_FACET
lazy from .work_runs import WorkRun, cancel_action, worked_for

if TYPE_CHECKING:
    from django.db.models import Model, QuerySet

    from hq.platform.core.models import AuditLog

    from .pages import PageAction
    from .service_declarations import Claim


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


def service_changes(service: Any, commits: Linked | None = None) -> Section | None:
    """What changed the name: the workflows filed under it or that moved its page, and the records it claims."""

    keys = (claim.resource_key for claim in (*service.claims, *(claim for _alias, claim in service.alias_claims)))
    of = record_timeline(service.hostname, *keys)
    return recent_changes(of, service.hostname, service.url, limit=6, commits=commits)


def recent_changes(of: QuerySet[AuditLog], *at: str, limit: int, commits: Linked | None = None) -> Section | None:
    """The latest audit entries ``of`` a record's story (``records.timeline``), and
    the finished workflows that changed what ``at`` names, each in place of its own
    work's entries; None when there are none. Every page that shows what changed on its thing ends with it: a
    service's, a machine's of its declarations, and a record's
    (``RecordPageMixin.closing``). What a
    held request asked is its own page's to say, so its entries are told to whoever reads that.
    What still waits or runs has changed nothing yet, and the page's own row says it."""

    asked, ran = (audited_labels()[model] for model in (ApprovalRequest, OperationRequest))
    under_way = OperationRequest.objects.filter(state__in=UNENDED).values_list("pk", flat=True)
    unended = [*map(str, under_way), *(str(held.pk) for held in all_waiting())]
    of = of.exclude(object_type__in=(asked, ran), object_id__in=unended)
    reader = page_reader()
    if reader is None or not reads_every_hold(reader):
        of = of.exclude(object_type=asked)
    return _changes(history.recent(of, _ended(*at, limit=limit), limit=limit), commits)


def _changes(lines: Iterable[history.HistoryLine], commits: Linked | None) -> Section | None:
    """A page's one list of its past, headed by where its host lists the ``commits`` of it."""

    lines = tuple(lines)
    if not lines and commits is None:
        return None
    return Section("Recent changes", History(lines) if lines else Cell("No changes yet.", muted=True), aside=commits)


def _ended(*at: str, limit: int) -> Iterator[history.Moment]:
    """Each finished workflow that changed what ``at`` names, as its line of a page's history."""

    if not at or (reader := page_reader()) is None:
        return
    for row in ended_at(*at, reader=reader, limit=limit):
        if (spec := named(row.workflow)) is None or row.ended_at is None or row.ended_as is None:
            continue
        rejected = (step.standing.mark for said in steps_said(row) if (step := said.step()).turned_down)
        pull = pull_request(row).rpartition("/")[2]
        yield history.Moment(
            row.ended_at,
            "HQ",
            Quoted(row.title),
            dotted(*(words for _move, words in moves_said(carried(row).moves))),
            spec.url(row),
            asker(row, reader),
            ended=next(rejected, WorkflowEnd(row.ended_as)),
            under=f"Pull request #{pull}" if pull else "",
        )


def record_changes(row: Model) -> Section | None:
    """The latest changes to the record ``row``, on its own page; the audit log holds the rest."""

    return recent_changes(row_timeline(row), limit=8)


def work_changes(runs: Iterable[WorkRun], *at: str, limit: int = 12, commits: Linked | None = None) -> Section | None:
    """What changed a thing: the ``runs`` of its record that ended, and the finished
    workflows that changed what ``at`` names, each in place of its own runs; None when
    nothing did. What runs yet is the page's own row."""

    found = [*_ended(*at, limit=limit)]
    told = {each.url for each in found}
    found += (
        history.Moment(
            run.finished or run.created_at, "HQ", run.title, str(run.note), run.url, run.by.words, ended=run.word
        )
        for run in runs
        if not run.live and run.url not in told
    )
    return _changes(history.entries((), found)[:limit], commits)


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
    leads = ("Action",) if by_machine else ("Requested", "Machines")
    return Section(
        "Recent runs",
        _work_table(leads, _run_lead if by_machine else _playbook_lead, said, principal=principal),
        id=RUNS_SECTION,
        more=Linked("All runs", more_url) if more_url else None,
        follows=_following(runs),
    )


def change_table(
    runs: Iterable[WorkRun], *beside: tuple[_Cells, _Cells], principal: Principal, evidence: bool = True
) -> DataTable:
    """Changes to several records, each led by its record, then the work
    ``beside`` them that is no run, each its lead and its ``work_cells``, less
    the changes to a record ``principal`` is told of nowhere.
    Without its ``evidence``, a change says it on its run's page alone."""

    leads, untold = (Field("Record", kind="identifier"), "Change"), untold_keys(principal)
    runs = [run for run in runs if run.resource not in untold]
    return _work_table(leads, _change_lead, runs, *beside, principal=principal, result_in_state=True, evidence=evidence)


type _Cells = tuple[Cell, ...]
# What a row of work says after what leads it, in the order of ``work_cells``.
_WORK_COLUMNS = (
    Field("Status"),
    Field("Result", drop=2),
    Field("Duration", drop=3),
    Field("By", drop=1),
    Field("Requested", drop=4),
)


def work_cells(
    state: Cell, note: str, asked: datetime, duration: str = "", by: str = "", commit: Commit | None = None
) -> _Cells:
    """What a piece of work says under ``_WORK_COLUMNS``: how it stands, how
    it ended and the ``commit`` it made live, how long it took, who asked, and when it was asked."""

    live = (Cell("Live at", parts=Listed(Cell.saying(commit), join="spaced")),) if commit else ()
    return (state, Cell(note, lines=live), Cell(duration), Cell(by), Cell(when(asked), muted=True))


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

    said = [
        column.label not in leads and not (result_in_state and column.label == "Status") for column in _WORK_COLUMNS
    ]
    evident = evidence and reads_page(principal, "jobs:list")

    def cells(led: _Cells, says: _Cells) -> _Cells:
        state, note, *rest = says
        if result_in_state:
            note = replace(state, parts=Listed(None if note.says_nothing else note, join="spaced"))
        return (*led, *compress((state, note, *rest), said))

    def row(run: WorkRun) -> Row:
        says = work_cells(
            Cell.state(run.word), run.note, run.created_at, worked_for(run.duration), run.by.words, run.commit
        )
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
    has its run's title and a publish keeps none, so the change is that it ran."""

    ran = OperationRequest.Action.RUN.label
    if run.kind == OperationRequest.Action.PUBLISH:
        return (*_run_lead(run), Cell(ran))
    if not run.record:
        return (Cell("Record deleted", muted=True), *_run_lead(run))
    change = ran if run.procedure and not run.preview else run.title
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
    """Whether it is healthy, and where it runs.

    Not the path: the path section follows at once and draws it hop by hop,
    so a one-line copy here would say it twice.
    """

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
    check = capfirst(found.said) if found is not None and found.said not in said else ""
    return lines(check, service.health.detail)


def _where(path) -> Fact:
    """Where a request for the name ends: another name, a reading, a machine, or unknown."""

    end = path.ends_at
    if path.redirects_to:
        link = entity_link("service", path.redirects_to)
        return Fact("Runs on", replace(link, label=f"Redirects to {path.redirects_to}"))
    if end is not None and end.step == "hq" and path.machine:
        # HQ's own name ends at HQ; where it runs is the machine HQ is on.
        return Fact("Runs on", entity_link("machine", path.machine), lines(end.detail))
    if end is not None and end.step in ("served", "external", "origin", "hq"):
        said = Quoted(f"{end.label} {end.name}".strip())
        return Fact("Runs on", replace(end.link, label=said) if end.link else said, lines(end.detail))
    if path.machine:
        apps = lines(f"Containers {get_text_list(list(path.shared), 'and')}") if path.shared else ()
        detail = apps or _container_detail(path.machine, path.answers.container)
        return Fact("Runs on", entity_link("machine", path.machine), detail)
    return Fact("Runs on", Unreadable("not found"), lines(path.gaps[0] if path.gaps else ""))


def _container_detail(machine: str, container: str) -> tuple[str | Listed[str], ...]:
    """The container, and whether what it runs is current and safe."""

    if not container:
        return ()

    standing = standings_on(machine).get(container)
    return lines(f"Container {container}", standing.known if standing else "")


def _certificate(path) -> Fact | None:
    """The certificate a client is served, when a hop reads one."""

    certificate = next(
        (
            hop.certificate
            for route in (*path.routes, *path.unled)[:1]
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


def walked(service, route: Route, held: Collection[str] = (), *, edits: bool = False) -> Route:
    """``route`` as the page about the name draws it: each stop with what it was
    last read doing, by its declaration or the reading that covers it, where
    that was read, and with ``edits`` its edit. A record
    whose page this is (``held``, by address) leads nowhere else, and its row holds its presses."""

    claims = {claim.url: claim for claim in service.claims}
    stops = (_stop(route.hops, index, claims, edits) for index in range(len(route.hops)))
    return replace(
        route,
        hops=tuple(replace(hop, link=None, presses=()) if hop.link and hop.link.url in held else hop for hop in stops),
    )


def _stop(hops: tuple[Hop, ...], index: int, claims: Mapping[str, Claim], edits: bool) -> Hop:
    hop = hops[index]
    claim = claims.get(hop.link.url) if hop.link else None
    source = hop.source or _link_source(hops, index)
    declared = _claim_state(claim) if claim else None
    observed = _observed_health(hops, index)
    # Docker says whether a container runs; its declaration, only that HQ watches it.
    found = observed or declared if hop.step in CONTAINERS else declared or observed
    if found is not None and str(found) != NOT_READ and source is not None and source.stale:
        found = Phrase(f"{found} when last read", Tone.NEUTRAL)
    certificate = claims.get(hop.certificate.link.url) if hop.certificate and hop.certificate.link else None
    fault = (
        Phrase(f"Certificate {lower_first(certificate.health['label'])}", _claim_state(certificate).tone)
        if certificate and certificate.health["state"] != ResourceState.HEALTHY
        else None
    )
    return replace(
        hop, source=source, states=tuple(filter(None, (found, fault))), presses=_edit(claim) if claim and edits else ()
    )


def _claim_state(claim: Claim) -> Phrase:
    return Phrase(claim.health["label"], ResourceState(claim.health["state"]).tone)


def _edit(claim: Claim) -> tuple[PageAction, ...]:
    edit = claim.offered.edit_in_row(claim.resource_key) if claim.offered else None
    return (edit,) if edit else ()


def off_the_path(service, held: Collection[str] = (), *, edits: bool = False) -> tuple[Fact, ...]:
    """Each declaration about the name no route of it meets, one ``held`` here without the way to it."""

    met = {
        link.url
        for route in service.path.routes
        for hop in route.hops
        for link in (hop.link, hop.certificate.link if hop.certificate else None)
        if link is not None
    }
    return tuple(
        Fact(
            kind_label(claim.kind),
            claim.within_service.label if claim.url in held else claim.within_service,
            tuple(filter(None, (claim.reading, _claim_state(claim)))),
            press=_edit(claim) if edits and claim.url not in held else (),
        )
        for claim in service.claims
        if claim.url not in met
    )


def _link_source(hops, index: int):
    """The reading behind a tailnet link: its machine's tailnet device."""

    if hops[index].step != "network" or not _on_the_tailnet(hops[index]):
        return None
    after = _next_step(hops, index, "machine")
    return after.source if after is not None else None


def _next_step(hops, index: int, step: str):
    """The first hop after ``index`` at ``step``, or None."""

    return next((item for item in hops[index + 1 :] if item.step == step), None)


def _previous_step(hops, index: int, step: str):
    """The last hop before ``index`` at ``step``, or None."""

    return next((item for item in reversed(hops[:index]) if item.step == step), None)


def _observed_health(hops, index: int) -> Phrase | None:
    """A hop's health from the reading that covers it, when no declaration does."""

    reader = _HEALTH_READERS.get(hops[index].step)
    return reader(hops, index) if reader is not None else None


def _machine_health(hops, index: int) -> Phrase | None:
    """A machine's own state pill."""

    found = machines.machine(hops[index].name)
    return Phrase(capfirst(found.state), found.state.tone) if found else None


def _on_the_tailnet(hop) -> bool:
    """Whether a network hop is the tailnet, the one link HQ reads: the
    machine's tailnet device says nothing of its home-network link."""

    return network_of(str(hop.detail)) == "tailnet"


def _link_health(hops, index: int) -> Phrase | None:
    """A tailnet hop's link, read from the tailnet presence of the machine the
    address belongs to: the next machine hop."""

    if not _on_the_tailnet(hops[index]):
        return None
    after = _next_step(hops, index, "machine")
    found = machines.machine(after.name) if after else None
    if found is None or found.presence is None:
        return None
    if found.presence.online is None:
        return Phrase(NOT_READ)
    return Phrase("Connected", Tone.GOOD) if found.presence.online else Phrase("Disconnected", Tone.SERIOUS)


def _container_health(hops, index: int) -> Phrase | None:
    """A container's state, as the machine before it last saw it."""

    on = _previous_step(hops, index, "machine")
    running = machines.running_on(on.name, hops[index].name) if on else None
    return Phrase(capfirst(running.state.label), running.state.behind_a_name) if running else None


# The step each reading covers, and how its health is read.
_HEALTH_READERS: dict[str, Callable[[Any, int], Phrase | None]] = {
    "machine": _machine_health,
    "network": _link_health,
    "ingress": _container_health,
    "sign_in": _container_health,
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
    _worker,
)


def missing_facets(service: Any) -> list[Any]:
    """The parts nothing declares: missing, each with how to add it, or found
    running and not declared, with what taking it on would mean. What is
    declared is a row of the parts table."""

    # A name served somewhere HQ does not reach is routed and certified there,
    # so nothing HQ could add for those parts would be the one it is served by.
    elsewhere = not service.served_here
    answered = _answered_on(service.path)
    return [
        facet
        for facet in service.facets
        if facet.missing
        and not (elsewhere and (facet.routes or facet.id == CERTIFICATE_FACET))
        and (facet.observed or not (answered and facet.id == RUNTIME_FACET))
        # One nothing can be added for says only that the path lacks it.
        and (facet.observed or (not service.is_hq and (facet.not_visible or facet.additions or facet.unavailable)))
    ]


def _answered_on(path) -> bool:
    """Whether a name's own path shows what answers, which where a proxy answers or forwards is no container of its own."""

    return any(hop.step in ("ingress", *ANSWERS) for route in path.routes for hop in route.hops)


def service_badges(reach: Mapping[str, Any]) -> tuple[Any, ...]:
    """Beside the hostname: who can reach it (its record's ``exposure.reach``)."""

    tone = Tone.GOOD if reach["tailnet_only"] else Tone.NEUTRAL
    return (PageBadge(reach["label"], tone, reach["detail"]),) if reach["label"] else ()
