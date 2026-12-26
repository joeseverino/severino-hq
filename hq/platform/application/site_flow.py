"""A site's way from the press to the name that leads to it, declared as a
sequence: its line saved to git, loaded by its server and answering, then its
name. The first three are one action of the controller's, each step as its
lease says it while it runs and as its report says it once it ended
(``CaddyPublishStatus``), so the one under way is the first it has not said.
A server brought to what git holds goes through the same, with nothing to save."""

from collections.abc import Callable, Mapping
from dataclasses import dataclass, replace
from datetime import datetime
from functools import cached_property
from itertools import takewhile
from typing import TYPE_CHECKING, Any

from django.utils.text import get_text_list

from hq.domains.control_plane.models import ApprovalRequest, OperationRequest
from hq.domains.control_plane.observations.caddy import CaddySite
from hq.domains.control_plane.observations.github import PROVIDER as GITHUB
from hq.domains.control_plane.observations.host import PROVIDER as HOST
from hq.domains.control_plane.provider_adapters.caddy import (
    CaddyAnswered,
    CaddyApplied,
    CaddyMerge,
    CaddyPublishStatus,
    CaddySiteAnswer,
    publish_title,
)

from .action_links import ActionLink, Press
from .asks import DONE, FAILED, IDLE, QUEUED, RUNNING, Standing
from .findings.model import Finding, FindingEstate, FindingRule, Level
from .findings.steps import ByHand, Do, Yours
from .labels import capfirst
from .moments import moment
from .references import Kind
from .sequence_steps import PERSON, Step
from .sequences import Example, Filed, Read, SequenceSpec, StepSpec, Then
from .site_publish import (
    AGAIN,
    APPROVE,
    PUBLISH,
    REMOVE,
    RETRY,
    REVIEW,
    UNDO,
    WORKFLOW,
    site_answers,
)
from .site_servers import Behind, Reason, folder_of, line_url, resolves, site_servers, status_of
from .tone import Phrase, Tone
from .ui import counted
from .work_runs import NEEDS_YOU
lazy from .instance_rows import carried
lazy from .resource_operations import refusal
lazy from .work_runs import standing

if TYPE_CHECKING:
    from hq.domains.control_plane.models import WorkflowInstance

type Said = CaddyMerge | CaddyApplied | CaddyAnswered

# What the controller's action goes through, in order, by its status.
_MERGED, _APPLIED, _ANSWERED = ORDER = ("merged", "applied", "answered")


@dataclass(frozen=True)
class Publishing:
    """One change of one site, or a server brought to what git holds, as the
    work filed in its instance says it."""

    filed: Filed

    @cached_property
    def names(self) -> Mapping[str, str]:
        return carried(self.filed.row).names if self.filed.row is not None else {}

    @property
    def loads(self) -> bool:
        """Whether it brings a server to what git holds and changes nothing there."""

        return self.names.get("hostname") == self.names.get("server")

    @property
    def about(self) -> str:
        names = self.names
        moved = next(iter(carried(self.filed.row).moves), None) if self.filed.row is not None else None
        # A name alone may be what goes, where no line of the server's holds it.
        was = (moved.before if moved is not None else "") or names.get("name")
        return publish_title(
            names.get("server", ""), names.get("hostname", ""), was=was, now=moved.after if moved is not None else ""
        )

    @cached_property
    def publishes(self) -> tuple[OperationRequest, ...]:
        """Each time the controller was asked, newest first."""

        return tuple(run for run in self.filed.runs if run.action == OperationRequest.Action.PUBLISH)

    @property
    def work(self) -> OperationRequest | None:
        return next(iter(self.publishes), None)

    @cached_property
    def status(self) -> CaddyPublishStatus:
        return status_of(self.work)

    @property
    def waits_for(self) -> str:
        """The Caddyfile the server waits to have approved, by its blob; "" for none."""

        return self.status.waits_for

    def reached(self, at: str) -> Said | None:
        """What the newest ask that got to ``at`` said of it."""

        return next((said for each in self.publishes if (said := getattr(status_of(each), at))), None)

    @cached_property
    def through(self) -> tuple[str, ...]:
        return ORDER[1:] if self.loads else ORDER

    @cached_property
    def stopped_at(self) -> str:
        """The step it failed at, "" while it has not."""

        if self.work is None or self.work.state != OperationRequest.State.FAILED:
            return ""
        return (
            _ANSWERED if self.status.answered else next((at for at in self.through if not self.reached(at)), _APPLIED)
        )


def _reads(at: str, tells: Callable[[Publishing, Any], Read]) -> Callable[[Publishing], Read | None]:
    """The reader of the controller's step ``at``: as its status ``tells``
    it, else under way where it is the first not said, else waiting."""

    def read(publishing: Publishing) -> Read | None:
        work, said = publishing.work, publishing.reached(at)
        if work is not None and publishing.stopped_at == at:
            refused = publishing.status.refused
            told = capfirst(refused["said"] if refused else str((work.result or {}).get("message") or ""))
            parts = tells(publishing, said).parts if said else ()
            over = moment(said.at) if said else work.completed_at
            names = publishing.names
            url = line_url(names["repository"], names["server"], refused) if refused else ""
            return Read(Standing(FAILED, told, since=_began(publishing, at), ended=over, url=url, own=True), parts)
        if said:
            return _timed(tells(publishing, said), _began(publishing, at))
        if work is None or publishing.waits_for:
            return Read(Standing(IDLE))
        if work.completed_at is not None:
            return None
        if at != next(each for each in publishing.through if not publishing.reached(each)):
            return Read(Standing(IDLE))
        ends = (moment(done.at) for each in publishing.through if (done := publishing.reached(each)))
        since = max(filter(None, (work.claimed_at, *ends)), default=None)
        if work.lease is None:
            # Why its turn has not come, on its own page, which cancels it: a release of the server's apps has it to itself.
            return Read(replace(standing(work), state=QUEUED, since=since))
        return Read(Standing(RUNNING, since=since, own=True))

    return read


def _timed(read: Read, began: datetime | None) -> Read:
    return replace(read, standing=replace(read.standing, since=began))


def _began(publishing: Publishing, at: str) -> datetime | None:
    """When the step ``at`` began: as the one before it ended in the same ask, else as that was taken up."""

    ask = next((each for each in publishing.publishes if getattr(status_of(each), at)), None)
    if ask is None:
        return None
    before = (getattr(status_of(ask), each) for each in takewhile(lambda each: each != at, ORDER))
    return max(filter(None, (ask.claimed_at, *(moment(said.at) for said in before if said))), default=None)


def _done(said: Said, note: str = "", url: str = "", parts: tuple[Step, ...] = (), word: str = "") -> Read:
    return Read(Standing(DONE, note, ended=moment(said.at), word=word, url=url, own=True), parts)


def _pull_request(said: CaddyMerge) -> Read:
    return _done(said, f"#{said.number}", said.url)


def _answer(site: CaddySiteAnswer) -> Standing:
    if site.untrusted:
        return Standing(IDLE, word=Phrase("Certificate not trusted", Tone.ATTENTION))
    return Standing(DONE if site.answers else FAILED)


def _sites(said: CaddyAnswered) -> Read:
    parts = tuple(Step(each.name, _answer(each), by=HOST) for each in said.sites)
    if doubted := [each.name for each in said.sites if each.untrusted]:
        note = f"Give its server a certificate it trusts for {get_text_list(doubted, 'and')}"
        return _done(said, note, parts=parts, word=NEEDS_YOU)
    return _done(said, counted(len(parts), "site"), parts=parts)


def _asked(publishing: Publishing) -> ApprovalRequest | None:
    runs = publishing.filed.runs
    return runs[-1].approval if runs else publishing.filed.held


def _approval(publishing: Publishing) -> Read | None:
    held = _asked(publishing)
    return Read.asked_of(held) if held is not None else None


def _caddyfile(publishing: Publishing) -> Read | None:
    if publishing.waits_for:
        # One approval of a server's Caddyfile lets through all that waits for it.
        server = publishing.names["server"]
        each_waits = (each for each in SITE.now().values() if each.waits_for and each.names["server"] == server)
        first = next(each_waits, publishing)
        if first.filed.key != publishing.filed.key:
            url = SITE.url(first.filed.row or first.filed.key)
            return Read(Standing(IDLE, f"Approved with {first.about}", url=url))
        press = _press(publishing)
        url = press.reach[0] if press is not None else ""
        return Read(Standing(IDLE, f"Caddyfile changed in {publishing.names['repository']}", url=url), yours=True)
    let = next((each for each in publishing.publishes if (each.input or {}).get("approved")), None)
    return Read.approved(let) if let is not None else None


def _name(publishing: Publishing) -> Read | None:
    if works := [run for run in publishing.filed.runs if run.action != OperationRequest.Action.PUBLISH]:
        if len(works) == 1:
            return Read(standing(works[0]))
        parts = tuple(Step(each.title, standing(each), by="adguard") for each in reversed(works))
        at = next((part.standing.state for part in parts if not part.done), DONE)
        return Read(Standing(at, counted(len(parts), "name"), own=True), parts)
    if (refused := refusal(publishing.work)) is not None:
        return Read(refused)
    names = publishing.names
    if publishing.loads or publishing.stopped_at:
        return None
    if names.get("name") or names.get("answer"):
        return Read(Standing(IDLE))
    server = site_servers().get(names.get("server", ""))
    work = publishing.work
    if server is None or work is None or not publishing.status.answered or not (work.input or {}).get("now"):
        return None
    left = resolves(names["hostname"], server).unwritten
    return Read(Standing(DONE, left, word=NEEDS_YOU, own=True)) if left else None


def _undone(publishing: Publishing) -> Read | None:
    said = publishing.status.put_back
    return _timed(_pull_request(said), _began(publishing, "put_back")) if said else None


def _press(publishing: Publishing) -> Press | None:
    """The one approval of its server's Caddyfile, on the page that shows what changed in it."""

    if not publishing.waits_for:
        return None
    return Press(APPROVE, {"server": publishing.names["server"], "caddyfile": publishing.waits_for}, variant=REVIEW)


def _once_ended(row: WorkflowInstance) -> Press | None:
    """What is pressed once it is over: Undo while the site stands as this
    left it; for one put back, the form holding what was asked, or a removal
    again; and for one that failed with nothing to put back, the same again."""

    publishing = Publishing(Filed(row.key, row))
    names, work = publishing.names, publishing.work
    server = site_servers().get(names.get("server", ""))
    if work is None or server is None:
        return None
    done = work.state == OperationRequest.State.SUCCEEDED
    if publishing.loads:
        # HQ has it load again by itself, or its finding says what settles it.
        return None
    # What was asked, which the first ask alone carries: one sent again finds the line in git.
    asked = publishing.publishes[-1]
    was, now = ((asked.input or {}).get(at) for at in ("was", "now"))
    held = server.site(row.key)
    if held not in (was, now):
        return None
    if done:
        moved = was != now or (names["answer"] and names["led"])
        return putting(row.key, server.name, was, UNDO, undoes=str(asked.pk)) if held == now and moved else None
    return putting(row.key, server.name, now, RETRY if now and publishing.status.put_back else AGAIN)


def putting(name: str, server: str, site: CaddySite | None, variant: str = "", undoes: str = "") -> Press:
    """The press that leaves ``name`` as ``site`` has it, or serves it no
    more, on the page that shows what changes; one tried again opens the form, holding that."""

    named = {"hostname": name, "server": server} | ({"undoes": undoes} if undoes else {})
    if site is None:
        return Press(REMOVE, given=named, variant=variant)
    lines = named | {"upstream": site["upstream"], "snippet": site["snippet"], "note": site["note"]}
    return Press(PUBLISH, given=lines, variant=variant)


APPROVAL = StepSpec("Approval", _approval, PERSON)
SAVED = StepSpec(
    "Saved to git",
    _reads(_MERGED, lambda _publishing, said: _pull_request(said)),
    GITHUB,
    applies=lambda publishing: not publishing.loads,
    asked=PERSON,
    then=Then(OperationRequest.Action.PUBLISH, site_answers),
)
CADDYFILE = StepSpec("Caddyfile", _caddyfile, PERSON, takes=APPROVE)
SERVED = StepSpec(
    "Running",
    _reads(_APPLIED, lambda _publishing, said: _done(said)),
    HOST,
    asked=SAVED,
    on=lambda publishing: publishing.names["server"],
)
ANSWERS = StepSpec("Sites answering", _reads(_ANSWERED, lambda _publishing, said: _sites(said)), HOST, asked=SERVED)
UNDONE = StepSpec("Undone in git", _undone, GITHUB, asked=ANSWERS)
NAMED = StepSpec("DNS name", _name, "adguard", asked=ANSWERS)

# The example estate's site and its server (``example_estate.site_steps``).
_MONITOR, _EDGE = "monitor.example.com", "edge-01"

SITE = SequenceSpec(
    WORKFLOW,
    (APPROVAL, SAVED, CADDYFILE, SERVED, ANSWERS, UNDONE, NAMED),
    about=lambda publishing: publishing.about,
    subject=lambda filed: Publishing(filed) if filed.runs or filed.held else None,
    stands_on=None,
    press=_press,
    follows="run",
    once_ended=_once_ended,
    examples={
        "going": Example("site-going", _MONITOR, SERVED, RUNNING, row="waiting"),
        "waits": Example("site-waits", _MONITOR, CADDYFILE, IDLE, CADDYFILE, row="approve"),
        "put-back": Example("site-put-back", _MONITOR, ANSWERS, FAILED, row="yours"),
        "done": Example("site-done", _MONITOR, row="yours"),
        "moves": Example("site-moves", _MONITOR, row="yours"),
        "unwritten": Example("site-unwritten", "monitor.example.org", row="yours"),
        "untrusted": Example("site-untrusted", _MONITOR, row="yours"),
        "load-waits": Example("site-load-waits", _EDGE, CADDYFILE, IDLE, CADDYFILE, row="approve"),
        "load-refused": Example("site-load-refused", _EDGE, SERVED, FAILED, row="yours"),
    },
)


def sequences() -> tuple[SequenceSpec[Any], ...]:
    """The workflow a published site goes through."""

    return (SITE,)


def _behind(_estate: FindingEstate) -> tuple[Finding, ...]:
    found = []
    # What was asked first of each server whose Caddyfile waits: one item with its workflow, which offers the press.
    waits = {each.names["server"]: key for key, each in reversed(tuple(SITE.now().items())) if each.waits_for}
    for server in site_servers().values():
        behind, key = Behind.of(server), waits.get(server.name, "")
        if behind.reason is None:
            continue
        last, settles = behind.last.instance if behind.last is not None else None, behind.settles
        found.append(
            Finding(
                subject=Kind.MACHINE.of(server.name),
                claim=behind.reason.value.title,
                gist=behind.said,
                evidence=(("Folder", f"{server.repository} · {folder_of(server.name)}"),),
                primary=SITE.opens(key) if key else settles if isinstance(settles, ActionLink) else None,
                steps=(settles,) if isinstance(settles, Press | ByHand) else (),
                since=behind.since,
                until=behind.again if behind.reason is Reason.FAILED else None,
                decided=behind.reason is Reason.WAITS,
                instance=f"{WORKFLOW}:{key}" if key else last.name if last is not None else "",
            )
        )
    return tuple(found)


BEHIND = "server-behind-git"


# The one finding a server raises while it does not serve what git holds, or cannot be asked rightly.
RULES: tuple[FindingRule, ...] = (
    FindingRule(
        BEHIND,
        "Servers behind git",
        (Level(Tone.ATTENTION, "a server does not serve the sites its folder in git holds"),),
        _behind,
        remedy=Yours(
            Do("Settle what stops it. HQ has the server load its folder again by itself.", label="Read why"),
            "HQ loads what git holds and cannot tell what it should say.",
        ),
        clears="the server serves what its folder in git holds",
    ),
)
