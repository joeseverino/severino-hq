"""Each open Renovate pull request that moves an app's Compose pins, and the
apps a repository holds whether or not one is open.

Read from the GitHub App's ``github.repository`` reading, which keeps, for a
repository opted in to updates, each app's Compose files and each update's
images before and after as compose-go loads them (``github_compose.go``). A
pin joins to the containers it moves by the compose file that defines them
and their image, and the move is judged by the one judge every upgrade uses
(``upgrades.weigh``). Every page, the API and MCP read ``app_updates()``.
"""

from collections.abc import Callable, Iterable, Iterator, Mapping
from dataclasses import dataclass, field, replace
from datetime import datetime
from enum import StrEnum
from functools import cached_property
from typing import TYPE_CHECKING, Any

from hq.domains.control_plane.observations.github_pulls import PullRequestRecord, Unmergeable
from hq.domains.control_plane.provider_adapters.github import PROPOSAL_BRANCH

from .asks import IDLE, Standing
from .card_items import Answer
from .containers.image_findings import Aim, ranked
from .containers.running import Container, ImageStanding, aim_of, published_digest, running_containers, standing_of
from .containers.words import UPDATE_AVAILABLE, named
from .display_words import Code
from .entity_links import EntityLink
from .github_estate import CommitChecks, PullChecks, Repository, pull_checks, repositories, repository_for
from .images import ImageRef, later_in_line, version
from .instance_rows import Move
from .projection import projected, projection_scope, read_once
from .record_errors import Refused
from .tone import Phrase, Tone
from .ui import counted, ended
from .upgrades import Plan, fixes_said, plan_to, weigh
lazy from .action_links import Press
lazy from .app_release_runs import applied_at
lazy from .app_releases import commits_since
lazy from .app_update_approval import APPLY, APPROVE, apply_of, approval_of, merged_in, moves_in, opened_in
lazy from .app_update_flow import UPDATE
lazy from .app_update_open import OPEN, open_standing
lazy from .containers.findings import BY_HAND
lazy from .dependency_updates import last_run
lazy from .deploy_flow import deploy_from
lazy from .findings.model import Fact, opens
lazy from .labels import capfirst, dotted, lower_first, say, short_commit
lazy from .pages import PageAction
lazy from .sequence_steps import Lines, Sequence

if TYPE_CHECKING:
    from hq.domains.control_plane.models import WorkflowInstance
    from hq.domains.control_plane.observations.github import ComposeImage, Upgrade
    from hq.domains.control_plane.observations.public_registry import (
        DigestRecord,
        VulnerabilitiesRecord,
        Vulnerability,
    )

    from .dependency_updates import Branch
    from .workflow_contracts import ActionLink

# What an update's new pins bring of their own, as every page labels it.
BRINGS = "New vulnerabilities"


@dataclass(frozen=True, slots=True)
class Pin:
    """One service's image a pull request moves."""

    service: str
    # None where the line is new.
    before: ImageRef | None
    after: ImageRef
    # The digest the new pin names, as written or as its registry says its
    # tag names: what a scan reads. "" while neither says.
    digest: str
    # Its packages checked against OSV, None until they are.
    checked: VulnerabilitiesRecord | None
    # What its publisher attached to that digest, None until read.
    attested: DigestRecord | None = None

    @property
    def scanned(self) -> bool:
        return self.checked is not None

    @property
    def unlisted(self) -> bool:
        """Whether its publisher attached no package list, so no scan can check it."""

        return self.attested is not None and not self.attested.packages

    @property
    def said(self) -> str:
        """``v1.2.0 to v1.2.1``, or the new tag alone where the line is new."""

        return f"{self.before.said} to {self.after.tag}" if self.before else self.after.tag


@dataclass(frozen=True, slots=True)
class AppUpdate:
    """One open update of one app, and what it would change where it runs."""

    repository: str
    number: int
    url: str
    title: str
    # The pull request's head commit: what an approval is of.
    head: str
    # The branch it is from: under ``PROPOSAL_BRANCH`` for a fix HQ proposed.
    branch: str
    app: str
    pins: tuple[Pin, ...]
    containers: tuple[Container, ...]
    # Of what makes each moved container vulnerable, what its new pin is
    # clear of; and what the new pins bring of their own. Worst first.
    fixes: tuple[Vulnerability, ...]
    brings: tuple[Vulnerability, ...]
    # Its head's checks, as read and as GitHub told HQ since.
    checks: CommitChecks
    checks_said: PullChecks
    # What GitHub would refuse to merge it for as it stands, "" where it would not.
    unmergeable: Unmergeable
    # Whether its Compose files loaded at base and head with every image
    # resolved: otherwise its pins are read on GitHub alone.
    readable: bool
    # Whether HQ opened it from the repository itself, through Renovate's run
    # or its own proposal: its author is the login both open pull requests
    # as, HQ's GitHub App, and its head branch is the repository's own, never
    # a fork's.
    renovates: bool
    # Whether it merges into the repository's default branch, which the host
    # applies from.
    onto_default: bool
    # Whether every file it changes lies in the directory of an app it names,
    # None until HQ read its files: an approval may merge only an update that
    # touches its apps' files, so what HQ has not read never passes as in them.
    within_apps: bool | None
    # Each file it changes, as HQ read them, or None where HQ read none.
    files: tuple[str, ...] | None
    # Whether HQ read every file GitHub says it changes.
    whole: bool
    opened_at: datetime | None = None

    @property
    def label(self) -> str:
        return f"#{self.number}"

    @property
    def pull_request(self) -> str:
        """Its pull request, ``owner/name#number``: the subject of its way, one for every app and container it moves."""

        return f"{self.repository}#{self.number}"

    @property
    def scanned(self) -> bool:
        """Whether every new pin's packages were checked: until then, what it
        brings is not known. An update that moves no pin rebuilds on the host,
        from files no scan reads."""

        return self.readable and bool(self.pins) and all(pin.scanned for pin in self.pins)

    @property
    def publisher(self) -> str:
        """Who publishes what it moves to, as its source repository names them, or ""."""

        return next((item.standing.upstream for item in self.containers if item.standing.upstream), "")

    @property
    def fixes_said(self) -> Answer:
        return fixes_said(self.fixes) if self.fixes else Answer("None known")

    @property
    def fixes_counted(self) -> str:
        """What it fixes as a row's detail says it: ``fixes 2``, or ""."""

        return f"fixes {len(self.fixes)}" if self.fixes else ""

    @property
    def proposed(self) -> bool:
        """Whether it is a fix HQ proposed (``app_update_open.propose_fix``):
        an edit of its Compose file alone, moving no image."""

        return self.renovates and not self.pins and self.branch.startswith(PROPOSAL_BRANCH)

    @property
    def brings_said(self) -> Answer:
        # Its checks' own scan refused what it brings, as their refusal names it.
        if (known := self.checks_said.refused) is not None and known.found:
            return Answer(Phrase(known.counted, Tone.SERIOUS), each=known.found)
        if self.brings:
            counts = counted(len(self.brings), "serious vulnerability", "serious vulnerabilities")
            return Answer(Phrase(counts, Tone.SERIOUS), each=named(self.brings))
        if self.scanned:
            return Answer(Phrase("Nothing serious", Tone.GOOD))
        if self.proposed:
            return Answer(Phrase("None", Tone.GOOD), ("It changes only its Compose file",))
        if self.readable and not self.pins:
            return Answer(Phrase("Not checked", Tone.ATTENTION), ("It rebuilds on the host",))
        if any(pin.unlisted for pin in self.pins):
            publisher = self.publisher or "Its publisher"
            return Answer(Phrase("Can't check", Tone.ATTENTION), (f"{publisher} publishes no package list",))
        return Answer(Phrase("Not checked yet", Tone.ATTENTION), ("Its new image's packages are not read yet",))

    @property
    def evidence(self) -> tuple[Fact, ...]:
        """The update as a card's evidence: where it is open, each pin's move,
        and what it fixes and brings, each only where it has something to say."""

        brings = self.brings_said
        return (
            ("Pull request", EntityLink(f"{self.repository}{self.label}", self.url, external=True)),
            *(("Pin", pin.said) for pin in self.pins),
            *((("Fixes", self.fixes_said.short),) if self.fixes else ()),
            *(((BRINGS, brings.said),) if brings.tone != Tone.GOOD else ()),
        )

    @property
    def targets(self) -> tuple[str, ...]:
        """What it moves its app to, each pin as written; none
        where it moves no pin, and the pull request that brings it names the move."""

        return tuple(pin.after.reference() for pin in self.pins)

    def pin_of(self, item: Container) -> Pin | None:
        """The pin that moves ``item``."""

        return _pin_of(item, self.pins)


@projected
def app_updates() -> tuple[AppUpdate, ...]:
    """Every open update of an app, by repository and then newest first."""

    running = running_containers()
    # Where each container stands in the catalog, by the Compose files that define it.
    places: dict[str, set[int]] = {}
    for at, item in enumerate(running):
        for path in item.compose_files:
            places.setdefault(_tail(path), set()).add(at)
    found = []
    for _name, repository in sorted(repositories().items()):
        for pull in sorted(repository.update_pulls, key=lambda pull: -pull.number):
            for change in pull.apps or ():
                app = str(change.get("app") or "")
                files = {
                    _tail(path)
                    for path in (
                        *repository.compose,
                        *(each.path for each in pull.files or ()),
                    )
                    if _app(path) == app
                }
                if not any(_based_off(repository, files, image) for image in change.get("images") or ()):
                    held = {at for file in files for at in places.get(file, ())}
                    found.append(_update(repository, pull, change, [running[at] for at in sorted(held)]))
    return tuple(found)


def of_pull(pull_request: str) -> tuple[AppUpdate, ...]:
    """The update of each app the pull request ``owner/name#number`` moves, none where HQ reads it open no more."""

    return tuple(update for update in app_updates() if update.pull_request == pull_request)


def update_of(item: Container) -> AppUpdate | None:
    """The open update that moves ``item``, the smallest step where more than one does (``first_step``)."""

    return first_step(
        item, _moving().get(item.address, ()), lambda update: pin.after if (pin := update.pin_of(item)) else None
    )


@projected
def _moving() -> dict[str, list[AppUpdate]]:
    """The open updates that move each container, by its address."""

    found: dict[str, list[AppUpdate]] = {}
    for update in app_updates():
        for item in update.containers:
            found.setdefault(item.address, []).append(update)
    return found


def first_step[T](item: Container, moves: Iterable[T], target: Callable[[T], ImageRef | None]) -> T | None:
    """Of the moves offered ``item`` (a pull request's pin, the default
    branch's, a branch Renovate's run left), the one to the lowest version
    (``images.version``) it does not run yet, which its card offers:
    Renovate keeps a pin's major release on a branch of its own beside the
    smaller step, and the major is offered once the smaller one runs. A move
    to what it runs is applied, whatever a reading of GitHub or Renovate's
    report still names; one that names no image (a rebuild) stands."""

    left = [(image, move) for move in moves if (image := target(move)) is None or not _runs(item, image)]
    return min(left, key=lambda each: version(each[0].tag if each[0] else ""))[1] if left else None


@dataclass(frozen=True, slots=True)
class Managed:
    """The repository that holds a container's Compose files: the app whose
    directory holds them, and the file it runs from, as the repository names it."""

    repository: str
    app: str
    url: str
    file: str


def managed_by(item: Container) -> Managed | None:
    """The repository whose Compose files define ``item``, whether or not an
    update of it is open."""

    with projection_scope():
        held = _managed()
    return next((held[end] for end in map(_tail, item.compose_files) if end in held), None)


def managed_containers() -> list[tuple[Container, Managed]]:
    """Each running container whose app a repository holds, with that app (``managed_by``)."""

    return [(item, managed) for item in running_containers() if (managed := managed_by(item)) is not None]


@projected
def _managed() -> dict[str, Managed]:
    found: dict[str, Managed] = {}
    for name, repository in sorted(repositories().items()):
        for path in repository.compose:
            found.setdefault(_tail(path), Managed(name, _app(path), str(repository.url), path))
    return found


def composed(files: tuple[str, ...], service: str) -> ComposeImage | None:
    """``service`` of the Compose files ``files``, as the repository HQ reads
    that holds them declares it on its default branch; None where none does."""

    with projection_scope():
        held = _composed()
    return next((held[at] for path in files if (at := (_tail(path), service)) in held), None)


@projected
def _composed() -> dict[tuple[str, str], ComposeImage]:
    return {
        (_tail(str(each.get("path") or "")), str(each.get("service") or "")): each
        for repository in repositories().values()
        for each in repository.compose_images or ()
    }


# The names Compose looks for by itself, its own first choice leading
# (https://docs.docker.com/compose/intro/compose-application-model/#the-compose-file).
_DEFAULT_FILES = ("compose.yaml", "compose.yml", "docker-compose.yaml", "docker-compose.yml")


def _tail(path: str) -> str:
    """A Compose file as its app's directory and its name, ``<app>/<file>``:
    where a repository's path and a machine's meet. Every name Compose looks
    for by itself is one, since a machine keeps the old one until its app's
    next release."""

    *folder, name = path.rsplit("/", 2)[-2:]
    return "/".join((*folder, _DEFAULT_FILES[0] if name in _DEFAULT_FILES else name))


def _app(path: str) -> str:
    return _tail(path).partition("/")[0]


def _based_off(repository: Repository, files: set[str], image: Mapping[str, Any]) -> bool:
    """Whether the pull request moves ``image`` from a pin its repository's
    default branch has moved off since: behind its base, it moves nothing
    until Renovate rebases or closes it. A service it adds, or one the head
    holds no image for, is judged by nothing here."""

    before = ImageRef.parse(str(image.get("before") or ""))
    held = tuple(_at_head(repository, files, str(image.get("service") or "")))
    return (
        before is not None
        and bool(held)
        and not any(each.name == before.name and _same(each, before.tag, before.digest) for each in held)
    )


def _update(
    repository: Repository,
    pull: PullRequestRecord,
    change: Mapping[str, Any],
    held: list[Container],
) -> AppUpdate:
    pins = tuple(
        _pin(str(image.get("service") or ""), ImageRef.parse(str(image.get("before") or "")), after)
        for image in change.get("images") or ()
        if (after := ImageRef.parse(str(image.get("after") or ""))) is not None
    )
    moved = tuple(item for item in held if not pins or _pin_of(item, pins))
    fixes: dict[str, Vulnerability] = {}
    brings: dict[tuple[str, str], Vulnerability] = {}
    for item in moved:
        pin = _pin_of(item, pins)
        if pin is None:
            continue
        if (aim := aim_of(item.standing, pin.after.reference(pin.digest))) is None:
            continue
        fixed, brought = weigh(item.standing, aim.tag, aim.advisories, aim.checked)
        for each in fixed:
            fixes.setdefault(each.id, each)
        for each in brought:
            brings.setdefault((each.id, each.package), each)
    changed, checks = pull.files, CommitChecks.of(pull)
    named = {str(each.get("app") or "") for each in pull.apps or ()}
    return AppUpdate(
        repository=repository.name,
        number=pull.number,
        url=pull.url,
        title=pull.title,
        head=pull.head,
        branch=pull.branch,
        app=str(change.get("app") or ""),
        pins=pins,
        containers=moved,
        fixes=ranked(fixes.values()),
        brings=ranked(brings.values()),
        checks=checks,
        checks_said=pull_checks(pull),
        unmergeable=pull.unmergeable(checks.state),
        opened_at=pull.created_at,
        readable=bool(change.get("read")),
        renovates=bool(repository.updater)
        and pull.author == repository.updater
        and pull.head_repository.casefold() == repository.name.casefold(),
        onto_default=bool(repository.default_branch) and pull.base_branch == repository.default_branch,
        within_apps=None if changed is None else all(each.app in named for each in changed),
        files=None if changed is None else tuple(each.path for each in changed),
        whole=changed is not None and len(changed) == pull.changed_files,
    )


def _pin(service: str, before: ImageRef | None, after: ImageRef) -> Pin:
    digest = published_digest(after)
    target = standing_of(after.reference(digest)) if digest else None
    return Pin(service, before, after, digest, target.checked if target else None, target.attested if target else None)


def _pin_of(item: Container, pins: tuple[Pin, ...]) -> Pin | None:
    """The pin that moves ``item``: of its image, and of its service where both say one."""

    service = item.service
    name = item.standing.image.name
    for pin in pins:
        names = {pin.after.name, *((pin.before.name,) if pin.before else ())}
        if name in names and (not pin.service or not service or pin.service == service):
            return pin
    return None


class UpdateKind(StrEnum):
    """Where an app's newer release stands on its way to where it runs."""

    # A pull request moves it.
    OPEN = "open"
    # Its repository's default branch pins it, and the container runs the pin before.
    MERGED = "merged"
    # Renovate's last finished run left a branch for its image: held with no
    # pull request, or with the one that run opened.
    HELD = "held"
    # A repository holds its app, but not the Compose file it runs from.
    UNMATCHED = "unmatched"
    # No connected repository has its Compose files: a person moves it.
    BY_HAND = "by_hand"
    # The repository that builds its image deploys it, and its default branch is past production.
    DEPLOYS = "deploys"


@dataclass(frozen=True, slots=True)
class UpdateAction:
    """The one press a state offers: its command, and the route arguments it posts to."""

    capability: str
    target: Mapping[str, str] = field(default_factory=dict)
    # The update's identity its press files its work under (``UPDATE``), "" for a press no step files.
    instance: str = ""

    @property
    def remedy(self) -> Press:
        if self.instance:
            return UPDATE.pressing(self.instance, self.capability, self.target, posted=True)
        return Press(self.capability, self.target)

    def control(self, back: str) -> PageAction | None:
        """Its control, drawn unusable with its capability's reason while the press would be refused."""

        named = UPDATE.naming(self.instance) if self.instance else {}
        return PageAction.of(Press(self.capability, self.target, {"next": back, **named}), primary=True)


@dataclass(frozen=True, slots=True)
class Approval:
    """Whether a state's press is held back, as its page, its finding and its
    record each show it: why (``held``, None when it is offered), and what the
    press does when it is."""

    held: Refused | None = None
    said: str = ""
    # What clears what holds it, in the few words of its step's control (``Do.label``).
    clears: str = ""
    # Held because no one adopted playbook applies it: the Playbooks page's step.
    adopt: bool = False
    # Held because a machine it runs on refuses the login its run plays as:
    # that machine's finding's step.
    login: bool = False
    # The run that shows why, where one holds it back (its checks).
    run: ActionLink | None = None
    # Held by what waits on someone outside (a fixed image), so nothing is
    # anyone's here until its pull request's head moves: no finding raises it.
    waits: bool = False


@dataclass(frozen=True)
class Placed:
    """Which update a container has, what was found there and the way it is on (``placed``)."""

    kind: UpdateKind
    # The image it moves to, None where its update names none.
    to: ImageRef | None = None
    # The open pull request that moves it.
    update: AppUpdate | None = None
    # The repository whose default branch, or Renovate's branch of it, moves it.
    managed: Managed | None = None
    # Renovate's branch of it, where it is held.
    branch: Branch | None = None
    # The repository that holds its app but not the file it runs from, and why HQ can't match the two.
    unmatched: tuple[str, str] = ("", "")
    # The subject its way is keyed by, one for every container one change moves.
    way: str = ""
    # The open instance whose work moves it, None before any is filed.
    row: WorkflowInstance | None = None

    @property
    def target(self) -> str:
        """The tag it moves to, which every row and its size name: the pin Renovate
        offers, else the newest release a person would move to; "" where it names none."""

        return Code(self.to.tag) if self.to is not None else ""


@dataclass(frozen=True)
class UpdateState(Placed):
    """Where one container's update stands, and the one thing to do about it,
    as its finding, the queue and its page all say it (``update_state``)."""

    # Why it stands there, in one sentence.
    words: str = ""
    # The press it stands on, offered while nothing holds it back.
    action: UpdateAction | None = None
    approval: Approval = Approval()
    # How its pull request stands before Renovate opened it: its last Open
    # PR (``app_update_open.open_standing``), else what Renovate waits for.
    pull: Standing | None = None
    # The plan for the move it offers, None where it offers none HQ can weigh.
    plan: Plan | None = None
    # A later release in the target's line (``images.later_in_line``), its row's second fact.
    later: str = ""
    # Where its step is taken while it offers no press: the plan of a move
    # a person makes, the deploy of an image its repository deploys.
    step: ActionLink | None = None
    # What it moves its app from and to (``move_of``).
    move: Move = field(default_factory=lambda: Move(what=""))

    @property
    def later_said(self) -> str:
        """Its later release as every row and band says it, "" where there is none."""

        return say(t"{Code(self.later)} available") if self.later else ""

    @property
    def yours(self) -> UpdateAction | None:
        """Its press while its way offers the person a step (``Sequence.yours``),
        held back or not; None while work stands (``working``)."""

        return self.action if self.flow.yours else None

    @property
    def offered(self) -> UpdateAction | None:
        """Its press, while it is the person's (``yours``) and nothing holds it back."""

        return None if self.approval.held else self.yours

    def control(self, back: str) -> PageAction | None:
        """The control a page draws for its press while it is the person's,
        unusable with its reason while something holds it back; else the
        page its step is taken on (``step``)."""

        if press := self.yours:
            return press.control(back)
        return PageAction.of(self.step) if self.step else None

    @property
    def unoffered(self) -> str:
        """Why it offers no step: what holds it back, else where its way stands, else its words."""

        if self.approval.held:
            return self.approval.held.said
        return ended(self.lines.claim) if self.lines is not None else self.words

    @property
    def working(self) -> Standing | None:
        """How the step HQ or a provider holds stands while that work is under
        way, linked to its run; None while it is not."""

        return self.lines.under_way if self.lines is not None else None

    def behind(self, item: Container) -> bool:
        """Whether ``item`` runs a release before the one this update moves it
        to: behind its default branch, where that is still what its work brought there."""

        return behind(item) and self.row is not None and merged_in((self.row,), item) is not None

    @property
    def workflow(self) -> bool:
        """Whether HQ moves it through its steps; a person moves any other by hand."""

        return self.kind in (UpdateKind.OPEN, UpdateKind.MERGED, UpdateKind.HELD)

    @cached_property
    def flow(self) -> Sequence:
        """Its way to running, step by step (``app_update_flow.UPDATE``), read once."""

        return UPDATE.of(self, self.way)

    @property
    def opens(self) -> ActionLink:
        """What opens its workflow's page (``SequenceSpec.opens``)."""

        return UPDATE.opens(self.way)

    @cached_property
    def lines(self) -> Lines | None:
        """Its way as a finding speaks of it, by the step it stands at (``SequenceSpec.lines``)."""

        return UPDATE.lines(self.flow)


def _found(item: Container) -> Placed | None:
    """Which update ``item`` has and what it moves it to, the one walk of the
    places an update is read from: an open pull request, its image's own
    repository ahead of production, no repository holding its Compose files,
    its default branch's head, then the branch Renovate holds. None where a
    repository manages it and Renovate offers nothing. Read apart from the rest
    of its state, since what its image's standing judges reads it (``ImageFindings.aim``)."""

    with projection_scope():
        return read_once(f"app_updates.found:{item.address}", lambda: _walked(item))


def _walked(item: Container) -> Placed | None:
    if (update := update_of(item)) is not None:
        pin = update.pin_of(item)
        return Placed(UpdateKind.OPEN, replace(pin.after, digest=pin.digest) if pin else None, update=update)
    standing = item.standing
    if _ahead(standing):
        return Placed(UpdateKind.DEPLOYS)
    if (managed := managed_by(item)) is None:
        newest = replace(standing.image, tag=standing.newer[0], digest="") if standing.newer else None
        if (unmatched := _unmatched(item)) is not None:
            return Placed(UpdateKind.UNMATCHED, newest, unmatched=unmatched)
        return Placed(UpdateKind.BY_HAND, newest)
    if behind(item):
        return Placed(UpdateKind.MERGED, _pinned_at_head(item, _holding(managed)), managed=managed)
    if (held := held_of(item)) is not None:
        branch, upgrade = held
        return Placed(UpdateKind.HELD, _offered(upgrade), managed=managed, branch=branch)
    return None


def placed(item: Container, among: Iterable[WorkflowInstance] | None = None) -> Placed | None:
    """Which update ``item``'s is, and its way, the same for every container
    one change moves: by the open instance ``among`` these (every one for
    None) that moves it, else its pull request, its app once merged,
    Renovate's branch while it holds one, or its container. None for none."""

    if (found := _found(item)) is None:
        return None
    row, way, managed = None, item.address, found.managed
    if found.update is not None:
        row = opened_in(UPDATE.open().values() if among is None else among, found.update)
        way = found.update.pull_request
    elif managed is not None and found.branch is not None:
        way = f"{managed.repository}@{found.branch.branch}"
    elif managed is not None:
        row = merged_in(UPDATE.open().values() if among is None else among, item)
        way = f"{managed.repository}:{managed.app}"
    return replace(found, way=row.key if row is not None else way, row=row)


def update_state(item: Container) -> UpdateState | None:
    """Where ``item``'s update stands: decided here alone, from the open pull
    request, its repository's default branch, Renovate's last run and the
    playbook that applies it, so no page and no finding decide it twice.
    None for a container a repository manages that Renovate offers nothing:
    a release its rules hold back is no update. Read once per projection."""

    with projection_scope():
        return read_once(
            f"app_updates.update_state:{item.address}",
            lambda: state_as(item, stands) if (stands := placed(item)) is not None else None,
        )


def _move(item: Container, stands: Placed) -> Move:
    """What ``stands`` moves ``item`` to: as its instance carries it, else as its reading says now."""

    update, managed = stands.update, stands.managed
    app = update.app if update else managed.app if managed else ""
    for move in moves_in(stands.row) if stands.row is not None else ():
        if move.what == app and (not move.pin or move.after == stands.target):
            return move
    head = update.head if update else head_of(managed.repository) if managed else ""
    return move_of(item, app, stands.target, head)


def move_of(item: Container | None, app: str, pin: str, commit: str, url: str = "") -> Move:
    """``app`` moved from what ``item`` runs to the release ``pin`` names,
    or, for an image its host builds, to ``commit``: said here alone, so a
    container, its finding and its workflow name one move."""

    if pin:
        ref = ImageRef.parse(pin)
        before = (item.standing.tag or item.standing.image.short) if item is not None else ""
        return Move(what=app, before=before, after=ref.tag if ref is not None and ref.tag else pin, pin=pin, url=url)
    before = applied_at(item.machine.name, app) if item is not None and app else ""
    return Move(what=app, before=short_commit(before) if before else "", after=short_commit(commit) if commit else "")


def head_of(repository: str) -> str:
    """The commit at the head of ``repository``'s default branch, "" while none is read."""

    held = repository_for(repository)
    return held.head.get("sha", "") if held is not None else ""


def state_as(item: Container, stands: Placed) -> UpdateState:
    """Where ``item``'s update stands, as the one ``stands`` says it is."""

    update, managed, branch, plan = stands.update, stands.managed, stands.branch, plan_for(item)
    later = later_in_line(stands.target, item.standing.newer)
    state = UpdateState(**vars(stands), plan=plan, later=later, move=_move(item, stands))
    if update is not None:
        seen = {"repository": update.repository, "number": str(update.number), "head_sha": update.head}
        return replace(
            state,
            words=ended(f"Fixes {lower_first(update.fixes_said.short)}") if update.fixes else "",
            action=UpdateAction(APPROVE, seen, stands.way),
            approval=approval_of(update),
        )
    if stands.kind == UpdateKind.DEPLOYS:
        built = item.standing
        deployed = built.repository.default_branch or "its branch"
        return replace(
            state,
            words=ended(f"{capfirst(deployed)} is ahead of production"),
            approval=Approval(
                Refused(ended(f"Deploy {deployed} from {built.repository.name}")),
                clears="Deploy it through its release",
            ),
            step=deploy_from(built.repository.name),
        )
    if stands.kind == UpdateKind.UNMATCHED:
        holder, why = stands.unmatched
        return replace(
            state,
            words=ended(f"HQ can't match it to the Compose files in {holder}"),
            approval=Approval(Refused(why), clears="Match its Compose files"),
        )
    if managed is None:
        return replace(state, words=BY_HAND, step=_planned(item, plan))
    app = {"repository": managed.repository, "app": managed.app}
    if branch is None:
        head = head_of(managed.repository)
        return replace(
            state,
            words=ended(f"Merged in {managed.repository}, not applied"),
            action=UpdateAction(APPLY, {**app, "head_sha": head}, stands.way),
            approval=apply_of(managed.repository, head, merged_of(managed.repository, managed.app)),
        )
    said = ended(f"Asks Renovate to open a pull request from {branch.branch}")
    if branch.held:
        words = ended(f"Renovate is holding its branch {branch.until}")
        waits = Standing(IDLE, str(dotted(capfirst(branch.until), said)), word="Held by Renovate")
    else:
        words, waits = ended(f"Renovate opened pull request #{branch.pull_request}"), None
    return replace(
        state,
        words=words,
        action=UpdateAction(OPEN, app),
        approval=Approval(said=said),
        pull=open_standing(managed.repository, branch) or waits,
    )


def held_of(item: Container) -> tuple[Branch, Upgrade] | None:
    """The branch the last finished run of ``item``'s repository left for its
    image, held or with the pull request that run opened, and the upgrade
    that moves it: matched by the image the upgrade names in the Compose file
    ``item`` runs from, the smallest step where there are more
    (``first_step``)."""

    managed = managed_by(item)
    run = last_run(managed.repository) if managed is not None else None
    if run is None:
        return None
    tails = set(map(_tail, item.compose_files))
    name = item.standing.image.name
    return first_step(
        item,
        (
            (branch, upgrade)
            for branch in run.branches
            if branch.held or (branch.pull_request is not None and branch.result == OPENED)
            for upgrade in branch.upgrades
            if _tail(upgrade.file) in tails and (image := ImageRef.parse(upgrade.image)) and image.name == name
        ),
        lambda held: _offered(held[1]),
    )


# Renovate's result for a branch whose pull request its run opened.
OPENED = "pr-created"


def _offered(upgrade: Upgrade) -> ImageRef | None:
    """The image ``upgrade`` moves to, pinned to its digest where Renovate names one."""

    named = ImageRef.parse(upgrade.image)
    return replace(named, tag=upgrade.tag, digest=upgrade.digest) if named is not None else None


def _planned(item: Container, plan: Plan | None) -> ActionLink | None:
    """The plan of the move a person makes, on its container's page, which
    HQ draws only for a container it watches."""

    return opens(plan.upgrade_said, f"{item.url}#upgrade") if plan is not None and item.running.watcher else None


def _ahead(standing: ImageStanding) -> bool:
    """Whether a repository HQ reads deploys ``standing``'s image, and its
    default branch is past what production runs (``ImageStanding.update_state``)."""

    repository = standing.repository
    return repository is not None and not standing.built_here and not standing.newer and bool(repository.undeployed)


# The kinds whose update a pulled image's registry decides: no repository
# moves it, or the one that builds it deploys it.
_REGISTRY = frozenset({UpdateKind.BY_HAND, UpdateKind.UNMATCHED, UpdateKind.DEPLOYS})


def has_update(item: Container) -> bool:
    """Whether ``item`` has an update, as its row (``update_said``), its
    finding and every count of updates say it: for a pulled image no
    repository moves, or one its repository deploys, what its standing says
    (``ImageStanding.update_state``); for any other, a pull request, a merge
    or a branch Renovate holds for it."""

    if (state := update_state(item)) is None:
        return False
    if not item.standing.built_here and state.kind in _REGISTRY:
        return item.standing.update_state == UPDATE_AVAILABLE
    return state.workflow


def update_said(item: Container) -> Phrase:
    """``item``'s update in the words its row and its page say, in attention
    exactly where ``has_update`` counts it: for a pulled image no repository
    moves, its standing's; for one Renovate moves, the tag it offers, since
    its row and page already say the tag it runs; for any other, its update
    state's move or its words, and up to date where it has none."""

    state = update_state(item)
    if state is None:
        return Phrase("Up to date", Tone.GOOD)
    if not item.standing.built_here and state.kind in (UpdateKind.BY_HAND, UpdateKind.UNMATCHED):
        return item.standing.update_said
    if not item.standing.built_here and state.target:
        return Phrase(state.target, Tone.ATTENTION)
    return Phrase(state.move.said or state.words, Tone.ATTENTION if has_update(item) else "")


def update_aim(address: str) -> Aim | None:
    """The release the update of the container at ``address`` moves it to
    (``update_target``): what its image's standing judges every fix and
    names every version against. None where no update names one."""

    with projection_scope():
        item = _running_at().get(address)
        return aim_of(item.standing, update_target(item)) if item is not None else None


@projected
def _running_at() -> dict[str, Container]:
    return {item.address: item for item in running_containers()}


def update_target(item: Container) -> str:
    """The image ``item``'s update moves it to (``_found``), as a reference; "" where it names none."""

    found = _found(item)
    return found.to.reference() if found is not None and found.to is not None else ""


def plan_for(item: Container) -> Plan | None:
    """The plan for the one move ``item``'s update offers (``update_state``):
    the pin its pull request or its default branch names, else the newest
    release published, so the move a card titles is the one whose risk it says."""

    return read_once(f"app_updates.plan:{item.address}", lambda: plan_to(item, update_target(item)))


def of_app(repository: str, app: str) -> tuple[Container, ...]:
    """The containers of ``app``, whose Compose files ``repository`` holds."""

    return tuple(
        item for item, managed in managed_containers() if (managed.repository, managed.app) == (repository, app)
    )


def merged_of(repository: str, app: str) -> tuple[Container, ...]:
    """The containers of ``app`` that run a pin before the one its repository's default branch holds."""

    return merged_apps(repository).get(app, ())


@projected
def merged_apps(repository: str) -> dict[str, tuple[Container, ...]]:
    """The containers that run a pin before the one ``repository``'s default branch holds, by their app."""

    found: dict[str, tuple[Container, ...]] = {}
    for item, managed in managed_containers():
        if managed.repository == repository and behind(item):
            found[managed.app] = (*found.get(managed.app, ()), item)
    return found


def behind(item: Container) -> bool:
    """Whether ``item`` runs behind its repository's default branch: its head
    pins another image, or, for an image built on its host, a commit since
    the revision its machine last released the app at changed the app's directory."""

    if (managed := managed_by(item)) is None:
        return False
    repository = _holding(managed)
    if _pinned_at_head(item, repository) is not None:
        return True
    applied = applied_at(item.machine.name, managed.app)
    if not item.standing.built_here or not applied or not repository.history:
        return False
    since = commits_since(repository, applied, repository.history[0]["sha"])
    return any(managed.app in each.get("apps", ()) for each in since)


def _holding(managed: Managed) -> Repository:
    held = repository_for(managed.repository)
    assert held is not None  # noqa: S101 - named from the repositories read
    return held


def merged_as(item: Container) -> tuple[str, str]:
    """What its repository's default branch moves ``item`` to: the pin its
    head holds as written, "" where none does, and then the newest commit
    that changed the directory of an app built on its host; "" for each where no repository holds it."""

    if (managed := managed_by(item)) is None:
        return "", ""
    repository = _holding(managed)
    if (pinned := _pinned_at_head(item, repository)) is not None:
        return pinned.reference(), ""
    if not item.standing.built_here:
        return "", ""
    return "", next((each["sha"] for each in repository.history if managed.app in each.get("apps", ())), "")


def _pinned_at_head(item: Container, repository: Repository) -> ImageRef | None:
    """The image the default branch's head pins for ``item``, where it is not what runs."""

    service = item.service
    held = _at_head(repository, set(map(_tail, item.compose_files)), service)
    return first_step(item, (each for each in held if each.name == item.standing.image.name), lambda each: each)


def _at_head(repository: Repository, tails: set[str], service: str) -> Iterator[ImageRef]:
    """The images the default branch's head pins in the Compose files
    ``tails``, for ``service`` where both say one, in the order it declares them."""

    pins = _head_pins(repository)
    for _at, pinned_service, pinned in sorted(
        (each for tail in tails for each in pins.get(tail, ())), key=lambda each: each[0]
    ):
        if not (service and pinned_service and pinned_service != service):
            yield pinned


def _head_pins(repository: Repository) -> dict[str, list[tuple[int, str, ImageRef]]]:
    """The images the default branch's head pins, by their Compose file's
    tail, each with its place among them and its service: parsed once per
    repository in a projection, however many containers ask of it."""

    def index() -> dict[str, list[tuple[int, str, ImageRef]]]:
        found: dict[str, list[tuple[int, str, ImageRef]]] = {}
        for at, each in enumerate(repository.compose_images or ()):
            if (pinned := ImageRef.parse(str(each.get("image") or ""))) is not None:
                found.setdefault(_tail(str(each.get("path") or "")), []).append(
                    (at, str(each.get("service") or ""), pinned)
                )
        return found

    return read_once(f"app_updates.head_pins:{repository.name}", index)


def _runs(item: Container, image: ImageRef) -> bool:
    """Whether ``item`` runs ``image``."""

    return _same(image, item.standing.tag, item.standing.digest)


def _same(image: ImageRef, tag: str, digest: str) -> bool:
    """Whether ``image`` names the release ``tag`` and ``digest`` do: its tag,
    and its digest where both name one."""

    return image.tag == tag and not (image.digest and digest and image.digest != digest)


def _unmatched(item: Container) -> tuple[str, str] | None:
    """The repository that holds ``item``'s app without the Compose file it
    runs from, and why HQ can't match the two; None where none holds it."""

    files = item.compose_files
    apps = {_app(path) for path in files} or {item.running.stack or item.running.name}
    for name, repository in sorted(repositories().items()):
        if held := next((path for path in repository.compose if _app(path) in apps), ""):
            if files:
                return name, ended(f"It holds {held}, and {item.machine.name} runs it from {files[0]}")
            return name, ended(
                f"HQ has not read the Compose files this container runs from, so it cannot match them to {held}"
            )
    return None
