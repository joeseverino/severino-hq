"""Asking for work that outlives the request, and saying how it stands.

A request for work that can wait on something outside the process records the
ask (a read request for the controller, a job for the runner) and answers at
once; the work reports where its result is stored. One shape says how it
stands (``Standing``) whichever mechanism does it, drawn from what is stored by
one control (``partials/_ask.html``), which a page asks for again while the
work is live (``Ask.follows``, ``core.live``).
"""

import hashlib
import re
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from functools import partial
from math import ceil
from typing import Annotated, Any, ClassVar, Literal, TypedDict, cast
from urllib.parse import urlsplit

from django.contrib import messages
from django.http import HttpRequest, HttpResponse, QueryDict
from django.shortcuts import redirect
from django.utils import timezone

lazy from hq.domains.control_plane.models import ReadRequest
lazy from hq.domains.control_plane.providers import registry_label
lazy from hq.domains.control_plane.reading_parts import WHOLE, refused_parts
lazy from hq.domains.jobs.models import JobState

from .derived_inputs import region
from .describe import Describe, listed
from .moments import Elapsed, Span
from .projection import read_once
from .quoted import Quoted
from .record_errors import Sentence, worded
from .routes import reverse
from .tone import Phrase, Tone, words_and_tone
from .ui import button_classes, ended
lazy from . import cadence
lazy from .action_links import READ_NOW_CAPABILITY, read_now_payload
lazy from .cadence import every_sweep
lazy from .facts import stored_snapshots
lazy from .read_requests import ReadMoments, forced_kinds, read_request_lifetime
lazy from .refusal_status import refusal_of, refusal_response
lazy from .resource_operations import ASKED_ACTION
lazy from .security import safe_next
lazy from .web_writes import execute_posted, run_posted
lazy from .work_runs import asked_operation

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
# What a read says once it is in, and what a page says of a newer reading it
# could not draw in place, with the link that loads it.
REFRESHED = "Refreshed just now."
NEWER_READING = "A newer reading is in."
SHOW_NEWER = "Show the reading"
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


def _bare(said: str) -> str:
    return said.strip().rstrip(".…").strip().casefold()


def restates(sentence: str, word: str) -> bool:
    """Whether ``sentence`` says nothing ``word`` does not, its stops aside."""

    return bool(sentence) and _bare(sentence) == _bare(word)


def said_in(sentence: str, said: str) -> bool:
    """Whether ``said`` already says ``sentence`` in whole words, its stops aside."""

    return bool(sentence) and re.search(rf"\b{re.escape(_bare(sentence))}\b", _bare(said)) is not None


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

    def __post_init__(self) -> None:
        # Every caller says how its work stands through here, so a sentence
        # that only says the state's word again ("Waiting" and "Waiting…") is
        # dropped once, for every control, and the word stands alone.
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

        return words_and_tone(self.word)[1] or _state_said(self.state).tone

    @property
    def said(self) -> str:
        """Its label and its sentence, as one line says them."""

        return f"{self.label}: {self.note}" if self.note else self.label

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
    # Shown but not usable, with ``title`` saying why.
    disabled: bool = False
    # The ``refresh`` part draws how the work ended, failure included.
    outcome: bool = False
    # Its work ended well and the reading that shows what it changed is not
    # in yet, so the page still follows ``follows``.
    settling: bool = False
    # What tells this control apart from another of the same ask on one page
    # (a panel's), each standing as its own work does.
    of: str = ""
    # A PageAction is a link or a post; this is neither, and says so.
    danger = False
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

    http_method_names: ClassVar[list[str]] = ["post"]
    capability: str
    back_to: str

    @property
    def runs(self) -> tuple[tuple[str, str], ...]:
        return ((self.capability, ASK),)

    def back(self) -> str:
        return reverse(self.back_to)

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

        return redirect(safe_next(request, fallback=self.back()))

    def post(self, request: HttpRequest, *args: Any, **kwargs: Any) -> HttpResponse:
        if said := self.cannot():
            if _scripted(request):
                return _said(said, 403)
            messages.error(request, said)
            return redirect(safe_next(request, fallback=self.back()))
        answered = partial(self.answered, request)
        return asked_answer(request, self.capability, self.payload(), self.target(), self.back(), answered)


def asked_answer(
    request: HttpRequest,
    capability: str,
    payload: dict[str, Any],
    target: str | None,
    back: str,
    answered: Callable[[], HttpResponse] | None = None,
) -> HttpResponse:
    """A press of an ask, ``capability`` run on ``target`` as the person who
    pressed it. To the page's script: the page again (``answered``, else
    ``next`` or ``back``), or a refusal's sentence. To a plain form post:
    back there, and the ask's sentence."""

    # A script's ask is answered with the control drawn again, so its
    # answer's sentence is said only to a plain post, and work that failed
    # as it was asked, which nothing stores, is said as a refusal.
    call = (request, capability, payload)
    if _scripted(request):
        answer = run_posted(*call, target=target).answer
        if not answer.get("ok"):
            return refusal_response(answer)
        standing = Asked.of(answer).standing
        if standing.state == FAILED:
            return _said(standing.note, 409)
        return answered() if answered else redirect(safe_next(request, fallback=back))
    result = execute_posted(*call, target=target)
    asked = Asked.of(result) if result.get("ok") else Asked(Standing(FAILED, refusal_of(result).message))
    failed = asked.standing.state == FAILED
    if (failed or not result.get("message")) and (note := asked.message or asked.standing.note):
        (messages.error if failed else messages.success)(request, note)
    return redirect(safe_next(request, fallback=back))


def _scripted(request: HttpRequest) -> bool:
    return request.headers.get("X-Requested-With") == "XMLHttpRequest"


def _said(sentence: str, status: int) -> HttpResponse:
    return HttpResponse(sentence, status=status, content_type="text/plain; charset=utf-8")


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

    asked = max((at for ref, kind, at in read_once(_ASKED, _asked) if asks_for(ref, kind)), default=None)
    if asked is None:
        return Standing()
    forced = (*kinds, *(kind for ref in refs for kind in forced_kinds(ref, "") or ()))
    ref = refs[0] if len(refs) == 1 and not kinds else ""
    return _drawn(read_standing(dict.fromkeys(forced), asked, connection_ref=ref))


def kind_read_standing(kind: str) -> Standing:
    """How the last ask for a read of ``kind`` stands, as a Read now control
    of that kind draws it (``read_now_standing``)."""

    asked = max(
        (at for ref, asked_kind, at in read_once(_ASKED, _asked) if not ref and asked_kind == kind), default=None
    )
    return Standing() if asked is None else _drawn(read_standing((kind,), asked))


def _drawn(standing: Standing) -> Standing:
    """A read's standing as its control draws it: idle once it ended well,
    the page showing what it stored."""

    return standing if standing.live or standing.state == FAILED else Standing()


_ASKED = "asks.read_now"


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

    controller = cadence.controller_standing()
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
