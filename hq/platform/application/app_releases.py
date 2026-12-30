"""What the playbook that applies app updates states of a machine's pull, and
the commits a release at a revision applies to the apps that pull names: each
moves to the revision, whether or not its pin does."""

from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Final

from pydantic import BaseModel, ConfigDict, ValidationError

from .run_readings import Stated, StatedKind
from .tone import Tone
lazy from .absence import NoneHeld, Unreadable
lazy from .automation_manifest import selects
lazy from .images import ImageRef, version
lazy from .labels import capfirst, dotted, lower_first, short_commit
lazy from .projection import read_once
lazy from .ui import counted
lazy from .web_addresses import commit_page

if TYPE_CHECKING:
    from hq.domains.control_plane.observations.github import MainCommit

    from .containers.running import Container
    from .github_estate import Repository
    from .run_reads import StatedReading


# The readings the applier states of each machine it runs on, each record
# read through its model alone: what each app runs after the pull, stated
# once the machine's last pull is of the revision asked, and one record of
# that pull.
PULLED = "apps.pull"
RECEIPT = "apps.receipt"
RELEASED = "ok"


class AppRelease(BaseModel):
    """What the applier did with one service of an app
    (``compose_project_outcomes``): ``result`` one of ``_RESULTS``,
    ``changed`` whether it replaced what ran, ``image`` what runs after."""

    model_config = ConfigDict(frozen=True)

    project: str
    service: str = ""
    image: str = ""
    result: str
    health: str = ""
    changed: bool


class PullReceipt(BaseModel):
    """The machine's last pull, beside the revision a run asked for: the
    revision that pull attempted, whether it was of the one asked and
    released every app, how its unit ended, in systemd's word (its
    ``Result``), "" from a playbook that states none, and the apps the
    machine releases, None from one that does not say."""

    model_config = ConfigDict(frozen=True)

    revision: str
    last_attempt: str
    ok: bool
    unit_result: str = ""
    releases: frozenset[str] | None = None

    @property
    def applied(self) -> bool:
        """Whether it released every app and its unit ended well: a step after
        the apps' may fail the unit with each app released."""

        return self.ok and self.unit_result in ("", "success")


def read_as[Model: BaseModel](model: type[Model], record: Mapping[str, Any]) -> Model | None:
    try:
        return model.model_validate(record)
    except ValidationError:
        return None


# How the applier's result for an app is said: the words before the app and
# after it, and the tone a record of it is said in; one that released an app
# it did not change is said as left alone.
_RESULTS = {
    RELEASED: ("Released", "", Tone.GOOD),
    "refused": ("", " failed its trial; the old version still runs", Tone.ATTENTION),
    "rolled_back": ("Rolled back", "", Tone.ATTENTION),
    "failed": ("Failed to release", "", Tone.SERIOUS),
}
_UNCHANGED = ("", " unchanged", Tone.NEUTRAL)


def _pulled(record: Mapping[str, Any]) -> Stated:
    """What the applier did with one service: the app, and its service where
    that has a name of its own; what it did, the release it runs and the
    health it found."""

    project, service = str(record.get("project") or ""), str(record.get("service") or "")
    title = str(dotted(project, service)) if service not in ("", project) else project
    release = read_as(AppRelease, record)
    if release is None:
        return Stated(title, Unreadable("not an app release").words, Tone.NEUTRAL)
    before, after, tone = _result(release)
    return Stated(title, str(dotted(capfirst(f"{before}{after}".strip()), _version(release), release.health)), tone)


def _result(release: AppRelease) -> tuple[str, str, Tone]:
    """What the applier did with ``release``: the words before it and after it, and their tone."""

    if release.result == RELEASED and not release.changed:
        return _UNCHANGED
    return _RESULTS.get(release.result, (f"{capfirst(release.result)}:", "", Tone.NEUTRAL))


def _version(release: AppRelease) -> str:
    """The version it runs, "" where its tag says none: an image built on its machine."""

    image = ImageRef.parse(release.image)
    return image.said if image and version(image.tag) else ""


def _released(records: Sequence[Mapping[str, Any]]) -> tuple[str, Tone]:
    """What a pull did on its machine, in a line: the app it released, or how
    many, then each it did not release or left unhealthy. "" for a pull that changed none."""

    releases = [release for record in records if (release := read_as(AppRelease, record)) is not None]
    whole = {app for app, well in released_apps(records).items() if well}
    moved = [each for each in releases if each.changed and each.project in whole]
    amiss: dict[str, tuple[str, Tone]] = {}
    for each in releases:
        before, after, tone = _result(each)
        if each.result != RELEASED:
            amiss.setdefault(each.project, (f"{before} {each.project}{after.partition(';')[0]}".strip(), tone))
        elif each.health.startswith("unhealthy"):
            amiss.setdefault(each.project, (f"{each.project} is unhealthy", Tone.ATTENTION))
    apps = len({each.project for each in moved})
    lead = ""
    if apps == 1:
        own = next((each for each in moved if each.service == each.project), moved[0])
        lead = f"Released {own.project} {_version(own)}".strip()
    elif apps:
        lead = f"Released {counted(apps, 'app')}"
    if not amiss:
        return lead, Tone.GOOD
    wrong = [said for said, _tone in amiss.values()]
    if lead:
        wrong = [lead, *(lower_first(said) for said in wrong)]
    return ", ".join(wrong), Tone.worst(tone for _said, tone in amiss.values())


PULLED_KIND = StatedKind("App releases", _pulled, sums=_released)


def _receipt(record: Mapping[str, Any]) -> Stated:
    """The machine's last pull as it stands beside the revision asked: only
    one of that revision that released every app applied it. One that
    applied is said by what it released; its revision is the run's detail."""

    title = short_commit(record.get("revision"))
    receipt = read_as(PullReceipt, record)
    if receipt is None:
        said, tone = Unreadable("not a pull receipt").words, Tone.NEUTRAL
    elif receipt.applied:
        return Stated(title, "Applied", Tone.GOOD, "")
    elif receipt.ok:
        said, tone = f"Apps released, unit failed: {receipt.unit_result}", Tone.SERIOUS
    elif receipt.last_attempt == receipt.revision:
        said, tone = "Some apps not released", Tone.SERIOUS
    else:
        # The pull diffs from the revision its last attempt proved, so with none it releases every app.
        said = (
            f"Last attempted {short_commit(receipt.last_attempt)}"
            if receipt.last_attempt
            else str(dotted(NoneHeld("pulls").words, "Releases every app"))
        )
        tone = Tone.NEUTRAL
    return Stated(title, said, tone, said)


RECEIPT_KIND = StatedKind("Pull", _receipt)


@dataclass(frozen=True, slots=True)
class Pulls:
    """What the applier's runs said of each machine's apps: the revision each
    machine last released each app at, by the machine's name and the app; and
    the apps it releases, as its newest receipt states them, with no entry
    for a machine whose receipt does not say."""

    released: Mapping[tuple[str, str], str] = field(default_factory=dict)
    releases: Mapping[str, frozenset[str]] = field(default_factory=dict)


def released_apps(records: Iterable[Mapping[str, Any]]) -> dict[str, bool]:
    """Each app an ``apps.pull`` reading names, and whether the pull released
    it: every service of it, whatever became of the apps beside it."""

    found: dict[str, bool] = {}
    for record in records:
        if (release := read_as(AppRelease, record)) is not None:
            found[release.project] = found.get(release.project, True) and release.result == RELEASED
    return found


def receipt_in(records: Iterable[Mapping[str, Any]]) -> PullReceipt | None:
    """The pull an ``apps.receipt`` reading states, None for none HQ can read."""

    return next((receipt for each in records if (receipt := read_as(PullReceipt, each)) is not None), None)


def pulls_applied(stated: Iterable[StatedReading]) -> frozenset[str]:
    """The machines whose pull a run's readings say applied the revision it asked."""

    receipts = ((each["host"], receipt_in(each["records"])) for each in stated if each["kind"] == RECEIPT)
    return frozenset(host for host, receipt in receipts if receipt is not None and receipt.applied)


def released_beside(stated: Iterable[StatedReading], apps: Iterable[str]) -> frozenset[str]:
    """The machines whose pull, as a run ``stated`` it, released each of
    ``apps`` and not every app beside them, which is why it ended badly."""

    found, partly = set[str](), set[str]()
    for each in stated:
        if each["kind"] == PULLED:
            released = released_apps(each["records"])
            found |= {each["host"]} if all(map(released.get, apps)) else set()
        elif each["kind"] == RECEIPT and (receipt := receipt_in(each["records"])) is not None and not receipt.ok:
            partly.add(each["host"])
    return frozenset(found & partly)


def commits_since(repository: Repository, applied: str, revision: str) -> tuple[MainCommit, ...]:
    """The commits of ``repository``'s default branch that ``revision`` holds
    and ``applied`` does not, newest first, by each commit's parents, so a
    branch merged late is new however old its commits are."""

    history = {each["sha"]: each for each in repository.history}

    def held_by(sha: str) -> set[str]:
        held, ahead = set[str](), [sha]
        while ahead:
            if (at := ahead.pop()) in history and at not in held:
                held.add(at)
                ahead.extend(history[at].get("parents", ()))
        return held

    new = held_by(revision) - held_by(applied)
    return tuple(each for sha, each in history.items() if sha in new)


# The names Compose looks for by itself, its own first choice leading
# (https://docs.docker.com/compose/intro/compose-application-model/#the-compose-file).
_DEFAULT_FILES = ("compose.yaml", "compose.yml", "docker-compose.yaml", "docker-compose.yml")


def tail(path: str) -> str:
    """A Compose file as its app's directory and its name, ``<app>/<file>``:
    where a repository's path and a machine's meet. Every name Compose looks
    for by itself is one, since a machine keeps the old one until its app's
    next release."""

    *folder, name = path.rsplit("/", 2)[-2:]
    return "/".join((*folder, _DEFAULT_FILES[0] if name in _DEFAULT_FILES else name))


def app_in(path: str) -> str:
    return tail(path).partition("/")[0]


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


def _runs(item: Container, image: ImageRef) -> bool:
    """Whether ``item`` runs ``image``."""

    return same_release(image, item.standing.tag, item.standing.digest)


def same_release(image: ImageRef, tag: str, digest: str) -> bool:
    """Whether ``image`` names the release ``tag`` and ``digest`` do: its tag,
    and its digest where both name one."""

    return image.tag == tag and not (image.digest and digest and image.digest != digest)


def at_head(repository: Repository, tails: set[str], service: str) -> Iterator[ImageRef]:
    """The images the default branch's head pins in the Compose files
    ``tails``, for ``service`` where both say one, in the order it declares them."""

    pins = _head_pins(repository)
    for _at, pinned_service, pinned in sorted(
        (each for path in tails for each in pins.get(path, ())), key=lambda each: each[0]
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
                found.setdefault(tail(str(each.get("path") or "")), []).append(
                    (at, str(each.get("service") or ""), pinned)
                )
        return found

    return read_once(f"app_updates.head_pins:{repository.name}", index)


def files_read(
    folder: str, before: Mapping[str, str] | None, after: Mapping[str, str] | None, setups: Iterable[tuple[str, ...]]
) -> tuple[str, ...] | None:
    """The files of an app's ``folder`` that a release of it reads and that
    differ between two commits, each commit's by their object ids: not its
    Markdown, nor what a setup's paths take (``setups``), which that setup
    applies. None where HQ holds no scan of one."""

    if before is None or after is None:
        return None
    changed = (path for path in before.keys() | after.keys() if before.get(path) != after.get(path))
    own = (path for path in changed if path.startswith(folder) and not path.endswith(".md"))
    return tuple(sorted(path for path in own if not any(selects(paths, path) for paths in setups)))


@dataclass(frozen=True, slots=True)
class Brought:
    """What a default branch brings an app beside its pins: the newest commit
    that changed a file its release reads, and each such file."""

    commit: str = ""
    files: tuple[str, ...] = ()


def brought_by(
    repository: Repository, app: str, applied: str, reads: Callable[[str, str], tuple[str, ...] | None]
) -> Brought:
    """What ``repository``'s newest commit brings ``app`` since ``applied``,
    by the files its release ``reads`` that differ between two commits:
    nothing where no release of it is read, or no scan of either end."""

    head = repository.history[0]["sha"] if repository.history else ""
    found = [each for each in commits_since(repository, applied, head) if app in each.get("apps", ())]
    files = reads(applied, head) if applied and found else None
    if not files:
        return Brought()
    # A commit whose scan, or its parent's, HQ lacks may have changed one.
    changed = (each["sha"] for each in found if reads(next(iter(each.get("parents", ())), ""), each["sha"]) != ())
    return Brought(next(changed, found[0]["sha"]), files)


# What a release does to the apps' directories: the keys an approval binds it under, each with its shown words.
APPLIES: Final = "Applies"
UNDOES: Final = "Takes back"
UNKNOWN: Final = "Commits unknown"
CARRIED: Mapping[str, str] = {APPLIES: "Adds", UNDOES: "Rolls back", UNKNOWN: "Not compared"}


def carried_by(
    hosts: Iterable[str], revision: str, among: Iterable[Repository], pulls: Pulls, kept: int, runs: frozenset[str]
) -> dict[str, dict[str, Any]]:
    """What a release on ``hosts`` at ``revision``, a commit of a repository
    ``among`` these, applies and takes back, as an approval binds it: by app,
    each commit that changed its directory since the revision its host last
    released it at; and by each app HQ cannot tell of, why, an app changed
    since that no machine releases or ``runs`` yet among them. HQ reads ``kept``
    commits back."""

    found: dict[str, dict[str, Any]] = {label: {} for label in CARRIED}
    holding = (each for each in among if any(revision == commit["sha"] for commit in each.history))
    repository = next(holding, None)
    placed = runs.union(*pulls.releases.values())
    for host in hosts:
        apps = pulls.releases.get(host)
        if repository is None or apps is None:
            why = "App list not read" if repository else "Commit history not read"
            found[UNKNOWN][f"All apps on {host}"] = why
            continue
        held = {path.split("/")[-2] for path in repository.compose}
        since: list[set[str]] = []
        for app in sorted(apps):
            applied = pulls.released.get((host, app), "")
            if app not in held:
                found[UNKNOWN][app] = "App folder not read"
            elif not applied:
                found[UNKNOWN][app] = "No earlier release found"
            elif not any(applied == commit["sha"] for commit in repository.history):
                found[UNKNOWN][app] = f"Last release is more than {kept} commits back"
            else:
                brings, undoes = (
                    commits_since(repository, applied, revision),
                    commits_since(repository, revision, applied),
                )
                since.append({commit["sha"] for commit in brings})
                for label, commits in ((APPLIES, brings), (UNDOES, undoes)):
                    for commit in commits:
                        if app in commit.get("apps", ()):
                            page = commit_page(repository.url, commit["sha"])
                            found[label].setdefault(app, {})[page] = commit.get("subject", "")
        # What every app there is released before, so an app it changed is one the machine never released.
        new = set[str].intersection(*since) if since else set[str]()
        changed = {app for commit in repository.history if commit["sha"] in new for app in commit.get("apps", ())}
        for app in sorted((changed & held) - placed):
            found[UNKNOWN][app] = "No machine runs it yet"
    return {label: each for label, each in found.items() if each}


def commit_lines(carried: Mapping[str, Mapping[str, Any]]) -> list[str]:
    """``carried`` (``carried_by``) as a step hands it on: a line for each
    commit of each app, and for each app HQ cannot tell of."""

    return [
        f"{label} {app} {page}"
        for label, apps in carried.items()
        for app, found in apps.items()
        for page in (("",) if label == UNKNOWN else found)
    ]
