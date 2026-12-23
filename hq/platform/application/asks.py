"""Asking for work that outlives the request, and saying how it stands.

A request for work that can wait on something outside the process records the
ask (a read request for the controller, a job for the runner) and answers at
once; the work reports where its result is stored. One shape says how it
stands (``Standing``) whichever mechanism does it, drawn from what is stored by
one control (``partials/_ask.html``), which a page asks for again while the
work is live (``Ask.follows``, ``core.live``).
"""

import hashlib
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from math import ceil
from typing import TYPE_CHECKING, Annotated, Any, Literal, TypedDict, cast
from urllib.parse import urlsplit

from django.contrib import messages
from django.http import HttpRequest, HttpResponse, QueryDict
from django.shortcuts import redirect
from django.utils import timezone

lazy from hq.domains.control_plane.models import ApprovalRequest, ApprovalState, ReadRequest
lazy from hq.domains.control_plane.providers import registry_label
lazy from hq.domains.control_plane.reading_parts import WHOLE, refused_parts
lazy from hq.domains.jobs.models import JobState

from .derived_inputs import region
from .describe import Describe, listed
from .labels import restates
from .moments import Elapsed, Span
from .projection import projected
from .quoted import Quoted
from .record_errors import Sentence, worded
from .routes import reverse
from .tone import Phrase, Tone, Toned
from .ui import button_classes, ended
lazy from .action_links import READ_NOW_CAPABILITY, read_now_payload
lazy from .cadence import every_sweep
lazy from .facts import stored_snapshots
lazy from .read_requests import ReadMoments, forced_kinds, read_request_lifetime
lazy from .refusal_codes import Code
lazy from .refusal_status import refusal_of, refusal_response, refuse
lazy from .resource_operations import ASKED_ACTION
lazy from .security import safe_next
lazy from .web_writes import execute_posted, run_posted, scripted
lazy from .work_runs import asked_operation

if TYPE_CHECKING:
    from .command_routes import Runs

IDLE = "idle"
QUEUED = "queued"
RUNNING = "running"
DONE = "done"
FAILED = "failed"
LIVE = frozenset({QUEUED, RUNNING})


def _state_said(state: str) -> Phrase:
    """A state in the words and tone of the first job state that stands so
    (``JobState.stands``), failed as Failed; none while idle."""

    said = next((each for each in JobState if each.stands == state), None)
    return Phrase(said.label, said.tone) if said else Phrase("")


# What asked-for work says while it waits its turn, and while a read is under way.
WAITING = Phrase("Waiting…", Tone.ATTENTION)
REFRESHING = "Refreshing…"
# What a refused press says in a table's cell, the word that opens why.
BLOCKED = "Blocked"
# What a read says once it is in, and the link a page offers to a newer reading
# it could not draw in place.
REFRESHED = "Refreshed just now."
SHOW_NEWER = "Show the newer reading"
# What work whose author said nothing of how it ended states.
UNSTATED = Quoted("")
# What a saved change says of when it reaches the live system.
APPLIES_SHORTLY = "HQ applies it shortly."
# Where a read nobody took is looked into: the controller's own page.
CONTROLLER_PAGE = "control_plane:controller"


class StandingAnswer(TypedDict):
    """How one piece of asked-for work stands."""

    state: Annotated[str, Describe(ended(f"Where the work stands: {listed((IDLE, QUEUED, RUNNING, DONE, FAILED))}"))]
    label: Annotated[str, Describe("Where it stands, in the words a page shows.")]
    tone: Annotated[str, Describe("The tone a page colors that label in; empty while nothing was asked.")]
    live: Annotated[bool, Describe("Whether the work is still under way.")]
    note: Annotated[str, Describe("What the work is doing, or how it ended, in a sentence.")]
    stated: Annotated[
        str, Describe("What the work's own author said of how it ended, as written; empty when it said nothing.")
    ]
    seconds: Annotated[int, Describe("How long ago the work was asked for, in whole seconds; 0 when it was not.")]
    percent: Annotated[int | None, Describe("How far along the work is, where it knows; null where it does not.")]
    url: Annotated[str, Describe("The work's own page: a playbook run's or a scan's; empty where it has none.")]


@dataclass(frozen=True, slots=True)
class Standing:
    """How one piece of asked-for work stands; a capability answers with ``as_json``."""

    state: str = IDLE
    # What it is doing, or how it ended, in a sentence.
    note: str = ""
    # When it was asked for.
    since: datetime | None = None
    # How far along, where the work knows.
    percent: int | None = None
    # The state in words, where the work's own record has them, a ``Phrase``
    # where they carry their own tone; else ``_state_said``.
    word: str = ""
    # The work's own page, where it has one.
    url: str = ""
    # What its author said of how it ended (a playbook's failed task), as
    # written: beside ``note``, never in it.
    stated: Quoted = UNSTATED
    # When it stops standing as it does with no change anyone hears of: the
    # end of a read's wait, past which nobody answering is a failure.
    until: datetime | None = None
    # When it finished, well or not, None while it has not or nothing says.
    ended: datetime | None = None
    # Whether it is work of HQ's own, which HQ knows however old any reading is.
    own: bool = False

    def __post_init__(self) -> None:
        # Every caller says how its work stands through here, so a sentence
        # that only says the state's word again ("Waiting" and "Waiting…") is
        # dropped once, for every control, and the word stands alone. A
        # declared state is said in its label and its tone, never its value.
        if isinstance(self.word, Toned):
            object.__setattr__(self, "word", Phrase(self.word.label, self.word.tone))
        if restates(self.note, self.label):
            object.__setattr__(self, "note", "")

    @property
    def live(self) -> bool:
        return self.state in LIVE

    @property
    def label(self) -> str:
        return self.word or _state_said(self.state)

    @property
    def tone(self) -> str:
        """The tone its label is colored in, the one the page and the script draw; "" while idle."""

        return getattr(self.word, "tone", "") or _state_said(self.state).tone

    @property
    def said(self) -> str:
        """Its label and its sentence, as one line says them."""

        return f"{self.label}: {self.note}" if self.note else self.label

    @property
    def mark(self) -> Toned | None:
        """Where it stands as the declared state its pill draws: the one its
        word names, else the job state that stands so; None while idle."""

        return next((each for each in (*ApprovalState, *JobState) if each.label == self.word), None) or next(
            (each for each in JobState if each.stands == self.state and self.state != IDLE), None
        )

    @property
    def seconds(self) -> int:
        return 0 if self.since is None else Elapsed(self.since)

    @property
    def left(self) -> int | None:
        """Whole seconds until ``until``, where it is set; the page asks again then."""

        return None if self.until is None else max(1, ceil((self.until - timezone.now()).total_seconds()))

    @classmethod
    def of(cls, said: StandingAnswer) -> Standing:
        """The standing a command answered with ``as_json``."""

        since = timezone.now() - timedelta(seconds=said["seconds"]) if said["seconds"] else None
        return cls(
            said["state"],
            said["note"],
            since=since,
            percent=said["percent"],
            word=Phrase(said["label"], said["tone"]),
            url=said["url"],
            stated=Quoted(said["stated"]),
        )

    def as_json(self) -> StandingAnswer:
        return {
            "state": self.state,
            "label": self.label,
            "tone": self.tone,
            "live": self.live,
            "note": self.note,
            "stated": self.stated,
            "seconds": self.seconds,
            "percent": self.percent,
            "url": self.url,
        }


def waits_for_person(held: ApprovalRequest) -> Standing:
    """How a request held for a person stands until one decides, linked to its page."""

    page = reverse("approvals:request", kwargs={"approval_id": held.pk})
    return Standing(since=held.created_at, word=ApprovalState.PENDING, url=page)


def approval_of(held: ApprovalRequest) -> Standing:
    """How a held request stands: waiting for a person, or as it was decided."""

    return waits_for_person(held) if held.state == held.State.PENDING else decided(held)


def decided(held: ApprovalRequest) -> Standing:
    """How a held request stands once it was decided, or lapsed: done where it was approved."""

    state = DONE if held.state == held.State.APPROVED else FAILED
    at, url = held.decided_at, waits_for_person(held).url
    return Standing(state, held.decision_note, since=at, ended=at, word=ApprovalState(held.state), url=url)


@dataclass(frozen=True, slots=True)
class Ask:
    """One "do this now" control: what its button posts, and how the work it
    last asked for stands. Usable wherever a ``PageAction`` is, and on its own
    in a page's body.
    """

    label: str
    url: str
    standing: Standing = field(default_factory=Standing)
    # The read set (``core.live``) its work is drawn from, which the page
    # hears change while the work is live and draws the control again from.
    follows: str = ""
    # A CSS selector for the part of the page the result shows in, fetched
    # again when the work ends; without one, the page's content.
    refresh: str = ""
    name: str = "action"
    value: str = ""
    title: str = ""
    primary: bool = False
    compact: bool = False
    # Why it is refused now, "" while it is usable: its note says it, or
    # the part drawing it does (a step, a notice), never a title alone.
    refusal: str = ""
    # The ``refresh`` part draws how the work ended, failure included.
    outcome: bool = False
    # Its work ended well and the reading that shows what it changed is not
    # in yet, so the page still follows ``follows``.
    settling: bool = False
    # What tells this control apart from another of the same ask on one page
    # (a panel's), each standing as its own work does.
    of: str = ""
    # A PageAction is a link or a post; this is neither, and says so.
    danger = keeps = boxed = False
    method = "post"
    modal = ""

    @property
    def asked(self) -> Ask:
        """The ask a page draws for this control, as a ``PageAction`` names
        the one it carries."""

        return self

    def __post_init__(self) -> None:
        # A set nothing pulses for would leave the control under way for good.
        if self.follows:
            region(self.follows)

    @property
    def following(self) -> bool:
        """Whether the page asks for it again as ``follows`` changes."""

        return self.standing.live or self.settling

    @property
    def said(self) -> str:
        """Its note whole, as the line a row opens to says it: why it is
        refused, else how its work stands; "" with nothing to say."""

        if self.refusal:
            return self.refusal
        return self.standing.said if self.standing.state != IDLE and self.standing.note else ""

    @property
    def word(self) -> str:
        """Its state's word, as a table's cell shows it: Blocked while refused."""

        return BLOCKED if self.refusal else self.standing.label

    @property
    def anchor(self) -> str:
        """The control's id on its page, the same each time the page draws it."""

        return f"ask-{hashlib.sha256(f'{self.url} {self.value} {self.of}'.encode()).hexdigest()[:12]}"

    @property
    def look(self) -> str:
        """How its button looks (``ui.BUTTON_LOOKS``)."""

        return " ".join((*(("primary",) if self.primary else ()), *(("compact",) if self.compact else ())))

    @property
    def css(self) -> str:
        return button_classes(self.look)


def operation_ask(capability: str, target: str, label: str, url: str, *, title: str, primary: bool) -> Ask | None:
    """The press of the command ``capability`` on ``target`` that asks the
    controller for its verb, saying how the operation it last asked for
    stands until its result is read; None for a command that asks for none.
    A read asked of the controller stands as the read its address names."""

    if capability == READ_NOW_CAPABILITY:
        return read_ask(label, url, title=title, primary=primary)
    action = ASKED_ACTION.get(capability)
    if action is None or not target:
        return None
    followed = asked_operation(target, action)
    return Ask(
        label,
        url,
        standing=followed.standing,
        follows="estate",
        settling=followed.settling,
        title=title,
        primary=primary,
    )


def read_ask(label: str, url: str, *, title: str, primary: bool = False, compact: bool = False) -> Ask:
    """The press of a read asked of the controller at ``url``, standing as that read does."""

    return Ask(
        label, url, standing=read_now_standing(url), follows="estate", title=title, primary=primary, compact=compact
    )


# Each ask's answer extends AskedAnswer, so each field is described once here.
type AskedMessage = Annotated[
    str, Describe("What asking did, in the sentence a page shows; empty where it says nothing.")
]


class AskedAnswer(TypedDict):
    """What every ask answers, whichever worker does the work."""

    ok: Literal[True]
    standing: StandingAnswer
    message: AskedMessage


@dataclass(frozen=True, slots=True)
class Asked:
    """What an ask answers: how its work stands, and the sentence a page
    without script shows. A capability answers ``answer()``; a page reads it
    back with ``of``."""

    standing: Standing
    message: str = ""

    @classmethod
    def of(cls, said: Mapping[str, Any]) -> Asked:
        """What a capability answered; one held for approval has no work
        under way yet, and its message says so."""

        standing = Standing.of(said["standing"]) if "standing" in said else Standing()
        return cls(standing, str(said.get("message", "")))

    def answer(self) -> AskedAnswer:
        return {"ok": True, "standing": self.standing.as_json(), "message": self.message}


# The mode an ask's route runs its command in (``pages.Runs``): one press,
# answered at once. Only the ask's own button is sent there; any other control
# for the command still opens the command's form.
ASK = "ask"


class AskMixin:
    """The view an ``Ask``'s button posts to, declared by what it asks: it
    runs ``capability`` as the person who pressed it and answers at once, a
    refusal as failed work in the refusal's own sentence."""

    http_method_names: Sequence[str] = ("post",)
    back_to: str

    @property
    def capability(self) -> str:
        raise NotImplementedError

    @property
    def runs(self) -> Runs:
        return ((self.capability, ASK),)

    def back(self) -> str:
        return reverse(self.back_to)

    def went_back(self, request: HttpRequest) -> str:
        """The page it was pressed on, never the page that asked for it (a
        confirmation drawn at its own address), which ``back`` stands for."""

        went = safe_next(request, fallback=self.back())
        return self.back() if urlsplit(went).path == request.path else went

    def payload(self) -> dict[str, Any]:
        return {}

    def target(self) -> str | None:
        return None

    def cannot(self) -> Sentence:
        """Why the person cannot ask at all, before anything runs; "" when they can."""

        return worded("")

    def answered(self, request: HttpRequest) -> HttpResponse:
        """What the page's script is answered with once the ask ran: the page
        it was pressed on, which draws the control from what is stored."""

        return redirect(self.went_back(request))

    def post(self, request: HttpRequest, *args: Any, **kwargs: Any) -> HttpResponse:
        """The ask run as the person who pressed it. To the page's script: the
        page again (``answered``), or a refusal's sentence. To a plain form
        post: back there, and the ask's sentence."""

        if said := self.cannot():
            if scripted(request):
                return refusal_response(refuse(Code.FORBIDDEN, said))
            messages.error(request, said)
            return redirect(self.went_back(request))
        # A script's ask is answered with the control drawn again, so its
        # answer's sentence is said only to a plain post, and work that failed
        # as it was asked, which nothing stores, is said as a refusal.
        call = (request, self.capability, self.payload())
        if scripted(request):
            answer = run_posted(*call, target=self.target()).answer
            if not answer.get("ok"):
                return refusal_response(answer)
            standing = Asked.of(answer).standing
            if standing.state == FAILED:
                return refusal_response(refuse(Code.WORK_FAILED, standing.note))
            return self.answered(request)
        result = execute_posted(*call, target=self.target())
        asked = Asked.of(result) if result.get("ok") else Asked(Standing(FAILED, refusal_of(result).said))
        failed = asked.standing.state == FAILED
        if (failed or not result.get("message")) and (note := asked.message or asked.standing.note):
            (messages.error if failed else messages.success)(request, note)
        return redirect(self.went_back(request))


# ----- Reads the controller takes ---------------------------------------------


def asked_read(kinds: Iterable[str], asked: datetime, *, connection_ref: str = "", message: str = "") -> Asked:
    """What an ask for a read of ``kinds`` (none: every kind) at ``asked`` answers."""

    return Asked(read_standing(tuple(kinds), asked, connection_ref=connection_ref), message)


def read_now_standing(url: str) -> Standing:
    """How the read a Read now control posting to ``url`` asks for stands, from
    the requests it stores: under way while it is, failed with why until it is
    asked again, and idle once it ended well, the page showing what it stored."""

    payload = read_now_payload(QueryDict(urlsplit(url).query))
    refs = cast(list[str], payload.get("connection_refs", []))
    kinds = cast(list[str], payload.get("kinds", []))
    every = bool(payload.get("every_connection"))

    def asks_for(ref: str, kind: str) -> bool:
        if every:
            return not ref and not kind
        return (not kind and ref in refs) or (not ref and kind in kinds)

    asked = max((at for ref, kind, at in _asked() if asks_for(ref, kind)), default=None)
    if asked is None:
        return Standing()
    forced = (*kinds, *(kind for ref in refs for kind in forced_kinds(ref, "") or ()))
    ref = refs[0] if len(refs) == 1 and not kinds else ""
    return _drawn(read_standing(dict.fromkeys(forced), asked, connection_ref=ref))


def kind_read_standing(kind: str) -> Standing:
    """How the last ask for a read of ``kind`` stands, as a Read now control
    of that kind draws it (``read_now_standing``)."""

    asked = max((at for ref, asked_kind, at in _asked() if not ref and asked_kind == kind), default=None)
    return Standing() if asked is None else _drawn(read_standing((kind,), asked))


def _drawn(standing: Standing) -> Standing:
    """A read's standing as its control draws it: idle once it ended well,
    the page showing what it stored."""

    return standing if standing.live or standing.state == FAILED else Standing()


@projected
def _asked() -> list[tuple[str, str, datetime]]:
    """Every read a person asked for that the controller's sweep has not
    settled, read once for every control a page draws: one past its wait
    stands failed until then, or until it is asked again."""

    found = ReadRequest.objects.filter(subject="")
    return list(found.values_list("connection_ref", "kind", "requested_at"))


def _untried(asked: datetime) -> Standing:
    """How a read asked for at ``asked``, and not yet answered, stands: under
    way once the controller has arrived since, waiting while one is due, and
    failed when none is arriving to take it. Readings in a database copied from
    elsewhere are no controller of this HQ's (``WorkerStanding.here``)."""

    controller = ReadMoments.now().controller
    until = asked + read_request_lifetime()
    if controller.here and controller.seen_at is not None and controller.seen_at > asked:
        return Standing(RUNNING, REFRESHING, since=asked, until=until)
    if untaken := controller.cannot("refresh"):
        return Standing(FAILED, untaken, since=asked, url=reverse(CONTROLLER_PAGE))
    return Standing(QUEUED, REFRESHING, since=asked, until=until)


def read_standing(kinds: Iterable[str], asked: datetime, *, connection_ref: str = "") -> Standing:
    """How a read the controller was asked for at ``asked`` stands.

    Three stored facts decide it and nothing is asked of anyone: whether what
    it forces was read since (``ReadMoments.answered``), and when the
    controller last arrived.
    """

    # No kinds named is every kind a sweep reads.
    wanted = tuple(sorted(set(kinds))) or None
    if not ReadMoments.now().answered(asked, wanted, connection_ref):
        if timezone.now() - asked > read_request_lifetime():
            return Standing(
                FAILED,
                f"The controller did not answer within {Span(read_request_lifetime())}.",
                since=asked,
                url=reverse(CONTROLLER_PAGE),
            )
        return _untried(asked)
    snapshots = [
        snapshot
        for kind, rows in stored_snapshots().items()
        if (kind in wanted if wanted else every_sweep(kind))
        for snapshot in rows
    ]
    failed = [snapshot for snapshot in snapshots if not snapshot.reachable]
    if failed:
        first = failed[0]
        return Standing(FAILED, first.error or f"{registry_label(first.kind)} could not be read.", since=asked)
    refused = [
        refusal
        for snapshot in snapshots
        for refusal in refused_parts(snapshot)
        if refusal.part.name == WHOLE and not refusal.scope
    ]
    if refused:
        return Standing(FAILED, ended(refused[0].phrase), since=asked)
    return Standing(DONE, REFRESHED, since=asked)
