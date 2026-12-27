"""What a finding is made of: the claim, its fixes, the rule that raises it and the estate it reads.

Every detector module builds its findings from these, and application.findings.derived
derives, resolves and serves them. Kept apart so a detector can import its
vocabulary without importing the pipeline that collects it."""

from collections.abc import Callable, Iterable, Iterator, Mapping
from dataclasses import KW_ONLY, dataclass, field, replace
from datetime import date, datetime
from enum import Enum, auto
from typing import TYPE_CHECKING, Annotated, NamedTuple, TypedDict, cast

from .. import references
from ..action_links import ActionLink, Press, read_link
from ..answer_fields import NamedPage
from ..describe import Describe
from ..display_words import Code, as_members, in_words
from ..effects import Effect
from ..entity_links import EntityLink
from ..labels import say, short_digests
from ..moments import moment
from ..non_empty import RequiredText, holds_something
from ..quoted import Quoted
from ..references import Reference
from ..tone import Phrase, Tone, Urgency
from ..topology_model import Topology, TopologyNode, TopologyRecord
from ..web_addresses import link_url
from .steps import Do, OfferedPress, Plays, Remedy, Runs, Step

if TYPE_CHECKING:
    from ..cadence import ControllerSweepCommand
    from ..security import Principal


# A line of what a finding rests on: its label, and its value in words,
# what a machine wrote as it reads (``Code``, a digest or a path), or the
# record it names as the link builder answers for it (``entity_link``), which
# every door links.
Fact = tuple[str, str | EntityLink]


class FindingEvidence(TypedDict):
    """One line of what a finding rests on, with the page of what it names."""

    label: Annotated[str, Describe("What this line of evidence is, as a problem card labels it.")]
    value: Annotated[str, Describe("What was found, most often a name or a sentence.")]
    code: Annotated[bool, Describe("Whether the value is what a machine wrote (a digest, a path), to read exactly.")]
    url: NamedPage


def matter_key(rule: str, about: str, part: str = "") -> str:
    """What a finding is about, as its item in the queue is keyed: its rule,
    its subject (else its scope), and the one thing on that subject it names."""

    key = f"finding:{rule}:{about}"
    # Two containers on one machine are two matters, each keyed by its own.
    return f"{key}:{part}" if part else key


def rule_of(item_key: str) -> str:
    """The rule a finding's key names (``matter_key``), or a queue item's
    behind its source; empty for any other item."""

    _, found, rest = item_key.partition("finding:")
    return rest.split(":", 1)[0] if found else ""


@dataclass(frozen=True, slots=True)
class LookInto:
    """What a read-only playbook that investigates a finding is run with: the
    machine, where its subject is none, and each input HQ fills by its name
    where the playbook declares one (docs/Architecture.md, "Declaring a
    playbook"). A value is left empty where the finding names several."""

    machine: str = ""
    # A systemd service by its exact name, its ``.service`` suffix included.
    service_unit: str = ""
    # A filesystem by where it is mounted.
    mount: str = ""
    # A merge commit by its full sha, which a host is asked to apply.
    revision: str = ""

    @property
    def inputs(self) -> dict[str, str]:
        """The inputs it fills, by the name a playbook declares each under."""

        named = (("service_unit", self.service_unit), ("mount", self.mount), ("revision", self.revision))
        return {name: value for name, value in named if value}


@dataclass(frozen=True, slots=True)
class Notice:
    """What makes a notice new: the occurrence it tells of, such as the day of
    the last loaded leg session or the commit on its way to production.

    A dismissed notice stays gone until this moves (``action_items.item_revision``),
    so its wording, its tone and its count never bring it back.
    """

    occurrence: date | RequiredText
    _: KW_ONLY

    def __post_init__(self) -> None:
        holds_something(self)

    @property
    def written(self) -> str:
        return self.occurrence.isoformat() if isinstance(self.occurrence, date) else self.occurrence


def written_fact(label: str, value: str | EntityLink) -> FindingEvidence:
    """A line of evidence as an answer writes it, a record it names with its page."""

    said, url = (value, "") if isinstance(value, str) else (value.label, link_url(value.url))
    return {"label": label, "value": said, "code": isinstance(value, Code), "url": url}


@dataclass(frozen=True, slots=True)
class Level:
    """How urgent a finding is and the bar it crosses to stand there, a clause
    that holds once it is crossed: "free space is under 512 MB and 3% of the
    disk". Worded from the detector's own constants, so a card's why says what
    was read and the bar it crossed (``attention.finding_why``)."""

    severity: Tone
    # Every level of a rule says one; a finding no rule raises says one where it has a reason to give.
    bar: str = ""
    _: KW_ONLY
    # What clears a finding at it, where that is not what clears its rule's others.
    clears: str = ""

    def __post_init__(self) -> None:
        as_members(self)


def level_at(levels: Iterable[Level], severity: Tone) -> Level:
    """The one of ``levels`` as urgent as ``severity``, for a detector whose reading says how urgent it is."""

    return next(level for level in levels if level.severity == severity)


@dataclass(frozen=True, slots=True)
class Finding:
    """One claim, the evidence for it, and what could be done about it."""

    # The rule that raises it, whose name derivation puts on it (``FindingRule.says``).
    rule: str = ""
    subject: str = ""
    # What is wrong with its subject, in words that never name it: its
    # subject's own page says it alone, and everywhere else the name of what
    # it is about leads it (``said``), from the one place that names it.
    # Empty where its rule's ``claim`` says it.
    claim: str = ""
    # The level of its rule it stands at, which a detector names where its rule has
    # several and derivation where it has one; a finding no rule raises names its own.
    crossed: Level | None = None
    # What HQ read of this one, in a short sentence that answers its title:
    # its numbers, versions, dates, the error it got ("Runs 1.102.3; 1.102.4
    # is out."). Its row's line under the title on every page. Never why its
    # rule matters (the bar it ``crossed`` says that), a restatement of its claim
    # or how HQ works; empty where the title says it all.
    gist: str = ""
    _: KW_ONLY
    evidence: tuple[Fact, ...] = ()
    # Safe reads that help with it: the detector's own (a container's upgrade
    # plan), an investigation HQ runs, then the subject node's. Delivery
    # adapters render these; they do not rediscover or filter them.
    offers: tuple[ActionLink | Press, ...] = ()
    # A kind rather than a node, for a claim about a whole class. The estate
    # keeps its honesty: no synthetic node is invented to hang this on.
    scope: str = ""
    # Kinds this higher-order claim explains. They remain exact machine facts,
    # while a page can lead with the shared cause once.
    affected_scopes: tuple[str, ...] = ()
    # What to do about it, in order. As its detector says it: a command HQ runs
    # (``Press``), one a person runs by hand and why (``ByHand``), or what to do
    # in words (``Do``). As derived, and as every stored answer keeps it, with its
    # remedy's and what HQ adopted for it, each command a ``Press`` no reader is asked
    # about; as one reader is shown it (``derived.offered_finding``), what they are offered of each.
    steps: tuple[Step | Press, ...] = ()
    # When this was first seen open: when its condition began, where the
    # detector read it, else where a look recorded it (application.first_seen).
    since: datetime | None = None
    # The page of what it is about, as the topology names it. Derivation sets
    # it beside the offers, so a card links its title without the topology;
    # a detector sets it for a subject that is no node, such as a release.
    subject_link: ActionLink | None = None
    # What a reader must hold to be told this, derived beside the subject link
    # (findings.read_gate). A detector sets it only for evidence that names
    # what its subject and scope do not gate, such as a posture check's.
    read_capabilities: tuple[str, ...] = ()
    # The one thing on its subject it is about, where the subject holds many:
    # a container's name on its machine. A page about one of them alone tells
    # its own problems from its neighbors' by it. Where its subject runs it as
    # a node of its own (``runs``), that node's page is the one it links.
    part: str = ""
    # That one thing's name, where a claim is about it: it leads the claim on
    # every page but its own, its subject's included.
    part_label: str = ""
    # What to read again so its check runs on fresh data, set by derivation
    # where its reader may ask for it; the queue's Refresh asks it.
    read_now: ControllerSweepCommand | None = None
    # When the reading it rests on was taken, where one reading dates it: a
    # card says how old what it claims is once it is out of date.
    observed_at: datetime | None = None
    # The page a card leads with, where its subject's own page is not it: the
    # certificate to renew, the containers to upgrade.
    primary: ActionLink | None = None
    # How many things one finding stands for, where it counts a backlog of
    # records: what the queue's row counts, and what brings a set-aside one back.
    count: int = 0
    # It says at once what each of its ``consequences`` says alone
    # (``fold.one_per_cause``), so each of those is what a person dismisses.
    grouped: bool = False
    # The kind of reading it rests on, whose age a card says (``observed_at``),
    # where that differs from finding to finding of its rule (``FindingRule.reads``).
    reads: str = ""
    # News or advice rather than a problem (a draft in hand, a deploy on its
    # way, a coaching tip), and the occurrence it tells of: the queue keeps it
    # in its own section, below what needs doing, and out of every count.
    notice: Notice | None = None
    # Its only remedy does not exist yet (an alert no released version fixes):
    # it stays a finding, and the queue leaves it out until one does.
    awaiting_fix: bool = False
    # A request a person decides, by its Approve or Reject: it ends only when
    # decided, so a reader can never set it aside, and a mark from before
    # does not hide it.
    held: bool = False
    # Work already begun waits on a person's approval, so it is decided and
    # never set aside, as a held request is.
    decided: bool = False
    # Where and on what a playbook that investigates it runs.
    look_into: LookInto = LookInto()
    # The workflow instance it is the row of, as ``<workflow>:<key>``, which its
    # row reads how the work on it stands from (``instances.stands``); "" for none.
    instance: str = ""
    # Its claim names what it is about, so no line leads with that name.
    names_itself: bool = False
    # When it settles on its own with nothing done (a restart already
    # scheduled): until then it waits, as work under way does.
    until: datetime | None = None
    # The findings it follows from, set by derivation alone from what its rule
    # declares (``FindingRule.follows``): while one stands, this stands beneath
    # it (``findings.fold``).
    follows: tuple[Cause, ...] = ()
    # What follows from it, set by derivation alone: each said beneath it, never alone.
    consequences: tuple[Finding, ...] = ()
    # Whether, beneath its cause, it draws no line there (``Follows.quiet``), set by derivation alone.
    quiet: bool = False
    # How it is settled, where its rule's remedy does not say it for this one
    # (a standard's check); derivation sets its rule's, and ``Runs`` for one
    # whose steps name a command HQ runs.
    remedy: Remedy | None = None
    # The record it is about where that is no estate node: a row of a model
    # that declares ``referable``. As its rule runs, its subject link
    # becomes that record's link, so its record's page draws it, and it is
    # told only to a reader the record is named to (``rules.ran``,
    # ``derived.read_gate``).
    about: Reference | None = None
    # Those of its offers that are its subject node's own reads (its page
    # among them), derived beside them: what that page draws, so a row whose
    # title opens it leaves them to it (``own_pages``).
    subject_reads: tuple[ActionLink, ...] = ()

    def __post_init__(self) -> None:
        as_members(self)
        holds_something(self)
        if self.about is not None and self.about.kind not in references.targets():
            raise ValueError(f"A finding is about a referable record; no model answers to {self.about.kind!r}.")
        if any(isinstance(fix, Press) and fix.spec.effect is Effect.DESTRUCTIVE for fix in self.steps):
            raise ValueError("A command that destroys is never offered as a finding's press.")
        # The reading it rests on already saw it open, so it stood by then
        # whenever a look first recorded it.
        if self.since is not None and self.observed_at is not None and self.observed_at < self.since:
            object.__setattr__(self, "since", self.observed_at)
        # Its claim is every page's title for it, which names a digest in
        # short (a unit named for the commit it applies): its evidence holds
        # the whole name.
        object.__setattr__(self, "claim", short_digests(self.claim))
        # A card says it as written, so what it says is words, and each
        # reading's label is drawn once with its values beside it.
        in_words(self.claim, "Finding.claim")
        in_words(self.gist, "Finding.gist")
        for label, value in self.evidence:
            in_words(label, "Finding.evidence", label=True)
            in_words(value if isinstance(value, str) else value.label, "Finding.evidence")

    @property
    def own_severity(self) -> Tone:
        """How urgent the level it stands at is; a note until derivation places one its detector named none for."""

        return self.crossed.severity if self.crossed is not None else Tone.NEUTRAL

    @property
    def severity(self) -> Tone:
        """How urgent it is: the worst of its own level and what follows from
        it, so nothing is quieter for standing beneath its cause."""

        return Tone.worst((self.own_severity, *(each.severity for each in self.consequences)))

    @property
    def tone(self) -> Tone:
        """The tone every page draws it in: its severity while someone can act
        on it now, and a note while its only remedy does not exist yet."""

        own = Tone.NEUTRAL if self.awaiting_fix else self.own_severity
        return Tone.worst((own, *(each.tone for each in self.consequences)))

    @property
    def every(self) -> tuple[Finding, ...]:
        """It and everything said beneath it, itself first."""

        return (self, *(found for each in self.consequences for found in each.every))

    @property
    def asks(self) -> bool:
        """Whether someone has to act on it now: what the queue admits, and
        what a page draws as needing attention."""

        return self.tone.acted_on

    @property
    def urgency(self) -> Urgency:
        """How urgent its row reads, the state a list of findings counts it under."""

        return Urgency.of(self.tone, notice=self.notice is not None)

    @property
    def named(self) -> str:
        """The name of what it is about, as its line leads with it; "" for none."""

        return self.part_label or (self.subject_link.label if self.subject_link else "")

    @property
    def said(self) -> str:
        """Its line on every page but that of what it is about: that thing's name, then its claim."""

        about = "" if self.names_itself else self.named
        if not about:
            return self.claim
        name = about if isinstance(about, Quoted) else Code(about)
        return say(t"{name}: {cast(Phrase, self.claim)}")

    @property
    def said_here(self) -> str:
        """Its line on its subject link's page, which names that thing already."""

        linked = self.subject_link.label if self.subject_link else ""
        return self.said if self.part_label not in ("", linked) else self.claim

    @property
    def one_press(self) -> bool:
        """Whether HQ does what it asks in one press: the first command it holds would run now."""

        lead = self.presses[0] if self.presses else None
        return lead is not None and lead.page is None and lead.refused is None

    @property
    def presses(self) -> tuple[Press, ...]:
        """The commands HQ runs for it, in order, as no reader is asked about them."""

        return tuple(step for step in self.steps if isinstance(step, Press))

    @property
    def offered(self) -> tuple[ActionLink, ...]:
        """The presses its reader is offered, in order (``derived.offered_finding``)."""

        return tuple(step.link for step in self.steps if isinstance(step, OfferedPress))

    @property
    def no_help_reason(self) -> str:
        """Why HQ offers no press for it, from its remedy: a held press's
        refusal, said beside it; else, where its steps are words alone, why its
        remedy is a person's. A command or a value to set says itself."""

        if offered := self.offered:
            return "" if any(not link.refusal for link in offered) else offered[0].refusal
        remedy = self.remedy
        if isinstance(remedy, Runs):
            # An operator's to press, its step says so; only what is done otherwise has a why.
            remedy = otherwise if (otherwise := remedy.otherwise) and otherwise.step in self.steps else None
        if remedy is None or isinstance(remedy, Plays):
            return ""
        if any(not isinstance(step, Do) or step.value or step.text == remedy.why for step in self.steps):
            return ""
        return remedy.why

    @property
    def pages(self) -> tuple[ActionLink, ...]:
        """The pages that help look into it, each once by its label: its offers."""

        return _once(*self._links)

    @property
    def _links(self) -> tuple[ActionLink, ...]:
        return tuple(each for each in self.offers if isinstance(each, ActionLink))

    @property
    def own_pages(self) -> tuple[ActionLink, ...]:
        """The pages only it names, each once: its offers but its subject's
        own reads and the list of its subject's kind, beside a title that
        opens its subject's page, which draws those."""

        return _once(*(link for link in self._links if link not in self.subject_reads and link.name != ITS_KIND))


class Cause(NamedTuple):
    """A finding another follows from, by its key, and whether that other draws no line beneath it."""

    key: str
    quiet: bool = False


class Joined(Enum):
    """How a problem is matched to its cause, where no function names the cause's key."""

    # The cause is about the same record, or the whole of the thing that holds it.
    SAME_RECORD = auto()
    # The cause speaks for the whole kind the problem is about, or its record is of.
    ITS_KIND = auto()


# Names the findings one of a rule follows from, each by its key (``matter_key``).
type NamesCause = Callable[[Finding, FindingEstate], Iterable[str]]


@dataclass(frozen=True, slots=True)
class Follows:
    """One problem as the consequence of another, declared on the
    consequence's rule: while a finding of ``cause`` it is ``joined`` to
    stands, it stands beneath that one (``findings.fold``). Everything that
    hides, groups or counts a consequence reads this, and HQ refuses one that
    names no rule or closes a loop as it composes the rules (``findings.rules``)."""

    cause: str
    joined: Joined | NamesCause
    _: KW_ONLY
    # It only says its cause again of one record, so it draws no line beneath
    # it: 40 unread records are one kind unread.
    quiet: bool = False


@dataclass(frozen=True, slots=True)
class FindingRule:
    """A named claim, and how to decide and explain it."""

    name: str
    title: str
    # Each level its findings stand at, the one most of them do first.
    levels: tuple[Level, ...]
    detect: Callable[[FindingEstate], tuple[Finding, ...]]
    _: KW_ONLY
    # How a finding of it that names no command of its own is settled: HQ
    # runs a command or an adopted playbook, it is done outside HQ, or it is
    # its operator's to decide. Only the last two hold a reason.
    remedy: Remedy
    # The rules whose findings its own follow from, the first that stands its cause.
    follows: tuple[Follows, ...] = ()
    # The card of its subject's page that draws it, where the page has one for
    # the parts it is about ("containers" on a machine's page); empty, the
    # page's own place for problems.
    card: str = ""
    # What clears its findings, where a threshold raises them, worded from the
    # same constants as its lowest level's bar.
    clears: str = ""
    # What each finding of it says of its subject, where its detector says
    # nothing of its own; empty, its title.
    claim: str = ""
    # The kind of reading its findings rest on, whose age a card says (``Finding.observed_at``).
    reads: str = ""
    # The host section whose records a rule is about (``hq.expenses``): its
    # findings are raised under that section, and told only to a reader of
    # what the section declares. Empty for a rule about the estate, whose
    # subject gates it and which Infrastructure raises.
    domain: str = ""
    # The resource whose gate joins its findings' read gate.
    read_through: str = ""
    # Whether its detector reads HQ's own records (a model, a stored reading)
    # rather than the projection. It runs as the estate is gathered, before
    # derivation, which reads nothing of its own.
    gathered: bool = False
    # Whether its findings stand on a name that serves no site
    # (``FindingEstate.unserved``): a domain's mail or registration, or a
    # name whose fault is that nothing answers there. Every other rule's
    # finding about such a name is never raised, since nothing it asks
    # changes anything while the name serves nothing.
    unserved_names: bool = False
    # Whether HQ may queue its press by itself, for an action the controller
    # already runs unattended (``derived.auto_remediable``).
    unattended: bool = False
    # The tools it is about, by connection provider: the Checks page and search
    # list it where the install has one (``page_reads.here``).
    tools: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        as_members(self)
        holds_something(self)
        if not self.levels or any(not level.bar.strip() for level in self.levels):
            raise ValueError(
                f"Finding rule {self.name!r} must say the bar each level of its findings crosses (levels)."
            )
        if any(each.cause == self.name and isinstance(each.joined, Joined) for each in self.follows):
            raise ValueError(f"Finding rule {self.name!r} follows itself: name which of its findings is the cause.")

    @property
    def severity(self) -> Tone:
        """The level most of its findings stand at, as a list of rules shows it."""

        return self.levels[0].severity

    def says(self, found: Iterable[Finding]) -> tuple[Finding, ...]:
        """``found`` by its detector, which says only of what and with what
        values, each as this rule's finding: its name, what it says of any
        subject, and the level it stands at."""

        return tuple(
            replace(
                each,
                rule=self.name,
                claim=each.claim or self.claim or self.title,
                crossed=self._stands(each),
                reads=each.reads or self.reads,
            )
            for each in found
        )

    def caused(self, found: Finding, estate: FindingEstate) -> Finding:
        """``found`` with each cause its rule names by a function (``Follows``)."""

        causes = (
            Cause(key, each.quiet)
            for each in self.follows
            if not isinstance(each.joined, Joined)
            for key in each.joined(found, estate)
            if rule_of(key) == each.cause
        )
        return replace(found, follows=tuple(causes))

    def _stands(self, found: Finding) -> Level:
        levels = self.levels
        if found.crossed is None and len(levels) == 1:
            return levels[0]
        if found.crossed not in levels:
            raise ValueError(f"A finding of {self.name!r} names which of its levels it stands at (crossed).")
        return found.crossed


# What each rule that reads HQ's records found, by rule (``findings.gathered``).
Gathered = Mapping[str, tuple[Finding, ...]]


class Placed(TypedDict):
    """Where a finding about a held record stands: its ``subject`` and ``part``."""

    subject: str
    part: str


@dataclass(frozen=True, slots=True)
class Held:
    """A record HQ keeps, and the node the map draws it on: itself, or the
    real thing it is a record of (``TopologyNode.records``)."""

    record: TopologyRecord
    node: TopologyNode

    @property
    def placed(self) -> Placed:
        """A finding's subject, and its part when the record is one of a real thing's."""

        return Placed(subject=self.node.id, part="" if self.record is self.node else self.record.label)


def records_by_part(topology: Topology) -> dict[tuple[str, str], TopologyRecord]:
    """Each record a real thing holds, by its ``Held.placed``."""

    return {(node.id, record.label): record for node in topology.nodes for record in node.records}


# The nodes that are a name on the internet, which may serve a site or nothing.
NAME_KINDS = frozenset({"service", "zone"})


@dataclass(frozen=True, slots=True)
class FindingEstate:
    """The projection plus the two indices every rule wants, built once."""

    topology: Topology
    latest_by_kind: dict[str, datetime]
    observed: dict[str, datetime]
    governed: frozenset[str]
    # Every kind that has a managed declaration, and how many. A kind absent
    # from `latest_by_kind` but present here has never been observed at all.
    declared_kinds: frozenset[str]
    declared_counts: dict[str, int]
    controllers_by_kind: dict[str, frozenset[str]]
    _: KW_ONLY
    # Whom it was narrowed for, so a gathered rule reads only what they may.
    principal: Principal | None = None
    # Each connection's node id by its ref, the first where controllers share one.
    connections: Mapping[str, str] = field(init=False)
    # Each name that serves no site HQ knows of: a service that serves none
    # (``ServicePath.serves_site``), and a domain none of whose services does,
    # each where no visitor was counted.
    unserved: frozenset[str] = field(init=False)
    # What a finding is about, by its subject and part: a node, a part a node
    # runs as one of its own, or a record a node holds.
    things: Mapping[tuple[str, str], TopologyRecord] = field(init=False)

    def __post_init__(self) -> None:
        found: dict[str, str] = {}
        for node in self.topology.nodes:
            if node.kind == "connection" and node.connection_ref:
                found.setdefault(node.connection_ref, node.id)
        object.__setattr__(self, "connections", found)
        nodes = {node.id: node for node in self.topology.nodes}
        runs = {
            (edge.source, part.label): part
            for edge in self.topology.edges
            if edge.kind == "runs" and (part := nodes.get(edge.target)) is not None
        }
        things = {(node_id, ""): node for node_id, node in nodes.items()} | runs | records_by_part(self.topology)
        object.__setattr__(self, "things", things)
        names = {node.id: node for node in self.topology.nodes if node.kind in NAME_KINDS}
        serving = {node_id for node_id, node in names.items() if node.serves_site or node.pageviews is not None}
        held = {edge.source for edge in self.topology.edges if edge.kind == "contains" and edge.target in serving}
        object.__setattr__(self, "unserved", frozenset(names) - serving - held)

    def serves(self, subject: str) -> bool:
        """Whether ``subject`` serves a site HQ knows of, where it is a name;
        anything else is never a name that serves nothing."""

        return subject not in self.unserved

    def nodes(self) -> tuple[TopologyNode, ...]:
        return self.topology.nodes

    def records(self) -> Iterator[Held]:
        """Every record HQ keeps, each on the node that draws it."""

        return (Held(record, node) for node in self.topology.nodes for record in node.held)

    def by_key(self) -> dict[str, Held]:
        """Every record HQ keeps that the reader may see, by its key."""

        return {held.record.key: held for held in self.records()}


def open_the_path(node: TopologyRecord) -> tuple[Press, ...]:
    """Amend the policy, and look again once it is amended.

    The capability is handed the resource, not a path: which one to open is
    re-derived from what was observed, so a remedy can never carry an access
    rule of its own. The amendment lands on a gated kind, so a person still
    consents before the tailnet changes.
    """

    return (
        Press("tailnet.reach.allow", node.key),
        *reconcile_remedy(node),
    )


# The one capability that makes a live record match HQ's config.
RECONCILE = "infrastructure.resource.reconcile"


def reconcile_remedy(node: TopologyRecord) -> tuple[Press, ...]:
    """The one capability that makes the live record match HQ's config: it
    creates a record that is missing and corrects one that differs."""

    return (Press(RECONCILE, node.key),)


def fact_values(node, key: str) -> tuple[str, ...]:
    """The non-empty values a node carries under one fact key."""

    return tuple(value for fact, value in node.facts if fact == key and value)


def _once(*links: ActionLink) -> tuple[ActionLink, ...]:
    seen: dict[str, ActionLink] = {}
    for link in links:
        seen.setdefault(link.label, link)
    return tuple(seen.values())


def opens(label: str, url: str) -> ActionLink:
    """The page a finding's card leads with, under ``label``."""

    return read_link("open", label, url)


# The name of a lead that is the list of every record of its subject's kind,
# which its subject's own page leaves off.
ITS_KIND = "its-kind"


def opens_its_kind(label: str, url: str) -> ActionLink:
    """The list of every record of the finding's subject's kind as the page its
    card leads with, under ``label``: never drawn on that subject's own page."""

    return read_link(ITS_KIND, label, url)


def distinct(findings: Iterable[Finding]) -> tuple[Finding, ...]:
    """Each of ``findings`` once by its subject, part and line, in that order:
    a detector that walks several routes to one place may word it twice."""

    found: dict[tuple[str, str, str], Finding] = {}
    for finding in findings:
        found.setdefault((finding.subject, finding.part, finding.said), finding)
    return tuple(found[key] for key in sorted(found))


PLAYBOOK_INVESTIGATION = "playbook-investigation"


# Why a job on a machine is the owner's to start where no press offers it:
# HQ starts one only through the unit it declares (``steps.on_unit``).
RUNS_DECLARED_UNITS = "HQ runs a job on a machine only where it declares the job's unit."


# A machine page's card of its containers, for a rule about one of them, and
# its card of its tailnet device, for a rule about that.
CONTAINERS_CARD = "containers"
TAILNET_CARD = "tailnet"


def parse_stamp(value: str) -> datetime | None:
    """A fact's or node's stamp, as it was written: naive stays naive."""

    return moment(value, naive="keep")
