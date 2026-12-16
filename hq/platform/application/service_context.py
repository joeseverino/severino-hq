"""Everything else HQ holds about a service, gathered by the name it is.

No key joins HQ's densely related records (projects, content, assets,
documents) to its infrastructure, so without this a page about a running
service says what reconciled it and nothing about what it *is*. The join is the
name a project publishes at, a document describes, an audit entry changed:
every side already carries it, and storing the tie again would make two answers.
"""

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import timedelta
from typing import TYPE_CHECKING, Any
from urllib.parse import urlparse

lazy from django import urls

from hq.domains.control_plane.names import normalized_hostname
from hq.platform.application.labels import capfirst, dotted
from hq.platform.application.routes import reverse
lazy from hq.domains.projects.models import Project
lazy from hq.platform.core.network import split_host_port

from .absence import Absent, Unreadable
from .card_items import Kpi
from .entity_links import EntityLink, entity_link, kind_label
from .labels import Listed, say
from .moments import Span, when
from .published_sites import projects_by_hostname
from .tables import Cell, DataTable, Row, TableColumn
from .tone import Phrase, Tone, words_and_tone
from .ui import PAGE_SECTION_ID, counted, ended
lazy from . import history, machines, worker_sections
lazy from .automation_runs import PREVIEW
lazy from .command_routes import command_url
lazy from .containers.running import standings_on
lazy from .domains import HOST_TRAFFIC_DAYS, host_traffic
lazy from .github_estate import last_push, repository_for
lazy from .history import HistoryGroup
lazy from .infrastructure import ResourceState
lazy from .npm_sections import access
lazy from .pages import PageBadge, principal_opens
lazy from .path_dependencies import consequence_of
lazy from .path_model import Route
lazy from .reach import network_of
lazy from .records.timeline import record_timeline
lazy from .request.path import request_path
lazy from .security import Capability, Principal
lazy from .service_facets import CERTIFICATE_FACET
lazy from .work_runs import WorkRun, listed_with_actions

if TYPE_CHECKING:
    from django.db.models import QuerySet

    from hq.platform.core.models import AuditLog

    from .history import HistoryLine
    from .pages import PageAction
    from .run_evidence import RunEvidence


# The columns from which a section's table takes the whole row of a flow
# (layout.css, `.section-flow`); test_service_context holds the two to one.
ROW_COLUMNS = 4


@dataclass(frozen=True, slots=True)
class ServiceSection:
    """One band under a service: a heading, columns, and rows of cells, or
    the facts about one thing, each label beside its value.

    A table where it lists things, since workflow runs, deploys and changes
    are all a few named columns and a row each.
    """

    id: str
    label: str
    # Each column's heading, or the column whole where it says more (its kind, its hover).
    columns: tuple[str | TableColumn, ...] = ()
    records: tuple[tuple[Cell, ...], ...] = ()
    # Drawn in place of ``records`` as a list of facts (``{% facts items= %}``).
    facts: tuple[Kpi, ...] = ()
    # ``(label, text)`` shown read-only under a disclosure, for raw readouts.
    readouts: tuple[tuple[str, str], ...] = ()
    # The reading kinds whose records it lists, so a page leaves those out of
    # its Relationships rather than saying them twice.
    renders: tuple[str, ...] = ()
    # Reference rather than a glance: shown folded, its size in the heading.
    folded: bool = False
    # The way to everything the rows are the latest of, as the heading's
    # quiet link ("All runs").
    more_label: str = ""
    more_url: str = ""
    # Its table's (``DataTable``).
    below: tuple[RunEvidence | None, ...] = ()
    actions: tuple[tuple[PageAction, ...], ...] = ()
    # Audit events, drawn in place of ``records`` by the row the audit log
    # draws (``{% history_table %}``), who did each left out where ``hide_who``.
    history: tuple[HistoryLine, ...] = ()
    hide_who: bool = False
    # The read set (``derived_inputs``) it is drawn again from as a change to
    # it commits, while what it shows has yet to end; "" for none.
    follows: str = ""

    def __post_init__(self) -> None:
        if not PAGE_SECTION_ID.fullmatch(self.id):
            raise ValueError("ServiceSection id must be a valid page section id.")
        if not self.label.strip():
            raise ValueError("ServiceSection label must not be empty.")
        if self.below and len(self.below) != len(self.records):
            raise ValueError("ServiceSection below holds one entry for each record.")
        if self.actions and len(self.actions) != len(self.records):
            raise ValueError("ServiceSection actions holds one entry for each record.")

    @property
    def things(self) -> tuple[Any, ...]:
        """What its rows show, which its heading counts: of a history, each
        event, never the steps it folds."""

        if self.facts:
            return self.facts
        return self.history or self.records

    @property
    def counts(self) -> tuple[Any, ...] | None:
        """What its heading counts: its rows; the facts about one thing count nothing."""

        return None if self.facts else self.things

    @property
    def groups(self) -> tuple[HistoryGroup, ...]:
        """Its audit events as the one group of their table."""

        return (HistoryGroup(self.history),) if self.history else ()

    @property
    def spans_row(self) -> bool:
        """Whether it takes the whole row of the flow it is drawn in: a fold,
        or a table too wide to share one. A page writes these ahead of the
        short ones, which then collect to share rows. A column no row says
        anything in is not drawn, so it does not count."""

        said = sum(
            any(at < len(row) and not row[at].says_nothing for row in self.records) for at in range(len(self.columns))
        )
        return self.folded or bool(self.history) or said >= ROW_COLUMNS

    @property
    def table(self) -> DataTable:
        """Its table, each record a row with its open line and actions."""

        below = self.below or (None,) * len(self.records)
        actions = self.actions or ((),) * len(self.records)
        return DataTable(
            self.label,
            tuple(column if isinstance(column, TableColumn) else TableColumn(column) for column in self.columns),
            tuple(
                Row(cells, actions=done, evidence=evidence)
                for cells, evidence, done in zip(self.records, below, actions, strict=True)
            ),
        )


def sections_for(service) -> tuple[ServiceSection, ...]:
    """Every section that has something to say about this service."""

    project = projects_by_hostname().get(service.hostname)
    found = []
    for resolve in SECTIONS:
        section = resolve(service, project)
        if section is not None and section.things:
            found.append(section)
    return tuple(found)


def _repository_label(url: str) -> str:
    """``owner/name`` rather than the whole URL, which is mostly scheme."""

    path = urlparse(url).path.strip("/")
    return path or url


def _activity(service, _project) -> ServiceSection | None:
    """What has recently happened to the things behind this name.

    Audit entries name the object they changed, and the objects behind a service
    are its resources, so the tie is the key each already carries. Kept to the
    resources rather than the whole log: this answers "what changed here", not
    "what changed".
    """

    return recent_changes(record_timeline(*(claim.resource_key for claim in service.claims)), limit=6)


def recent_changes(
    of: QuerySet[AuditLog], *, limit: int, principal: Principal | None = None, label: str = "Recent changes"
) -> ServiceSection | None:
    """The latest audit entries ``of`` a record's story (``records.timeline``),
    as a section drawn as the audit log draws its rows; None when there are
    none. Every page that shows what changed on its thing asks it: a
    service's, a machine's of its declarations, and a record's
    (``{% record_history %}``), its ``label`` saying what ``of`` covers. Who
    did each is shown only to a ``principal`` who may read the audit log."""

    lines = history.recent(limit=limit, of=of)
    if not lines:
        return None
    return ServiceSection(
        id="activity",
        label=label,
        columns=tuple(heading for heading, _css in history.COLUMNS),
        records=(),
        history=tuple(lines),
        hide_who=principal is None or not principal.permits(Capability.READ_AUDIT_LOG),
    )


# The id of the section of a page's latest runs (``recent_work``).
RUNS_SECTION = "runs"


def recent_work(
    runs: Sequence[WorkRun], *, by_machine: bool, more_url: str, principal: Principal | None = None
) -> ServiceSection | None:
    """The latest ``runs`` as a section, each state in its word and tone; None when there are none.

    Who asked and the evidence are Runs' to show, so only a ``principal`` who
    may open Runs reads them here.
    """

    shows = principal is not None and principal_opens(principal, urls.resolve(reverse("jobs:list")).func)
    opens = (
        bool(runs and runs[0].url)
        and principal is not None
        and principal_opens(principal, urls.resolve(runs[0].url).func)
    )
    if principal is not None:
        runs = listed_with_actions(runs, principal)
    records = tuple(_run_record(run, by_machine=by_machine, opens=opens, shows=shows) for run in runs)
    if not records:
        return None
    return ServiceSection(
        id=RUNS_SECTION,
        label="Recent runs",
        columns=(
            ("Playbook", "State", "Started", "Duration", "Result", "By")
            if by_machine
            else ("Started", "Machines", "State", "Duration", "Result", "By")
        ),
        records=records,
        more_label="All runs",
        more_url=more_url,
        # The page or the Machines column names each run's machines.
        below=tuple(replace(run.evidence, machines_said=True) or None for run in runs) if shows else (),
        actions=tuple(run.actions for run in runs),
        follows=_following(runs),
    )


# The id of the section of a record's history (``operation_history``).
HISTORY_SECTION = "history"


def operation_history(runs: Sequence[WorkRun]) -> ServiceSection | None:
    """The operations that changed a record, newest first, each in the row a
    machine's page draws its runs in, its evidence beneath; None when none did."""

    if not runs:
        return None
    return ServiceSection(
        id=HISTORY_SECTION,
        label="History",
        columns=("Action", "State", "Started", "Duration", "Result", "By"),
        records=tuple((Cell(run.title), *_run_cells(run, shows=True)) for run in runs),
        below=tuple(run.evidence or None for run in runs),
        follows=_following(runs),
    )


def _following(runs: Sequence[WorkRun]) -> str:
    """The read set a list of ``runs`` is drawn again from while one has yet to end."""

    return "run" if any(run.live for run in runs) else ""


def _run_cells(run: WorkRun, *, shows: bool) -> tuple[Cell, ...]:
    """What a run's row says after what it was: its state, when it was asked,
    how long it took, how it ended, and who asked where its reader ``shows`` that."""

    return (
        Cell.state(run.word),
        Cell(when(run.created_at), muted=True),
        Cell(Span(timedelta(seconds=run.duration)) if run.duration is not None else ""),
        Cell(run.note),
        Cell(run.by.words if shows else ""),
    )


def _run_record(run: WorkRun, *, by_machine: bool, opens: bool, shows: bool) -> tuple[Cell, ...]:
    """One run's row, led by its link to its own page where its reader ``opens``
    it: by the playbook on a machine's page, else by when it was asked."""

    if by_machine:
        # Read without the run's page, the playbook leads to the command it is run through.
        return (Cell(run.title, run.url if opens else command_url(run.kind)), *_run_cells(run, shows=shows))
    state, _asked, *rest = _run_cells(run, shows=shows)
    # Its playbook is the page's, so a preview is said beside when it was asked.
    previewed = Cell(str(PREVIEW.title)) if run.preview else None
    asked = Cell(when(run.created_at), run.url if opens else "", parts=Listed(previewed))
    return (asked, machines_cell(run.evidence.hosts), state, *rest)


def machines_cell(hosts: Sequence[str]) -> Cell:
    """The machines a run acted on: the one by its link, several by name."""

    if len(hosts) == 1:
        return Cell.of(entity_link("machine", hosts[0]))
    return Cell(", ".join(hosts))


def _traffic(service) -> SummaryItem | None:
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
    return SummaryItem(
        str(dotted("Traffic", Span(timedelta(days=HOST_TRAFFIC_DAYS)))),
        counted(measured["pageviews"], "pageview"),
        detail=lines(counted(measured["visits"], "visit"), basis),
        icon="eye",
    )


# ----- Summary ---------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class SummaryItem:
    """One line of a service's summary: a label, a value, and what backs it,
    each part of that a line of its own under the value."""

    label: str
    # Its words, in their tone where they carry one (a ``Phrase``).
    value: str | Absent
    link: EntityLink | None = None
    detail: tuple[str, ...] = ()
    # What kind of fact it is, drawn as its tile: a symbol of static/img/icons.svg.
    icon: str = ""

    @property
    def tone(self) -> str:
        """The tone its words carry, as the answer states it beside them."""

        return words_and_tone(self.value)[1] if isinstance(self.value, str) else ""


def service_summary(service) -> tuple[SummaryItem, ...]:
    """What it is, where it runs, and whether it is healthy.

    Not the path: the path section follows at once and draws it hop by hop,
    so a one-line copy here would say it twice.
    """

    what = _what(service)
    return tuple(
        item
        for item in (
            SummaryItem(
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
            SummaryItem("What it is", what, icon="layers") if what else None,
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


def _where(path) -> SummaryItem:
    """Where a request for the name ends: another name, a reading, a machine, or unknown."""

    end = path.ends_at
    if path.redirects_to:
        return SummaryItem(
            "Where it runs",
            f"Redirects to {path.redirects_to}",
            entity_link("service", path.redirects_to),
        )
    if end is not None and end.step == "hq" and path.machine:
        # HQ's own name ends at HQ; where it runs is the machine HQ is on.
        return SummaryItem("Where it runs", path.machine, entity_link("machine", path.machine), lines(end.detail))
    if end is not None and end.step in ("served", "external", "origin", "hq"):
        return SummaryItem("Where it runs", f"{end.label} {end.name}".strip(), end.link, lines(end.detail))
    if path.machine:
        return SummaryItem(
            "Where it runs",
            path.machine,
            entity_link("machine", path.machine),
            _container_detail(path.machine, path.answers.container),
        )
    return SummaryItem("Where it runs", Unreadable("not found"), detail=lines(path.gaps[0] if path.gaps else ""))


def _container_detail(machine: str, container: str) -> tuple[str, ...]:
    """The container, and whether what it runs is current and safe."""

    if not container:
        return ()

    standing = standings_on(machine).get(container)
    return lines(f"Container {container}", standing.summary if standing else "")


def _certificate(path) -> SummaryItem | None:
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
    return SummaryItem(
        "Certificate",
        certificate.name,
        certificate.link,
        lines(certificate.issuer, certificate.left),
        icon="lock",
    )


def _project(service) -> SummaryItem | None:
    """The project that publishes it: where its code is, when it last moved,
    and what the GitHub App says is open or not yet deployed."""

    link = service.project_link
    if link is None:
        return None

    project = Project.objects.filter(slug=service.project["slug"]).only("repository_url", "last_push_at").first()
    repo = repository_for(project.repository_url) if project and project.repository_url else None
    parts = (
        *(
            _repository_detail(repo)
            or (_repository_label(project.repository_url) if project and project.repository_url else "",)
        ),
        say(t"pushed {when(pushed)}") if project and (pushed := last_push(project)) else "",
    )
    return SummaryItem("Project", service.project["name"], link, lines(*parts), icon="commit")


def _repository_detail(repo) -> tuple[str, ...]:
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
        if found is not None and self.read_from is not None and self.read_from.stale:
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
def _access(service, project) -> ServiceSection | None:
    return access(service, project)


def _worker(service, project) -> ServiceSection | None:
    return worker_sections.worker(service, project)


def _deployments(service, project) -> ServiceSection | None:
    return worker_sections.deployments(service, project)


SECTIONS: tuple[Callable[[object, object], ServiceSection | None], ...] = (
    _worker,
    _deployments,
    _access,
    _activity,
)


def page_parts(service: Any, request: Any) -> dict[str, Any]:
    """Each route with its parts, each part joined to its declaration and to
    what changing it would do: one row per part. With no path to walk (its
    records unread), what is declared is still the service: listed as parts on
    no path rather than nowhere."""

    routes = routes_for(service, request)
    found: dict[str, Any] = {"routes": routes, "route_parts": [(route, part_rows(service, route)) for route in routes]}
    if not routes:
        found["declared_parts"] = part_rows(service, Route("", ()))
    return found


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
        if not facet.present
        and (facet.observed or not facet.readings)
        and not (elsewhere and (facet.routes or facet.id == CERTIFICATE_FACET))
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
