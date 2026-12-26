"""A site's way from the press to the name that leads to it, declared as a
sequence: its line written, merged, loaded by its server and answering, then
its name; a removal's name first. The four in the middle are one action of
the controller's, each step as its lease says it while it runs and as its
report says it once it ended (``CaddyPublishStatus``), so the one under way is
the first it has not said."""

from collections.abc import Callable, Mapping
from dataclasses import dataclass, replace
from datetime import datetime
from functools import cached_property
from itertools import takewhile
from typing import TYPE_CHECKING, Any, Final

from hq.domains.control_plane.models import ApprovalRequest, OperationRequest
from hq.domains.control_plane.observations.github import PROVIDER as GITHUB
from hq.domains.control_plane.observations.host import PROVIDER as HOST

from .action_links import Press
from .asks import DONE, FAILED, IDLE, QUEUED, RUNNING, Standing
from .front_doors import Site, front_doors
from .moments import moment
from .sequence_steps import PERSON, Step
from .sequences import Example, Filed, Read, SequenceSpec, StepSpec, Then
from .site_publish import AGAIN, APPROVE, LOAD, PUBLISH, UNDO, WORKFLOW, approving, name_gone, site_answers
from .ui import counted
lazy from .instance_rows import carried
lazy from .resource_operations import refusal
lazy from .work_runs import standing

if TYPE_CHECKING:
    from hq.domains.control_plane.models import WorkflowInstance

WAITS: Final = "waits_for_approval"
# What the controller's action goes through, in order, by its status.
_WRITTEN, _MERGED, _SERVED, _ANSWERED = _ORDER = ("written", "merged", "served", "answered")
# The step each refusal stopped at, where that is not the first it did not reach.
_STOPPED = {"moved": _MERGED, "not_merged": _MERGED}


@dataclass(frozen=True)
class Publishing:
    """One change of one site, as the work filed in its instance says it."""

    filed: Filed

    @cached_property
    def names(self) -> Mapping[str, str]:
        return carried(self.filed.row).names if self.filed.row is not None else {}

    @property
    def removes(self) -> bool:
        return bool(self.names.get("was")) and not self.names.get("now")

    @property
    def loads(self) -> bool:
        """Whether it brings a server to what git holds and changes nothing there."""

        return not self.names.get("now") and not self.names.get("was")

    @property
    def caddyfile(self) -> tuple[str, str]:
        """The Caddyfile that waits: as the server last served it, and as the commit holds it."""

        said = _status(self.work).get("caddyfile") or {}
        return str(said.get("was") or ""), str(said.get("now") or "")

    def _of(self, *actions: str) -> tuple[OperationRequest, ...]:
        return tuple(run for run in self.filed.runs if run.action in actions)

    @cached_property
    def publishes(self) -> tuple[OperationRequest, ...]:
        """Each time the controller was asked, newest first."""

        return self._of(OperationRequest.Action.PUBLISH)

    @property
    def work(self) -> OperationRequest | None:
        return next(iter(self.publishes), None)

    @property
    def name_work(self) -> OperationRequest | None:
        return next(iter(self._of(OperationRequest.Action.RECONCILE, OperationRequest.Action.DELETE)), None)

    def reached(self, at: str) -> Mapping[str, Any] | None:
        """What the newest ask that got to ``at`` said of it."""

        return next((said for each in self.publishes if (said := _status(each).get(at))), None)

    @property
    def refused(self) -> str:
        return str(_status(self.work).get("refused") or "") if self.work is not None else ""

    @property
    def waits_for(self) -> str:
        """The commit whose Caddyfile the server waits to be let load; "" for none."""

        return str(_status(self.work).get("waits_for") or "") if self.work is not None else ""

    @cached_property
    def stopped_at(self) -> str:
        """The step it failed at, "" while it has not."""

        work = self.work
        if work is None or work.state != OperationRequest.State.FAILED or self.refused == WAITS:
            return ""
        if self.refused == "server":
            return _ANSWERED if self.reached(_ANSWERED) else _SERVED
        return _STOPPED.get(self.refused) or next((at for at in _ORDER if not self.reached(at)), _ANSWERED)

    @property
    def put_back(self) -> Mapping[str, Any] | None:
        return _status(self.work).get("put_back") if self.work is not None else None


def _status(work: OperationRequest | None) -> Mapping[str, Any]:
    if work is None:
        return {}
    return (work.lease.status if work.lease else (work.result or {}).get("status")) or {}


def _reads(at: str, tells: Callable[[Publishing, Mapping[str, Any]], Read]) -> Callable[[Publishing], Read | None]:
    """The reader of the controller's step ``at``: as its status ``tells``
    it, else under way where it is the first not said, else waiting."""

    def read(publishing: Publishing) -> Read | None:
        work, said = publishing.work, publishing.reached(at)
        stopped = publishing.stopped_at
        if stopped == at and work is not None:
            told = str((publishing.put_back or {}).get("reason") or (work.result or {}).get("message") or "")
            parts = tells(publishing, said).parts if said else ()
            began = _began(publishing, at) if said else None
            ended = _at(publishing, at) or work.completed_at
            return Read(Standing(FAILED, told, since=began, ended=ended, own=True), parts)
        if said:
            return _timed(tells(publishing, said), _began(publishing, at))
        if work is None or publishing.refused == WAITS:
            return Read(Standing(IDLE))
        # A server brought to a commit changes nothing in git first.
        through = _ORDER if (work.input or {}).get("change") else _ORDER[2:]
        if work.completed_at is not None or at not in through:
            return None
        if at != next(each for each in through if not publishing.reached(each)):
            return Read(Standing(IDLE))
        since = max(filter(None, (work.claimed_at, *(_at(publishing, each) for each in through))), default=None)
        if work.lease is None:
            # Why its turn has not come: a release of the server's apps has it to itself.
            return Read(Standing(QUEUED, standing(work).note, since=since, own=True))
        return Read(Standing(RUNNING, since=since, own=True))

    return read


def _at(publishing: Publishing, step: str) -> Any:
    return moment((publishing.reached(step) or {}).get("at"))


def _timed(read: Read, began: datetime | None) -> Read:
    return replace(read, standing=replace(read.standing, since=began))


def _began(publishing: Publishing, at: str) -> datetime | None:
    """When the step ``at`` began: as the one before it ended in the same ask, else as that was taken up."""

    ask = next((each for each in publishing.publishes if _status(each).get(at)), None)
    if ask is None:
        return None
    said = _status(ask)
    before = (moment(said[each]["at"]) for each in takewhile(lambda each: each != at, _ORDER) if said.get(each))
    return max(filter(None, (ask.claimed_at, *before)), default=None)


def _done(said: Mapping[str, Any], note: str = "", url: str = "", parts: tuple[Step, ...] = ()) -> Read:
    return Read(Standing(DONE, note, ended=moment(said.get("at")), url=url, own=True), parts)


def _commit(publishing: Publishing, said: Mapping[str, Any]) -> str:
    return f"https://github.com/{publishing.names.get('repository', '')}/commit/{said.get('commit', '')}"


def _pull_request(said: Mapping[str, Any]) -> Read:
    return _done(said, f"#{said['number']}", str(said.get("url") or ""))


def _sites(_publishing: Publishing, said: Mapping[str, Any]) -> Read:
    sites = said.get("sites") or ()
    parts = tuple(Step(each["name"], Standing(DONE if each["answers"] else FAILED), by=HOST) for each in sites)
    return _done(said, counted(len(parts), "site"), parts=parts)


def _asked(publishing: Publishing) -> ApprovalRequest | None:
    runs = publishing.filed.runs
    return runs[-1].approval if runs else publishing.filed.held


def _approval(publishing: Publishing) -> Read | None:
    held = _asked(publishing)
    return Read.asked_of(held) if held is not None else None


def _caddyfile(publishing: Publishing) -> Read | None:
    if publishing.waits_for:
        url = _commit(publishing, {"commit": publishing.waits_for})
        return Read(
            Standing(IDLE, f"Its Caddyfile changed in {publishing.names.get('repository', '')}", url=url), yours=True
        )
    let = next((each for each in publishing.publishes if (each.input or {}).get("approved")), None)
    return Read.approved(let) if let is not None else None


def _name(publishing: Publishing) -> Read | None:
    work = publishing.name_work
    if work is not None:
        return Read(standing(work))
    if (refused := refusal(publishing.work)) is not None:
        return Read(refused)
    if not publishing.names.get("name" if publishing.removes else "answer") or publishing.stopped_at:
        return None
    return Read(Standing(IDLE))


def _undone(publishing: Publishing) -> Read | None:
    said = publishing.put_back
    return _timed(_pull_request(said), _began(publishing, "put_back")) if said else None


def _about(publishing: Publishing) -> str:
    names = publishing.names
    if publishing.loads:
        return f"Load the sites of {names.get('server', '')}"
    verb = "Remove" if publishing.removes else "Change" if names.get("was") else "Publish"
    return f"{verb} {names.get('hostname', '')}"


def _press(publishing: Publishing) -> Press | None:
    if not publishing.waits_for:
        return None
    named = {"server": publishing.names.get("server", ""), "commit": publishing.waits_for}
    return Press(APPROVE, named)


def _once_ended(row: WorkflowInstance) -> Press | None:
    """Undo, while the site stands as this left it: its lines as they were.
    The same ask again for one that failed with nothing to put back."""

    publishing = Publishing(Filed(row.key, row))
    names, work = publishing.names, publishing.work
    door = front_doors().get(names.get("server", ""))
    if work is None or door is None:
        return None
    if publishing.loads:
        failed = work.state == OperationRequest.State.FAILED
        return Press(LOAD, {"server": door.server}) if failed else None
    was, now, held = Site.read(names["was"]), Site.read(names["now"]), door.site(row.key)
    if work.state == OperationRequest.State.SUCCEEDED:
        return putting(row.key, door.server, was, UNDO) if held == now and was != now else None
    return putting(row.key, door.server, now, AGAIN) if publishing.put_back is None and held in (was, now) else None


def putting(name: str, server: str, site: Site | None, variant: str) -> Press:
    """The press that leaves ``name`` as ``site`` has it, or serves it no more."""

    sends = {"hostname": name, "server": server}
    if site is None:
        sends["remove"] = "on"
    else:
        sends |= {"upstream": site.upstream, "snippet": site.snippet, "note": site.note}
    return Press(PUBLISH, variant=variant, sends=sends)


REVIEW = StepSpec("Approval", _approval, PERSON)
NAME_GONE = StepSpec(
    "Name removed",
    _name,
    "adguard",
    applies=lambda publishing: publishing.removes,
    asked=PERSON,
    then=Then(OperationRequest.Action.DELETE, name_gone),
)
WRITTEN = StepSpec(
    "Written",
    _reads(_WRITTEN, lambda publishing, said: _done(said, url=_commit(publishing, said))),
    GITHUB,
    asked=PERSON,
    then=Then(OperationRequest.Action.PUBLISH, site_answers),
)
MERGED = StepSpec("Merged", _reads(_MERGED, lambda _publishing, said: _pull_request(said)), GITHUB, asked=WRITTEN)
CADDYFILE = StepSpec("Caddyfile", _caddyfile, PERSON, takes=APPROVE)
SERVED = StepSpec(
    "On the server",
    _reads(_SERVED, lambda publishing, said: _done(said, publishing.names["server"])),
    HOST,
    asked=MERGED,
)
ANSWERS = StepSpec("Answers", _reads(_ANSWERED, _sites), HOST, asked=SERVED)
PUT_BACK = StepSpec("Put back", _undone, GITHUB, asked=ANSWERS)
NAMED = StepSpec("Name in DNS", _name, "adguard", applies=lambda publishing: not publishing.removes, asked=ANSWERS)

# The example estate's site (``example_estate.site_steps``).
_MONITOR = "monitor.example.com"

SITE = SequenceSpec(
    WORKFLOW,
    (REVIEW, NAME_GONE, WRITTEN, MERGED, CADDYFILE, SERVED, ANSWERS, PUT_BACK, NAMED),
    about=_about,
    subject=lambda filed: Publishing(filed) if filed.runs or filed.held else None,
    stands_on=None,
    press=_press,
    shows=lambda publishing: approving(None, publishing) if publishing.waits_for else None,
    follows="run",
    once_ended=_once_ended,
    examples={
        "going": Example("site-going", _MONITOR, SERVED, RUNNING, row="waiting"),
        "waits": Example("site-waits", _MONITOR, CADDYFILE, IDLE, CADDYFILE, row="approve"),
        "put-back": Example("site-put-back", _MONITOR, ANSWERS, FAILED, row="yours"),
        "done": Example("site-done", _MONITOR, row="yours"),
    },
)


def sequences() -> tuple[SequenceSpec[Any], ...]:
    """The workflow a published site goes through."""

    return (SITE,)
