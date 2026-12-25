"""How old a reading may be before it is out of date, per kind.

One answer for every surface, and nothing else decides it. A reading is *due*
once one cadence of its kind has passed, or when none was ever taken, so a
surface may ask for it, and *stale* once the tolerance has passed with no
newer reading, so a surface says it is out of date.

A kind read only when asked (``on_open``: its page opening, or HQ applying
it) ages while nobody asks, which is no fault. Its tolerance counts from an ask
instead: it is stale once an ask went unanswered that long, or its last reading
failed.
"""

from collections.abc import Callable, Mapping
from dataclasses import KW_ONLY, dataclass, replace
from datetime import datetime, timedelta
from functools import cache
from typing import TYPE_CHECKING, Final

lazy from django.core.exceptions import ImproperlyConfigured

lazy from hq.domains.control_plane.observations import OBSERVATIONS
lazy from hq.domains.control_plane.providers import PROVIDERS, keyless_reads, operator_label

from .absence import Absent, NotRead
from .answer_clock import reached
from .labels import as_later, dotted, lower_first, say
from .moments import Reworded, Span, when
from .pieces import Partial
from .process_caches import kept
from .tone import Phrase, Tone
lazy from . import plugins
lazy from .cadence import CONTROLLER_SILENT_AFTER, slowest_sweep_interval, ssh_probe_interval
lazy from .entity_links import provider_label
lazy from .page_reads import here, readers
lazy from .tables import Piece

if TYPE_CHECKING:
    from hq.domains.control_plane.models import ManagedResource

CURRENT = "current"
DUE = "due"
STALE = "stale"
NEVER = "never"

# What every page calls the moment its reading was taken.
LAST_READ: Final = "Last read"
# What every page calls a reading past its kind's tolerance.
OUT_OF_DATE: Final = "Out of date"
# What every page calls a reading whose last try failed.
COULD_NOT_READ = "Could not be read"
# What every page calls a thing whose connection has not answered since it was read.
NOT_READ: Final = "Not read"
# What every control that asks for a reading again now says.
READ_AGAIN = "Refresh"


def last_read(at: datetime | str | None) -> Phrase:
    """When a reading was taken, worded as of its reading (``moments.Reworded``)."""

    return say(t"{LAST_READ} {when(at)}")


@dataclass(frozen=True, slots=True)
class Age:
    """What a reading says of its age, ``partials/_reading_age.html`` its
    drawing: what a reader must act on first (out of date, or a try that
    failed) in its tone, then the moment it was taken where that moment is
    the fact, or why there is none. A value read on time says nothing of when
    it was read, so with none of these HQ draws nothing."""

    # What the drawing names its state by: a ``Freshness`` state, or "read"
    # for a moment alone.
    state: str
    at: datetime | None = None
    # When a try that failed was made, said after the moment.
    note: str = ""
    # What is wrong, which leads in its tone; "" while nothing is.
    lead: Phrase | str = ""
    absent: Absent | None = None
    later: bool = False

    def as_later(self) -> Age:
        """It as a later part of its line says it."""

        absent = self.absent and replace(self.absent, later=True)
        return replace(self, later=True, lead=as_later(self.lead), absent=absent)

    @property
    def read(self) -> str:
        """What its moment is called, where it stands on its line."""

        return lower_first(LAST_READ) if self.lead or self.later else LAST_READ

    @property
    def stale(self) -> bool:
        return bool(self.lead)

    @property
    def words(self) -> str:
        if self.absent:
            return self.absent.words
        return Reworded(_age_words, self.lead, self.read, self.at, self.note)


def _age_words(lead: str, read: str, at: datetime | None, note: str) -> str:
    return str(dotted(lead, f"{read} {when(at)}" if at else "", note))


def age_of(
    reading: Freshness | None = None,
    *,
    at: datetime | None = None,
    unread: Absent | None = None,
    tried: datetime | None = None,
) -> Age:
    """The one wording of a reading's age. Over its ``Freshness``: nothing
    while it is current, unless its kind is a heartbeat, whose moment is the
    fact; else what is wrong first, out of date or could not be read where a
    try that failed was made at ``tried``, then the moment. ``at`` is the
    moment alone, stated where the reading's own page says when it was read,
    and beside a ``Freshness`` asks for its moment while current too;
    ``unread`` why there is none."""

    if reading is not None:
        failed = say(t"tried {when(tried)}") if tried else ""
        if reading.observed_at is None:
            return Age(reading.state, note=failed, absent=reading.absent)
        wrong = COULD_NOT_READ if failed else OUT_OF_DATE * reading.stale
        if not wrong and not reading.read.heartbeat and at is None:
            return Age(reading.state)
        return Age(reading.state, reading.observed_at, failed, Phrase(wrong, Tone.ATTENTION) if wrong else "")
    if at is not None:
        return Age("read", at)
    return Age(NEVER, absent=unread)


def reading_age(
    reading: Freshness | None = None,
    *,
    at: datetime | None = None,
    unread: Absent | None = None,
    tried: datetime | None = None,
) -> Piece:
    """A reading's age as a table's cell draws it (``age_of``)."""

    age = age_of(reading, at=at, unread=unread, tried=tried)
    return Piece(Partial.READING_AGE, {"reading": reading, "at": at, "unread": unread, "tried": tried}, age.words)


# Cadence names for readings that are not observation kinds.
SSH_PROBE = "connection.ssh_probe"
PAGE_VISIT = "page.visit"
FIRST_SEEN = "attention.first-seen"
AVATAR = "auth.avatar"
CONTROLLER = "controller.heartbeat"

# What a page about one thing is assembled from is re-read when that page is
# opened and older than this. A provider API call, not a trip to a machine, so
# it may be asked sooner than a dashboard reading; an SSH connection keeps its
# own, slower, cadence however the page is opened.
VISIT_EVERY = timedelta(minutes=2)

# How long a reading asked for when a page opens may take to arrive. One takes
# seconds, so an ask still unanswered after this one never reached a reader.
ANSWER_WITHIN = timedelta(minutes=1)

# A read or hand-off that failed is asked again after this, not on every
# pass, whatever the cadence of its kind. GitHub's allowance is by the hour,
# so an hour also lets a read refused by its rate limit succeed.
RETRY_AFTER = timedelta(hours=1)


@dataclass(frozen=True, slots=True)
class ReadCadence:
    """How often a kind is read, and how old a reading may get before it is stale.

    An extension declares its kinds' in ``PluginIntegration.cadences``.
    """

    every: timedelta
    stale_after: timedelta
    _: KW_ONLY
    # Read only when a page opens, so ``stale_after`` counts from an
    # unanswered ask, never from the reading.
    on_open: bool = False
    # Its moment is the fact (a liveness heartbeat), so a page says it even
    # while current, where any other reading on time says nothing.
    heartbeat: bool = False

    def __post_init__(self) -> None:
        if self.every <= timedelta(0) or self.stale_after <= timedelta(0):
            raise ValueError("A read cadence's every and stale_after are positive.")

    @property
    def said(self) -> str:
        """How often it is read, in words: "every 5 minutes", "every hour"."""

        # One of a unit is said as the unit alone; the count and its unit hold on a non-breaking space.
        return f"every {Span(self.every).removeprefix('1\xa0')}"


def missed(every: timedelta, runs: int) -> ReadCadence:
    """The cadence of a reading taken ``every`` so often, stale once ``runs``
    of them have gone by with none newer."""

    return ReadCadence(every, every * runs)


def on_open(every: timedelta) -> ReadCadence:
    """The cadence of a reading asked for when its page opens and it is older
    than ``every``, out of date only when an ask goes unanswered."""

    return ReadCadence(every, ANSWER_WITHIN, on_open=True)


# The cadences the host names itself, each read as its kind is judged; an
# observation kind is the host's too.
_NAMED: Mapping[str, Callable[[], ReadCadence]] = {
    PAGE_VISIT: lambda: on_open(VISIT_EVERY),
    SSH_PROBE: lambda: missed(ssh_probe_interval(), 2),
    # A look at what is open derives the whole queue, so a report is followed
    # by one at most this often. A new item is dated by a look only while the
    # look before it is current; past that it began somewhere in a gap.
    FIRST_SEEN: lambda: missed(timedelta(minutes=15), 4),
    # A session is renewed every few minutes and each renewal is a sign-in, so
    # a picture is asked for again only once it is a day old.
    AVATAR: lambda: missed(timedelta(days=1), 2),
    # The controller's arrival, whose moment is what its fact says: silent
    # past the longest a healthy controller goes between arrivals.
    CONTROLLER: lambda: ReadCadence(CONTROLLER_SILENT_AFTER, CONTROLLER_SILENT_AFTER, heartbeat=True),
}


def host_kind(kind: str) -> bool:
    """Whether the host declares ``kind``'s cadence, which no extension may."""

    return kind in _NAMED or kind in OBSERVATIONS


@kept
def _extension_cadences(_composition: plugins.Composition) -> dict[str, Callable[[], object]]:
    """Each extension kind's cadence, refused whole when a kind is the host's,
    is declared twice, or is answered by no callable."""

    found: dict[str, Callable[[], object]] = {}
    owner: dict[str, str] = {}
    refused: list[str] = []
    for plugin, integration in plugins.installed_integrations():
        if integration.cadences is None:
            continue
        # What an extension returned, which its annotation does not hold it to.
        answers: Mapping[str, object] = integration.cadences()
        for kind, declared in answers.items():
            if not kind.strip():
                refused.append(f"{plugin.id} declares a cadence for no kind")
            elif not callable(declared):
                refused.append(f"{plugin.id} declares {kind!r} with no callable")
            elif host_kind(kind):
                refused.append(f"{plugin.id} declares {kind!r}, whose cadence the host declares")
            elif kind in owner:
                refused.append(f"{plugin.id} and {owner[kind]} both declare {kind!r}")
            else:
                owner[kind] = plugin.id
                found[kind] = declared
    if refused:
        raise ImproperlyConfigured(f"Extension read cadences refused: {'; '.join(refused)}.")
    return found


def _extension_cadence(kind: str) -> ReadCadence | None:
    declared = _extension_cadences(plugins.composition()).get(kind)
    if declared is None:
        return None
    found = declared()
    if not isinstance(found, ReadCadence):
        raise ImproperlyConfigured(f"The cadence declared for {kind!r} is no ReadCadence: {found!r}.")
    return found


def cadence(kind: str = "") -> ReadCadence:
    """The cadence one kind of reading is taken on."""

    if (named := _NAMED.get(kind)) is not None:
        return named()
    spec = OBSERVATIONS.get(kind)
    if spec is not None and spec.every is not None:
        if spec.on_open:
            return on_open(spec.every)
        # A clock the controller keeps waits for its next sweep, however long that is while HQ is idle.
        slowest = slowest_sweep_interval() if spec.read_by == "controller" else spec.every
        return ReadCadence(spec.every, max(spec.every, slowest) * 2)
    if spec is None and (read := _read_through().get(kind)):
        # A connection HQ reaches itself is judged by the readings through it:
        # by the slowest it reads on a clock, else by one asked for on open.
        return max((cadence(item) for item in read), key=lambda found: (not found.on_open, found.stale_after))
    if spec is None and kind and (declared := _extension_cadence(kind)) is not None:
        return declared
    if (provider := PROVIDERS.get(kind)) is not None and not provider.sweeps:
        # No sweep reads it, so what the controller applied is its reading.
        if (every := provider.rechecked_every) is None:
            return on_open(slowest_sweep_interval())
        # Read again at the first pass after it falls due, which may be a
        # whole sweep's tolerance away.
        return ReadCadence(every, every + stale_after())
    # A controller reads on the sweep, whose slowest interval is the idle one;
    # a reading is stale once it has missed a whole sweep, not when one is due.
    return missed(slowest_sweep_interval(), 2)


@cache
def _read_through() -> dict[str, tuple[str, ...]]:
    """The kinds of reading through each connection HQ reaches with no credential."""

    return {provider: tuple(read.kind for read in reads) for provider, reads in keyless_reads().items()}


def stale_after(kind: str = "") -> timedelta:
    return cadence(kind).stale_after


@dataclass(frozen=True, slots=True)
class Freshness:
    state: str
    observed_at: datetime | None
    # Its kind's cadence: how often it is read, and how old it may get.
    read: ReadCadence
    _: KW_ONLY
    # An ask for a reading taken on open went unanswered, so asking again is due.
    unanswered: bool = False
    # What reads its kind, which a reading never taken names.
    by: str = "HQ"

    @property
    def every(self) -> timedelta:
        return self.read.every

    @property
    def stale_after(self) -> timedelta:
        return self.read.stale_after

    @property
    def due(self) -> bool:
        # Asking is how the first reading arrives, so none yet is due.
        return self.state in (DUE, STALE, NEVER)

    @property
    def stale(self) -> bool:
        return self.state == STALE

    @property
    def last_read(self) -> str:
        """When the reading was taken, as a sentence; its label when none was."""

        return last_read(self.observed_at) if self.observed_at else self.label

    @property
    def absent(self) -> NotRead | None:
        """Why there is no reading: none was taken yet, by what and how often."""

        return NotRead(self.by, self.read) if self.observed_at is None else None

    @property
    def said(self) -> str:
        """Its age in the one wording every page uses (``age_of``)."""

        return age_of(self).words

    @property
    def cadence(self) -> str:
        """How often its kind is read, in words: what an out-of-date age ends with."""

        return f"read {self.read.said}"

    @property
    def label(self) -> str:
        if self.absent is not None:
            return self.absent.head
        return {CURRENT: "Current", DUE: "Current", STALE: OUT_OF_DATE}[self.state]


def reader(kind: str) -> str:
    """What reads ``kind``: the connection its provider reads through, else HQ."""

    spec = OBSERVATIONS.get(kind)
    return operator_label((spec.provider if spec is not None else kind) or "") or "HQ"


def never_read(kind: str) -> NotRead:
    """Why ``kind`` holds no reading: none was taken yet, by what and how
    often, naming only a connection the install has."""

    through = readers((kind,))
    if not through or here(through[:1]):
        return NotRead(reader(kind), cadence(kind))
    return NotRead(next((provider_label(each) for each in through if here((each,))), ""), cadence(kind))


def unswept(due: datetime | None = None) -> NotRead:
    """What waits on the controller's sweep before anything of it is read,
    first at ``due`` where that is known."""

    return NotRead("the controller", cadence(), when(due) if due is not None and not reached(due) else "")


def freshness(
    kind: str,
    observed_at: datetime | None,
    *,
    asked_at: datetime | None = None,
    failed: bool = False,
) -> Freshness:
    """Whether a reading of ``kind`` taken at ``observed_at`` is current.

    ``asked_at`` is when a reading still unanswered was asked for, and
    ``failed`` whether the last one failed; only a kind read on open is judged
    by them.
    """

    found = cadence(kind)
    unanswered = found.on_open and asked_at is not None and reached(asked_at + found.stale_after)
    if observed_at is None:
        return Freshness(NEVER, None, found, unanswered=unanswered, by=reader(kind))
    if (failed or unanswered) if found.on_open else reached(observed_at + found.stale_after):
        state = STALE
    elif reached(observed_at + found.every):
        state = DUE
    else:
        state = CURRENT
    return Freshness(state, observed_at, found, unanswered=unanswered, by=reader(kind))


def record_age(resource: ManagedResource) -> Freshness:
    """How old what HQ last found of a declared record is."""

    return freshness(resource.kind, resource.last_observed_at)


# How far behind its own kind's newest reading a record may fall before the
# gap means a sweep passed over it rather than reached it a moment later.
# Sweeps write one timestamp for everything they confirm, so siblings land
# together, and a kind on a slower clock is slower, never behind.
_BEHIND = timedelta(hours=1)


def behind(observed: datetime | None, newest: datetime | None, by: timedelta = _BEHIND) -> bool:
    """Whether ``observed`` was more than ``by`` before ``newest``: a record
    left behind by its kind's newest reading, or a stamp a reading carries
    that was already old when it was read."""

    # Judged as of the reading, never now: while HQ is not in use the
    # controller reads hours apart, and what ran every hour since is not
    # behind for that. A reading too old to judge is its unread finding's.
    return observed is not None and newest is not None and newest - observed > by
