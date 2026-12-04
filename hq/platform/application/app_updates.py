"""Each open Renovate pull request that moves an app's Compose pins, and the
apps a repository holds whether or not one is open.

Read from the GitHub App's ``github.repository`` reading, which keeps, for a
repository opted in to updates, each app's Compose files and each update's
images before and after as compose-go loads them (``github_compose.go``). A
pin joins to the containers it moves by the compose file that defines them
and their image, and the move is judged by the one judge every upgrade uses
(``upgrades.weigh``). Every page, the API and MCP read ``app_updates()``.
"""

from collections.abc import Mapping
from dataclasses import dataclass, field
from enum import StrEnum
from typing import TYPE_CHECKING, Any

from django.utils.text import capfirst

from hq.domains.control_plane.observations.github import REPOSITORY_KINDS, Checks, PullRequestRecord

from .action_links import READ_NOW_CAPABILITY
from .card_items import Answer
from .containers.image_findings import ranked
from .containers.running import Container, containers, published_digest, standing_of
from .containers.words import UPDATE_AVAILABLE, named
from .entity_links import EntityLink
from .github_estate import PullCheck, PullChecks, Repository, pull_check_runs, pull_checks, repositories
from .images import ImageRef
from .projection import projection_scope, read_once
from .tone import Phrase, Tone
from .ui import counted, ended
from .upgrades import Plan, fixes_said, plan_to, weigh
lazy from .app_update_approval import (
    APPLY,
    APPROVE,
    Approval,
    applied_at,
    apply_of,
    apply_target,
    approval_of,
    approve_target,
    update_id,
)
lazy from .app_update_flow import UPDATE, merge_unread
lazy from .app_update_open import OPEN, open_standing, open_target
lazy from .asks import IDLE, Standing
lazy from .containers.findings import BY_HAND
lazy from .dependency_updates import last_run
lazy from .findings.model import Fact
lazy from .findings.steps import Does
lazy from .labels import dotted, lower_first
lazy from .pages import PageAction, command_reach
lazy from .sequences import Sequence

if TYPE_CHECKING:
    from .automation_runs import HeldWords
    from .dependency_updates import Branch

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
    checked: Mapping[str, Any] | None
    # What its publisher attached to that digest, None until read.
    attested: Mapping[str, Any] | None = None

    @property
    def scanned(self) -> bool:
        return self.checked is not None

    @property
    def unlisted(self) -> bool:
        """Whether its publisher attached no package list, so no scan can check it."""

        return self.attested is not None and not self.attested.get("packages")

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
    app: str
    pins: tuple[Pin, ...]
    containers: tuple[Container, ...]
    # Of what makes each moved container vulnerable, what its new pin is
    # clear of; and what the new pins bring of their own. Worst first.
    fixes: tuple[Mapping[str, Any], ...]
    brings: tuple[Mapping[str, Any], ...]
    checks: Checks | None
    # What its update run said it could not update, while its checks fail.
    artifact_problem: tuple[str, ...]
    # Whether its Compose files loaded at base and head with every image
    # resolved: otherwise its pins are read on GitHub alone.
    readable: bool
    # Whether HQ's update run opened it from the repository itself: its author
    # is the login the run opens pull requests as, and its head branch is
    # the repository's own, never a fork's.
    renovates: bool
    # Whether every file it changes lies in the directory of an app it names.
    within_apps: bool
    # Whether HQ read every file GitHub says it changes.
    whole: bool
    # Each check on its head as its last run stands, or as GitHub told HQ
    # since (``github_estate.pull_check_runs``).
    check_runs: tuple[PullCheck, ...] = ()

    @property
    def label(self) -> str:
        return f"#{self.number}"

    @property
    def scanned(self) -> bool:
        """Whether every new pin's packages were checked: until then, what it
        brings is not known. An update that moves no pin rebuilds on the host,
        from files no scan reads."""

        return self.readable and bool(self.pins) and all(pin.scanned for pin in self.pins)

    @property
    def checks_said(self) -> PullChecks:
        return pull_checks(self.checks, self.artifact_problem)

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
    def brings_said(self) -> Answer:
        if self.brings:
            counts = counted(len(self.brings), "serious vulnerability", "serious vulnerabilities")
            return Answer(Phrase(counts, Tone.SERIOUS), named(self.brings))
        if self.scanned:
            return Answer(Phrase("Nothing serious", Tone.GOOD))
        if self.readable and not self.pins:
            return Answer(Phrase("Not checked", Tone.ATTENTION), ("It rebuilds on the host",))
        if any(pin.unlisted for pin in self.pins):
            publisher = self.publisher or "Its publisher"
            return Answer(Phrase("Can't check", Tone.ATTENTION), (f"{publisher} publishes no package list",))
        return Answer(Phrase("Not checked yet", Tone.ATTENTION), ("Its new image's packages are not read yet",))

    @property
    def evidence(self) -> tuple[Fact, ...]:
        """The update as a card's evidence: where it is open, each pin's move,
        and what it fixes and brings."""

        return (
            ("Pull request", EntityLink(f"{self.repository}{self.label}", self.url, external=True)),
            *(("Pin", pin.said) for pin in self.pins),
            ("Fixes", self.fixes_said.short),
            (BRINGS, self.brings_said.said),
        )

    @property
    def targets(self) -> tuple[str, ...]:
        """What it moves its app to, each pin as written (``update_id``); none
        where it moves no pin, and the commit that brings it names the move."""

        return tuple(_reference(pin.after) for pin in self.pins)

    def moves(self, item: Container) -> bool:
        return any(each.address == item.address for each in self.containers)

    def pin_of(self, item: Container) -> Pin | None:
        """The pin that moves ``item``."""

        return _pin_of(item, self.pins)


def app_updates() -> tuple[AppUpdate, ...]:
    """Every open update of an app, by repository and then newest first."""

    with projection_scope():
        return read_once("app_updates.app_updates", _app_updates)


def update_of(item: Container) -> AppUpdate | None:
    """The open update that moves ``item``, the newest when more than one does."""

    return next((update for update in app_updates() if update.moves(item)), None)


@dataclass(frozen=True, slots=True)
class Managed:
    """The repository that holds a container's Compose files."""

    repository: str
    app: str
    url: str


def managed_by(item: Container) -> Managed | None:
    """The repository whose Compose files define ``item``, whether or not an
    update of it is open."""

    with projection_scope():
        held = read_once("app_updates.managed", _managed)
    return next((held[end] for end in map(_tail, item.compose_files) if end in held), None)


def _managed() -> dict[str, Managed]:
    found: dict[str, Managed] = {}
    for name, repository in sorted(repositories().items()):
        for path in repository.compose:
            found.setdefault(_tail(path), Managed(name, _app(path), str(repository.url)))
    return found


def builds(files: tuple[str, ...], service: str) -> bool:
    """Whether a repository HQ reads declares ``service`` of the Compose files
    ``files`` as one that builds its image on its host."""

    with projection_scope():
        built = read_once("app_updates.builds", _builds)
    return any((_tail(path), service) in built for path in files)


def _builds() -> frozenset[tuple[str, str]]:
    return frozenset(
        (_tail(str(each.get("path") or "")), str(each.get("service") or ""))
        for repository in repositories().values()
        for each in repository.compose_images or ()
        if each.get("build")
    )


def _tail(path: str) -> str:
    """A Compose file as its app's directory and its name, ``<app>/<file>``:
    where a repository's path and a machine's meet."""

    return "/".join(path.rsplit("/", 2)[-2:])


def _app(path: str) -> str:
    return _tail(path).partition("/")[0]


def _app_updates() -> tuple[AppUpdate, ...]:
    running = containers()
    found = []
    updating = {name: repository for name, repository in sorted(repositories().items()) if repository.update_pulls}
    told = pull_check_runs(updating)
    for name, repository in updating.items():
        checks = told.get(name, {})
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
                found.append(_update(repository, pull, change, files, running, checks))
    return tuple(found)


def _update(
    repository: Repository,
    pull: PullRequestRecord,
    change: Mapping[str, Any],
    files: set[str],
    running: list[Container],
    checks: Mapping[int, tuple[PullCheck, ...]],
) -> AppUpdate:
    pins = tuple(
        _pin(
            str(image.get("service") or ""),
            ImageRef.parse(str(image["before"])) if image.get("before") else None,
            ImageRef.parse(str(image.get("after") or "")),
        )
        for image in change.get("images") or ()
    )
    moved = tuple(
        item
        for item in running
        if any(_tail(path) in files for path in item.compose_files) and (not pins or _pin_of(item, pins))
    )
    fixes: dict[str, Mapping[str, Any]] = {}
    brings: dict[tuple[str, str], Mapping[str, Any]] = {}
    for item in moved:
        pin = _pin_of(item, pins)
        if pin is None:
            continue
        target = standing_of(_pinned(pin))
        fixed, brought = weigh(item.standing, pin.after.tag, target.advisories, pin.checked)
        for each in fixed:
            fixes.setdefault(str(each.get("id", "")), each)
        for each in brought:
            brings.setdefault((str(each.get("id", "")), str(each.get("package", ""))), each)
    changed = pull.files or ()
    named = {str(each.get("app") or "") for each in pull.apps or ()}
    return AppUpdate(
        repository=repository.name,
        number=pull.number,
        url=pull.url,
        title=pull.title,
        head=pull.head,
        app=str(change.get("app") or ""),
        pins=pins,
        containers=moved,
        fixes=ranked(fixes.values()),
        brings=ranked(brings.values()),
        checks=pull.checks,
        artifact_problem=tuple(pull.artifact_problem),
        check_runs=checks.get(pull.number, ()),
        readable=bool(change.get("read")),
        renovates=bool(repository.updater)
        and pull.author == repository.updater
        and pull.head_repository.casefold() == repository.name.casefold(),
        within_apps=all(each.app in named for each in changed),
        whole=len(changed) == pull.changed_files,
    )


def _pin(service: str, before: ImageRef | None, after: ImageRef) -> Pin:
    digest = published_digest(after)
    target = standing_of(f"{after.name}:{after.tag}@{digest}") if digest else None
    return Pin(service, before, after, digest, target.checked if target else None, target.attested if target else None)


def _pinned(pin: Pin) -> str:
    return _reference(pin.after, pin.digest)


def _reference(image: ImageRef, digest: str = "") -> str:
    """The reference that names ``image``, pinned to ``digest`` or its own."""

    digest = digest or image.digest
    return f"{image.name}:{image.tag}" + (f"@{digest}" if digest else "")


def _pin_of(item: Container, pins: tuple[Pin, ...]) -> Pin | None:
    """The pin that moves ``item``: of its image, and of its service where both say one."""

    service = str((item.runtime or {}).get("service", "") or "")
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
    # Renovate holds its branch, with no pull request, as its last run's report says.
    HELD = "held"
    # Its repository holds it, and Renovate has opened nothing for the release.
    UNOPENED = "unopened"
    # A repository holds its app, but not the Compose file it runs from.
    UNMATCHED = "unmatched"
    # No repository HQ reads holds its Compose files: a person moves it.
    BY_HAND = "by_hand"
    # The repository that builds its image deploys it, and its default branch is past production.
    DEPLOYS = "deploys"


@dataclass(frozen=True, slots=True)
class UpdateAction:
    """The one press a state offers: its command, and the route arguments it
    posts to, or the kinds of reading it reads where it is a read."""

    capability: str
    target: Mapping[str, str] = field(default_factory=dict)
    reads: tuple[str, ...] = ()

    @property
    def remedy(self) -> Does:
        if self.reads:
            # A finding's read presses what the finding rests on (``read_now``).
            return Does(self.capability)
        url, _ = command_reach(self.capability, self.target)
        return Does(self.capability, url=url, method="POST")

    def control(self, back: str, refused: str = "") -> PageAction | None:
        query = {"next": back, **({"kind": self.reads} if self.reads else {})}
        return PageAction.command(self.capability, self.target, primary=True, query=query, refused=refused)


# Reading GitHub again: what moves an update HQ merged on once the merge is read.
READ_GITHUB = UpdateAction(READ_NOW_CAPABILITY, reads=REPOSITORY_KINDS)


@dataclass(frozen=True, slots=True)
class UpdateState:
    """Where one container's update stands, and the one thing to do about it,
    as its finding, the queue and its page all say it (``update_state``)."""

    kind: UpdateKind
    # ``2.16.0 to 2.17.1``: from what runs to the pin the state knows, "" where none.
    move: str
    # The sentence beside the title.
    words: str
    # The press it stands on, offered while nothing holds it back.
    action: UpdateAction | None = None
    # Why the press is held back, "" when it is offered; and what the press does.
    reason: str = ""
    said: str = ""
    # Held because no one adopted playbook applies it: the Playbooks page's step.
    adopt: bool = False
    # Held because a machine it runs on refuses the login its run plays as.
    login: bool = False
    # Held because another run holds its playbook or machines: that run.
    in_way: HeldWords | None = None
    # How its pull request stands before Renovate opened it: its last Open
    # PR (``app_update_open.open_standing``), else what Renovate waits for.
    pull: Standing | None = None
    update: AppUpdate | None = None
    managed: Managed | None = None
    # The plan for the move it offers, None where it offers none HQ can weigh.
    plan: Plan | None = None
    # The update's identity, which every operation of it carries (``update_id``); "" where HQ moves none.
    identity: str = ""

    @property
    def press(self) -> UpdateAction | None:
        """The press its way stands on: reading GitHub again once HQ merged
        it and GitHub's read has not shown that yet, else its own."""

        return READ_GITHUB if merge_unread(self) else self.action

    @property
    def refused(self) -> str:
        """Why its press is held back, "" when it is offered: its own press's reason."""

        return self.reason if self.press is self.action else ""

    @property
    def yours(self) -> UpdateAction | None:
        """Its press while its way offers the person a step (``Sequence.yours``),
        held back or not; None while work stands (``working``)."""

        return self.press if self.flow.yours else None

    @property
    def offered(self) -> UpdateAction | None:
        """Its press, while it is the person's (``yours``) and nothing holds it back."""

        return None if self.refused else self.yours

    def control(self, back: str) -> PageAction | None:
        """The control a page draws for its press while it is the person's,
        unusable with its reason while something holds it back."""

        return press.control(back, refused=self.refused) if (press := self.yours) else None

    @property
    def working(self) -> Standing | None:
        """How the step HQ or a provider holds stands while that work is under
        way, linked to its run; None while it is not."""

        at = self.flow.at
        return at.standing if self.flow.at_work and at is not None and at.live else None

    def behind(self, item: Container) -> bool:
        """Whether ``item`` runs a release before the one its update moves it
        to: its pull request's pin, else its default branch's head."""

        if (pin := self.update.pin_of(item) if self.update else None) is not None:
            return not _runs(item, pin.after)
        managed = self.managed
        return managed is not None and _behind(item, repositories()[managed.repository], managed.app) is not None

    @property
    def flow(self) -> Sequence:
        """Its way to running, step by step (``app_update_flow.UPDATE``)."""

        return UPDATE.of(self)


UNOPENED = "Renovate has not seen the release yet."


def update_state(item: Container) -> UpdateState:
    """Where ``item``'s update stands: decided here alone, from the open pull
    request, its repository's default branch, Renovate's last run and the
    playbook that applies it, so no page and no finding decide it twice."""

    if (update := update_of(item)) is not None:
        pin = update.pin_of(item)
        plan = plan_to(item, _pinned(pin) if pin else "")
        target = _reference(pin.after) if pin else update.head
        fixes = f", and fixes {lower_first(update.fixes_said.short)}" if update.fixes else ""
        identity = update_id(update.repository, update.app, target)
        return _decided(
            UpdateKind.OPEN,
            _move(item, plan) or (pin.said if pin else ""),
            ended(f"Pull request {update.label} moves it{fixes}"),
            UpdateAction(APPROVE, approve_target(update)),
            approval_of(update, identity),
            update=update,
            plan=plan,
            identity=identity,
        )
    if (built := item.standing).update_state == UPDATE_AVAILABLE and not built.newer:
        # Its repository's default branch is past what production runs (``ImageStanding.update_state``).
        branch = built.repository.default_branch or "its branch"
        words = ended(f"{capfirst(branch)} is ahead of production")
        return UpdateState(UpdateKind.DEPLOYS, "", words, reason=ended(f"Deploy {branch} from {built.repository.name}"))
    managed = managed_by(item)
    if managed is None:
        plan = plan_to(item)
        if (unmatched := _unmatched(item)) is not None:
            holder, why = unmatched
            words = ended(f"HQ can't match it to the Compose files in {holder}")
            return UpdateState(UpdateKind.UNMATCHED, _move(item, plan), words, reason=why, plan=plan)
        return UpdateState(UpdateKind.BY_HAND, _move(item, plan), BY_HAND, plan=plan)
    repository = repositories()[managed.repository]
    if (move := _behind(item, repository, managed.app)) is not None:
        head = str((repository.head or {}).get("sha") or "")
        pinned = _pinned_at_head(item, repository)
        identity = update_id(managed.repository, managed.app, target_at_head(item))
        return _decided(
            UpdateKind.MERGED,
            move,
            ended(f"Merged in {managed.repository}, not applied"),
            UpdateAction(APPLY, apply_target(managed, head)),
            apply_of(managed.repository, head, (item,), identity),
            managed=managed,
            plan=plan_to(item, _reference(pinned)) if pinned else None,
            identity=identity,
        )
    plan = plan_to(item)
    latest = _move(item, plan)
    action = UpdateAction(OPEN, open_target(managed.repository, managed.app))
    held = app_branch(managed.repository, managed.app)
    opening = open_standing(managed.repository, managed.app)
    if held is not None and held.held:
        said = ended(f"Asks Renovate to open {held.branch}")
        pull = opening or Standing(IDLE, dotted(capfirst(held.until), said), word="Held by Renovate")
        words = ended(f"Renovate is holding its branch {held.until}")
        return UpdateState(UpdateKind.HELD, latest, words, action, said=said, pull=pull, managed=managed, plan=plan)
    said = "Asks Renovate to run."
    pull = opening or Standing(IDLE, dotted(UNOPENED, said), word="Not opened")
    return UpdateState(UpdateKind.UNOPENED, latest, UNOPENED, action, said=said, pull=pull, managed=managed, plan=plan)


def has_update(item: Container, state: UpdateState | None = None) -> bool:
    """Whether ``item`` has an update, as its row (``update_said``), its
    finding and every count of updates say it: for an image built on its
    host, a pull request that changes it or a merge its host has not built;
    for a pulled one, what its standing says (``ImageStanding.update_state``).
    ``state`` is ``update_state(item)`` where the caller holds it."""

    if not item.standing.built_here:
        return item.standing.update_state == UPDATE_AVAILABLE
    return (state or update_state(item)).kind in (UpdateKind.OPEN, UpdateKind.MERGED)


def update_said(item: Container, state: UpdateState | None = None) -> Phrase:
    """``item``'s update in the words its row and its page say, in attention
    exactly where ``has_update`` counts it: for an image built on its host,
    its update state's move or its words; for a pulled one, its standing's."""

    if not item.standing.built_here:
        return item.standing.update_said
    state = state or update_state(item)
    if has_update(item, state):
        return Phrase(state.move or state.words, Tone.ATTENTION)
    if state.kind is UpdateKind.UNOPENED and not state.move:
        # Its repository's default branch pins what it runs, and no release is newer.
        return Phrase("Up to date", Tone.GOOD)
    return Phrase(state.move or state.words)


def _move(item: Container, plan: Plan | None) -> str:
    """``2.16.0 to 2.17.1``: from what runs to the version ``plan`` moves it to, "" where none."""

    return f"{item.standing.tag} to {plan.target_tag}" if plan is not None else ""


def plan_for(item: Container) -> Plan | None:
    """The plan for the one move ``item``'s update offers (``update_state``):
    the pin its pull request or its default branch names, else the newest
    release published, so the move a card titles is the one whose risk it says."""

    return update_state(item).plan


def _decided(
    kind: UpdateKind, move: str, words: str, action: UpdateAction, approval: Approval, **of: Any
) -> UpdateState:
    """A state whose press runs while ``approval`` holds nothing back."""

    held = (
        {"reason": approval.held, "adopt": approval.adopt, "login": approval.login, "in_way": approval.in_way}
        if approval.held
        else {"said": approval.said}
    )
    return UpdateState(kind, move, words, action, **held, **of)


def of_app(repository: str, app: str) -> tuple[Container, ...]:
    """The containers of ``app``, whose Compose files ``repository`` holds."""

    return tuple(
        item
        for item in containers()
        if (managed := managed_by(item)) is not None and (managed.repository, managed.app) == (repository, app)
    )


def merged_of(repository: str, app: str) -> tuple[Container, ...]:
    """The containers of ``app`` that run a pin before the one its repository's default branch holds."""

    return tuple(item for item in of_app(repository, app) if _behind(item, repositories()[repository], app) is not None)


def _behind(item: Container, repository: Any, app: str) -> str | None:
    """How ``item`` runs behind its repository's default branch, as its move
    says it: to the pin the head holds, or, for an image built on its host,
    from the revision its machine last released the app at to the head, when
    a commit since changed the app's directory; None where it runs what a
    merge brings."""

    if (pinned := _pinned_at_head(item, repository)) is not None:
        return f"{item.standing.tag or item.standing.image.short} to {pinned.tag}"
    build = _build(repository, app)
    if not item.standing.built_here or build is None:
        return None
    applied = applied_at(item.machine.name, app)
    if not applied or applied in (build.get("commits") or ()):
        return None
    return f"{applied[:7]} to {str((repository.head or {}).get('sha') or '')[:7]}"


def target_at_head(item: Container) -> str:
    """What its repository's default branch moves ``item`` to, as its
    update's identity names it (``update_id``): the pin the head holds as
    written, else the newest commit that changed its app's directory."""

    managed = managed_by(item)
    repository = repositories()[managed.repository]
    if (pinned := _pinned_at_head(item, repository)) is not None:
        return _reference(pinned)
    return str(((_build(repository, managed.app) or {}).get("commits") or [""])[-1])


def _build(repository: Any, app: str) -> Mapping[str, Any] | None:
    """What ``repository``'s default branch says of building ``app``: the commits that changed it."""

    return next((each for each in repository.builds or () if each.get("app") == app), None)


def _pinned_at_head(item: Container, repository: Any) -> ImageRef | None:
    """The image the default branch's head pins for ``item``, where it is not what runs."""

    tails = set(map(_tail, item.compose_files))
    service = str((item.runtime or {}).get("service", "") or "")
    for each in repository.compose_images or ():
        pinned = ImageRef.parse(str(each.get("image") or ""))
        if (
            pinned is None
            or _tail(str(each.get("path") or "")) not in tails
            or pinned.name != item.standing.image.name
            or (service and each.get("service") and each["service"] != service)
        ):
            continue
        return None if _runs(item, pinned) else pinned
    return None


def _runs(item: Container, image: ImageRef) -> bool:
    """Whether ``item`` runs ``image``: its tag, and its digest where both name one."""

    standing = item.standing
    return image.tag == standing.tag and not (image.digest and standing.digest and image.digest != standing.digest)


def app_branch(repository: str, app: str) -> Branch | None:
    """The branch of ``app``'s update the last run of ``repository`` reported:
    the first whose upgrades change a file of the app's directory."""

    run = last_run(repository)
    return next((each for each in run.branches if any(_app(path) == app for path in each.files)), None) if run else None


def _unmatched(item: Container) -> tuple[str, str] | None:
    """The repository that holds ``item``'s app without the Compose file it
    runs from, and why HQ can't match the two; None where none holds it."""

    files = item.compose_files
    apps = {_app(path) for path in files} or {item.running.stack or item.running.name}
    for name, repository in sorted(repositories().items()):
        if held := next((path for path in repository.compose if _app(path) in apps), ""):
            if files:
                return name, ended(f"It holds {held}, and {item.machine.name} runs it from {files[0]}")
            return name, ended(f"HQ has not read the Compose files that run it, so it can't match them to {held}")
    return None
