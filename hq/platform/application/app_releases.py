"""What the playbook that applies app updates states of a machine's pull, and
the commits a release at a revision applies to the apps that pull names: each
moves to the revision, whether or not its pin does."""

from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Final

from pydantic import BaseModel, ConfigDict, ValidationError

from .run_readings import Stated, StatedKind
from .tone import Tone
lazy from .absence import NoneHeld, Unreadable
lazy from .images import ImageRef
lazy from .labels import capfirst, dotted, short_commit

if TYPE_CHECKING:
    from hq.domains.control_plane.observations.github import MainCommit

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
# it did not change is said as left alone. Beside its app's name, the words
# close up without it.
_RESULTS = {
    RELEASED: ("Released", "", Tone.GOOD),
    "refused": ("Refused", "; its trial failed, so it runs as before", Tone.ATTENTION),
    "rolled_back": ("Rolled back", "", Tone.ATTENTION),
    "failed": ("Failed to release", "", Tone.SERIOUS),
}
_UNCHANGED = ("Left", " as it was", Tone.NEUTRAL)


def _pulled(record: Mapping[str, Any]) -> Stated:
    """What the applier did with one service: the app, and its service where
    that has a name of its own; what it did, the release it runs and the
    health it found; and the same as one clause of the run's result,
    "Released example-app 1.2, healthy"."""

    project, service = str(record.get("project") or ""), str(record.get("service") or "")
    title = str(dotted(project, service)) if service not in ("", project) else project
    release = read_as(AppRelease, record)
    if release is None:
        unreadable = Unreadable("not an app release").words
        return Stated(title, unreadable, Tone.NEUTRAL, unreadable)
    unchanged = release.result == RELEASED and not release.changed
    before, after, tone = (
        _UNCHANGED if unchanged else _RESULTS.get(release.result, (f"{capfirst(release.result)}:", "", Tone.NEUTRAL))
    )
    image = ImageRef.parse(release.image)
    version = image.said if image else ""
    app = " ".join(filter(None, (release.project, service if service != release.project else "", version)))
    clause = f"{before} {app}{after}" if app else f"{before}{after}"
    return Stated(
        title,
        str(dotted(f"{before}{after}", version, release.health)),
        tone,
        f"{clause}, {release.health}" if release.health else clause,
    )


PULLED_KIND = StatedKind("App releases", _pulled)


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
        said, tone = "Not every app released", Tone.SERIOUS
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


# What a release does to the apps' directories, by the label a fact says it under.
APPLIES: Final = "Applies"
UNDOES: Final = "Takes back"
UNKNOWN: Final = "Commits unknown"
CARRIED: tuple[str, ...] = (APPLIES, UNDOES, UNKNOWN)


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
            why = "HQ has read no list of its apps" if repository else "HQ has not read the commit's history"
            found[UNKNOWN][f"Every app on {host}"] = why
            continue
        held = {path.split("/")[-2] for path in repository.compose}
        since: list[set[str]] = []
        for app in sorted(apps):
            applied = pulls.released.get((host, app), "")
            if app not in held:
                found[UNKNOWN][app] = "HQ has not read its directory"
            elif not applied:
                found[UNKNOWN][app] = "HQ has read no release of it"
            elif not any(applied == commit["sha"] for commit in repository.history):
                found[UNKNOWN][app] = f"Its last release is not in the newest {kept} commits"
            else:
                brings, undoes = (
                    commits_since(repository, applied, revision),
                    commits_since(repository, revision, applied),
                )
                since.append({commit["sha"] for commit in brings})
                for label, commits in ((APPLIES, brings), (UNDOES, undoes)):
                    for commit in commits:
                        if app in commit.get("apps", ()):
                            page = f"{repository.url}/commit/{commit['sha']}"
                            found[label].setdefault(app, {})[page] = commit.get("subject", "")
        # What every app there is released before, so an app it changed is one the machine never released.
        new = set[str].intersection(*since) if since else set[str]()
        changed = {app for commit in repository.history if commit["sha"] in new for app in commit.get("apps", ())}
        for app in sorted((changed & held) - placed):
            found[UNKNOWN][app] = "HQ has read no machine that runs it"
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
