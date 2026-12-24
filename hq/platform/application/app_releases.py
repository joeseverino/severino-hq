"""What the playbook that applies app updates states of a machine's pull, and
the commits a release at a revision applies to the apps that pull names: each
moves to the revision, whether or not its pin does."""

from collections.abc import Iterable, Mapping
from typing import TYPE_CHECKING, Any, Final, NamedTuple

from pydantic import BaseModel, ConfigDict, ValidationError

if TYPE_CHECKING:
    from hq.domains.control_plane.observations.github import MainCommit

    from .github_estate import Repository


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
    released every app, and how its unit ended, in systemd's word (its
    ``Result``), "" from a playbook that states none."""

    model_config = ConfigDict(frozen=True)

    revision: str
    last_attempt: str
    ok: bool
    unit_result: str = ""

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


class Pulls(NamedTuple):
    """What the applier's runs said of each machine's apps: the revision each
    machine last released each app at, by the machine's name and the app,
    and the apps its newest pull there named, which are those it releases
    there; a refused pull names each of them too."""

    released: dict[tuple[str, str], str]
    apps: dict[str, frozenset[str]]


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
    hosts: Iterable[str], revision: str, among: Iterable[Repository], pulls: Pulls, kept: int
) -> dict[str, dict[str, Any]]:
    """What a release on ``hosts`` at ``revision``, a commit of a repository
    ``among`` these, applies and takes back, as an approval binds it: by app,
    each commit that changed its directory since the revision its host last
    released it at; and by each app HQ cannot tell of, why. HQ reads ``kept``
    commits back."""

    found: dict[str, dict[str, Any]] = {label: {} for label in CARRIED}
    holding = (each for each in among if any(revision == commit["sha"] for commit in each.history))
    repository = next(holding, None)
    for host in hosts:
        apps = pulls.apps.get(host)
        if repository is None or not apps:
            why = "HQ has read no pull there" if repository else "HQ has not read the commit's history"
            found[UNKNOWN][f"Every app on {host}"] = why
            continue
        held = {path.split("/")[-2] for path in repository.compose}
        for app in sorted(apps):
            applied = pulls.released.get((host, app), "")
            if app not in held:
                found[UNKNOWN][app] = "HQ has not read its directory"
            elif not applied:
                found[UNKNOWN][app] = "HQ has read no release of it"
            elif not any(applied == commit["sha"] for commit in repository.history):
                found[UNKNOWN][app] = f"Its last release is not in the newest {kept} commits"
            else:
                for label, before, after in ((APPLIES, applied, revision), (UNDOES, revision, applied)):
                    for commit in commits_since(repository, before, after):
                        if app in commit.get("apps", ()):
                            page = f"{repository.url}/commit/{commit['sha']}"
                            found[label].setdefault(app, {})[page] = commit.get("subject", "")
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
