"""Leaf contracts shared by integration emitters and the graph compiler."""

import annotationlib
import inspect
from annotationlib import Format
from collections.abc import Callable, Iterable, Mapping
from dataclasses import KW_ONLY, dataclass, field, fields as dataclass_fields, is_dataclass, replace
from functools import cache, partial, wraps
from types import get_original_bases
from typing import (
    TYPE_CHECKING,
    Annotated,
    Any,
    Final,
    Literal,
    TypeAliasType,
    Union,
    cast,
    get_args,
    get_origin,
    is_typeddict,
)
from uuid import UUID

from django.core.exceptions import ObjectDoesNotExist
from django.db.models import Field as ModelField, IntegerField, Model, Q, QuerySet, UUIDField
from pydantic import BaseModel, ConfigDict, Field, TypeAdapter, create_model

from .approval_subjects import Declares, every_call
from .command_fields import TAKES, Moment, named_records, upload_of
from .command_target import Addressed, Target
from .contracts import IDEMPOTENCY_KEY_LENGTH, IDEMPOTENCY_KEY_PATTERN, Effect
from .display_words import display
from .json_schemas import fields, sent_schema
from .reasons import declared_only
from .search_contracts import SearchDefinition
from .security import AGENT_SURFACES, Capability, Principal, Requires, could_hold
from .ui import ended
lazy from . import stored_columns
lazy from .answers.page import ResourceCollection
lazy from .capabilities import command_spec
lazy from .labels import field_label, human_label, lower_first
lazy from .plugins import composition
lazy from .projection import guarded, page_of
lazy from .record_errors import Sentence, missing
lazy from .records import commands as records
lazy from .records.fields import RecordId
lazy from .resources import BoundedQuery, PageNumber, SearchText, WholeLimit, several_of

if TYPE_CHECKING:
    from hq.domains.control_plane.models import ApprovalRequest

    from .approval_subjects import Change
    from .checks import Need
    from .page_body import Section
    from .record_errors import Refused
    from .tables import Fact


@cache
def command_adapter(command_type: type) -> TypeAdapter[Any]:
    """The one validator of a command and of the schema published for it, closed at every depth.

    A field the command does not have is refused, never dropped, so a
    misspelled or retired field cannot return success for work the caller did
    not ask for. A validator that says its own words is refused as it is
    built (``reasons.declared_only``), so every refusal of a command says a declared reason.
    """

    alias: Any = TypeAliasType(command_type.__name__, stored_columns.held(command_type))
    adapter = TypeAdapter(alias, config=ConfigDict(extra="forbid"))
    declared_only(adapter.core_schema, f"Command {command_type.__name__}")
    return adapter


def command_schema(command_type: type) -> dict[str, Any]:
    """An immutable command type's closed JSON Schema, built once; each field's
    ``command_fields`` markers write themselves in. A field that names records
    of a section that is off is not in it, so no form or caller is offered one."""

    return _command_schema(command_type, absent_fields(command_type))


def absent_fields(command_type: type) -> frozenset[str]:
    """The fields of a command that name records of a section that is off."""

    named = _naming_records(command_type)
    return frozenset(name for name, resource in named if resource in composition().absent)


@cache
def _naming_records(command_type: type) -> tuple[tuple[str, str], ...]:
    """Each field of a command that names records, and the resource they are of."""

    declared = fields(sent_schema(command_adapter(command_type)))
    return tuple((name, named["resource"]) for name, said in declared.items() if (named := named_records(said)))


@cache
def _command_schema(command_type: type, gone: frozenset[str]) -> dict[str, Any]:
    schema = sent_schema(command_adapter(command_type))
    if not gone:
        return schema
    offered = {name: said for name, said in schema["properties"].items() if name not in gone}
    return {**schema, "properties": offered}


# The one retry field every capability that changes or queues something takes
# over MCP, the header the machine API takes it in, and the one shape both hold to (``contracts``).
IDEMPOTENCY_FIELD = "idempotency_key"
IDEMPOTENCY_HEADER = "Idempotency-Key"
IDEMPOTENCY_KEY_SCHEMA: dict[str, Any] = {
    "type": "string",
    "minLength": 1,
    "maxLength": IDEMPOTENCY_KEY_LENGTH,
    "pattern": IDEMPOTENCY_KEY_PATTERN,
    "examples": ["7d9f3c2e-4b1a-4e8f-9a6d-0c5b2e1f8a73"],
}
IDEMPOTENCY_FIELD_SCHEMA: dict[str, Any] = {
    **IDEMPOTENCY_KEY_SCHEMA,
    "description": (
        "One key per logical change, kept when it is retried: a repeat returns the first result instead of "
        "acting again. A change sent without one is refused `idempotency_key_required`; only the host's shell "
        "is not asked."
    ),
}


# Where the record a command acts on goes in what asking for it wants done.
TARGET = "{target}"


# A command's ``reached_from`` when the page of whatever it acts on sends
# it, so search does not offer it.
ON_ITS_PAGE = "its own page"


# The caller's stale-write token, which the runner holds the target of a change to (``records.saves.read_at``).
STALE_WRITE_KEYWORD = "expected_updated_at"


# The names of the fields the caller sent, handed only to a handler that names
# it, so a write to a record it holds sets those and keeps the rest.
SENT_KEYWORD = "sent"


# The runner's consent (``capabilities.Consented``), handed in place of the
# principal only to a handler that names it: one that writes a declaration.
CONSENT_KEYWORD = "consented"


# What the call would write (``CapabilitySpec.change``), handed in
# place of the record only to a handler that names it, so it writes what was
# asked about and approved.
CHANGE_KEYWORD = "change"


# What the call asked outside HQ (``CapabilitySpec.asks``).
ASKED_KEYWORD = "asked"


# What the runner hands a handler beside its command, each only to one that
# names it: the principal it acts for, or, for one that writes a declaration,
# the consent in its place; the fields sent, for one that writes only those;
# the change worked out, for one that writes it as it is; what was asked
# outside HQ, for one that answers with it.
RUNNER_KEYWORDS = ("principal", CONSENT_KEYWORD, SENT_KEYWORD, CHANGE_KEYWORD, ASKED_KEYWORD)


def declared(function: Callable[..., Any], keywords: Iterable[str]) -> frozenset[str]:
    """Which of ``keywords`` ``function`` takes by name."""

    parameters = inspect.signature(function, annotation_format=Format.STRING).parameters
    return frozenset(
        keyword
        for keyword in keywords
        if (parameter := parameters.get(keyword)) is not None
        and parameter.kind in (inspect.Parameter.KEYWORD_ONLY, inspect.Parameter.POSITIONAL_OR_KEYWORD)
    )


@dataclass(frozen=True, slots=True)
class Kept:
    """What a write to its record keeps, so it needs only the fields it changes.

    ``read`` answers the record's value for each field, called with the
    record, or with nothing for a write to a single-row one, whose command
    and handler take none (and answers nothing while no row is stored). The
    fields sent are laid over it and validated as one command.
    ``always_sent`` names a field the record cannot send back, and ``shape``
    what declares the private fields of a record no model holds.
    """

    read: Callable[..., Mapping[str, Any]]
    _: KW_ONLY
    always_sent: frozenset[str] = frozenset()
    shape: type[BaseModel] | None = None


# What a press names of one call: its target, else its command's fields as
# its address spells them, a list as a tuple.
type Named = str | Mapping[str, str | tuple[str, ...]]


def capability_schema(spec: CapabilitySpec) -> dict[str, Any]:
    """The input a capability accepts: its command's schema.

    One that keeps what it is not sent of the record it targets requires no
    field the record holds and gives none a default
    (``records.as_an_update_declares``).
    """

    return _capability_schema(spec, composition().absent)


@cache
def _capability_schema(spec: CapabilitySpec, _absent: frozenset[str]) -> dict[str, Any]:
    schema = command_schema(spec.command_type)
    if kept := spec.keeps:
        schema = records.as_an_update_declares(schema, kept.always_sent)
    if spec.also_takes:
        properties, whole = dict(schema["properties"]), fields(schema)
        for name, needed in spec.also_takes.items():
            said = f"{whole[name].get('description', '')} Takes the `{needed}` permission too.".lstrip()
            properties[name] = {**whole[name], "description": said, TAKES: str(needed)}
        schema = {**schema, "properties": properties}
    return schema


def capability_fields(spec: CapabilitySpec) -> dict[str, dict[str, Any]]:
    """Each field a capability accepts, its schema read whole."""

    return fields(capability_schema(spec))


@display
class CommandAbout:
    """What a command's page shows beside its form: the facts of what it is,
    under ``label``, the sections of how it has gone (its recent runs), and
    the ``record`` it runs, by its key, whose rows of Notifications lead the page."""

    label: str = ""
    facts: tuple[Fact, ...] = ()
    sections: tuple[Section, ...] = ()
    record: str = ""

    def __post_init__(self) -> None:
        if self.facts and not self.label.strip():
            raise ValueError("A command's facts are drawn under a heading: give CommandAbout a label.")


def _declared(command: type) -> frozenset[str]:
    """The field names ``command`` declares, without evaluating its annotations."""

    if is_dataclass(command):
        return frozenset(each.name for each in dataclass_fields(command))
    return frozenset(getattr(command, "__required_keys__", ())) | frozenset(getattr(command, "__optional_keys__", ()))


def _keeps_config(command: type) -> bool:
    """Whether ``command`` or a base it is declared on holds a Pydantic config,
    which Pydantic honors from either. A TypedDict inherits nothing: its bases
    are only those it was written with, ``TypedDict`` itself, a function, among them."""

    bases = (get_origin(base) or base for base in get_original_bases(command))
    return hasattr(command, "__pydantic_config__") or any(
        _keeps_config(base) for base in bases if isinstance(base, type)
    )


# The variant of a command that changes a thing, or adds it where nothing stood before.
ADD: Final = "add"


@dataclass(frozen=True, slots=True)
class CapabilitySpec(Requires):
    name: str
    # What it does beyond what its label says, in a sentence; empty where the
    # label says it all, so no reader is told the same thing twice.
    summary: str
    # Given as its value's string too, as an extension may write it.
    effect: Effect
    required_capability: Capability | str | tuple[Capability | str, ...]
    command_type: type
    handler: Callable[..., Mapping[str, Any]]
    # The kind of record it acts on, None for a command that names none.
    target: Target[Any] | None = None
    _: KW_ONLY
    # The resource it writes to, where that is not its target's.
    subject_resource: str | None = None
    # What it keeps of its record, for one that writes only the fields sent.
    keeps: Kept | None = None
    execution_notes: tuple[str, ...] = ()
    target_initial_fields: tuple[str, ...] = ()
    # What a person calls the command. Optional so an extension that has not
    # named its commands still composes; those read as their dotted name.
    label: str = ""
    # What its button says, where that is shorter than its name ("Remove"
    # beside "Remove a record"). Every button, link and toast for the command
    # reads its words from here, never from text of its own.
    verb: str = ""
    # The words for a mode or state of the command, by name, where one
    # button cannot say them all: ``(("all", "Refresh all"),)``.
    # A request held for its call is worded by the one it is (``ADD``, a switch's side).
    variants: tuple[tuple[str, str], ...] = ()
    # What a mode does, by name, where that is less than ``effect``. It says how
    # a press looks and what it asks; what an agent may run follows ``effect``.
    milder: Mapping[str, Effect] = frozendict()
    # The route of the page a person starts the command from, for one that
    # needs a value only that page hands out (a held change's id, a token HQ
    # gave a live record), or ``ON_ITS_PAGE`` for one the page of whatever it
    # acts on sends. Search links there instead of to the command's form, and
    # the form says where to start.
    reached_from: str = ""
    # The route of the page the command belongs to, for one whose records
    # are no resource of its own (a playbook's run belongs to Playbooks): its
    # page's trail and Cancel lead there instead of to Search.
    home: str = ""
    # What asking for the command wants done, read after "example-agent
    # wants to", with ``{target}`` where the record it acts on goes: "keep
    # the live version of {target}". Only for a name that does not read
    # that way with its target after it (``wanted``).
    wants: str = ""
    # Where a switch stands now, for one whose state no record's detail holds:
    # called with the record its target finds when it takes one, else with
    # nothing. The command page says it and offers only the button that changes it.
    state: Callable[..., bool] | None = None
    # What it stands as, on and off, in the words the page of its record says.
    states: tuple[str, str] = ("On", "Off")
    # What the command's page says of it beside its form, read when the page
    # is drawn, so what it lists (a run that just ended) is current, and
    # given its reader, so it lists only what they may read.
    about: Callable[[Principal], CommandAbout] | None = None
    # What it acts on, for a command its own fields name that by.
    addressed: Addressed[Any] | None = None
    # What the record it acts on must meet. Each is asked as a press of it is
    # drawn, before a call is held, at Approve and as it runs, and the first
    # that does not hold, or that HQ could not read, refuses it in one sentence.
    needs: tuple[Need, ...] = ()
    # What a call would write, from its command (None as a press is drawn) and
    # what it acts on, or for a press of one that acts on no record the fields
    # its address carries; None where the command must be known to say. Where that
    # cannot be worked out it raises why, asked in the same places as
    # ``needs``, as is what each declaration it writes must meet, and one that
    # would change nothing is refused. A held call is measured against it and
    # its card draws it. None for a command that writes the fields it is sent.
    change: Callable[[Any, Any], Change | Refused | None] | None = None
    # What it asks outside HQ, from its command, before its transaction opens,
    # so nobody waits for the write lock while a service answers and a
    # transaction that runs again asks nothing twice.
    asks: Callable[[Any], Any] | None = None
    # A call no rule may let an agent past a person for: a change wider than
    # any standing consent covers. Declared, every agent's call waits unless
    # its own rule allows it, and one this holds true of waits all the same.
    waits: Callable[[Any], bool] | None = None
    # Whether a call asks its person for their passkey first (``passkey``),
    # from its command and what it acts on. No rule lets an agent make one of
    # these commands past a person, whose passkey is then asked for.
    passkey: Callable[[Any, Any], bool] | None = None
    # The flags of its command that each take a permission beside
    # ``required_capability`` when sent true (a sync that also prunes). The
    # runner asks it, and the input schema and the API document state it.
    also_takes: Mapping[str, Capability | str] = frozendict()
    # Merges its change in git, in the name of whoever decides it (``linked_accounts.author``).
    lands: bool = False
    # Says yes to a change someone else proposed, so what asks for its press asks for a decision.
    approves: bool = False
    # Makes HQ's copy equal what is live, so a write to a kind the public sees moves nothing public.
    copies_live: bool = False
    # What its held request reads its ``change`` back as: ``shown`` the
    # comparison its card draws, ``said`` what it wants done, and ``ends``
    # what waiting elsewhere would end the request, "" for nothing.
    shown: Callable[[ApprovalRequest], Any] | None = None
    said: Callable[[ApprovalRequest], str] | None = None
    ends: Callable[[ApprovalRequest], str] | None = None
    # The tools it is about, by connection provider or a kind one reads, for
    # one whose target names none (``about_tools``).
    tools: tuple[str, ...] = ()
    # Which of ``RUNNER_KEYWORDS`` its handler takes, read once from its
    # signature; one that takes the consent is handed no principal beside it.
    takes: frozenset[str] = field(init=False, repr=False, compare=False)

    def __post_init__(self) -> None:
        object.__setattr__(self, "effect", Effect(self.effect))
        if self.target is not None and self.subject_resource is None:
            object.__setattr__(self, "subject_resource", self.target.resource)
        # A type with a config of its own keeps it over the one
        # ``command_adapter`` closes a command with, so a command has none.
        command = self.command_type
        if issubclass(command, BaseModel) or _keeps_config(command):
            raise TypeError(
                f"Capability {self.name!r} command {command.__name__} keeps a Pydantic config of its own; "
                "declare it a frozen dataclass or a TypedDict, which HQ closes."
            )
        # A retry is the runner's to answer once (``execute_once``), so no
        # handler is handed the key to answer it a second way.
        if IDEMPOTENCY_FIELD in _declared(command):
            raise TypeError(
                f"Capability {self.name!r} command {command.__name__} declares {IDEMPOTENCY_FIELD}; "
                "the capability runner keeps the retry key, so leave it out."
            )
        if unknown := self.also_takes.keys() - _declared(command):
            raise TypeError(
                f"Capability {self.name!r} asks a permission for {sorted(unknown)}, no field of its command."
            )
        # A kept write lays what it is sent over its target as stored, and the
        # resource is where HQ finds and lists the targets it writes to.
        if self.keeps and self.target and not self.subject_resource:
            raise TypeError(
                f"Capability {self.name!r} keeps what it is not sent of its target, so it names the resource "
                "that lists its targets: declare its Target's resource."
            )
        # A press, a heading and a toast open on these words as written, so
        # each opens raised past a leading glyph ("★ Favorite").
        for said in (self.label, self.verb, *(words for _, words in self.variants)):
            if next((letter for letter in said if letter.isalpha()), "").islower():
                raise ValueError(f"Capability {self.name!r} words {said!r} open lowercase; raise the first letter.")
        if self.passkey is not None:
            hints = annotationlib.get_annotations(command, format=Format.FORWARDREF).values()
            if not self.effect.changes or any(map(upload_of, hints)):
                raise TypeError(
                    f"Capability {self.name!r} asks for a passkey, so it changes something and takes no file: "
                    "its press is kept while the person confirms."
                )
            # One no agent may hold has none to wait.
            if self.waits is None and any(could_hold(door, self.required_capabilities) for door in AGENT_SURFACES):
                object.__setattr__(self, "waits", every_call)
        takes = declared(self.handler, RUNNER_KEYWORDS)
        if (self.asks is not None) != (ASKED_KEYWORD in takes) or (self.asks is not None and self.effect.changes):
            raise TypeError(
                f"Capability {self.name!r} declares `asks` exactly when its handler takes `asked`, and only as a "
                "read: a change held for approval runs inside the approval's transaction."
            )
        object.__setattr__(self, "takes", takes - {"principal"} if CONSENT_KEYWORD in takes else takes)

    @property
    def checks_stale(self) -> bool:
        """Whether a call of it may carry the stale-write token: it changes a record that says when it last changed."""

        return self.effect.changes and self.target is not None and self.target.dated

    @property
    def writes(self) -> tuple[str, ...]:
        """The kind of declaration it writes on a call, where that is not its record's."""

        return (self.change.kind,) if isinstance(self.change, Declares) else ()

    @property
    def about_tools(self) -> tuple[tuple[str, ...], ...]:
        """What it acts on and what it writes, by kind or provider: a page
        lists it where the install has one of each (``page_reads.here``)."""

        return (self.tools, self.target.kinds if self.target else (), self.writes)

    @property
    def title(self) -> str:
        """The command's name wherever a person reads it."""

        return self.label or human_label(self.name)

    def wanted(self, variant: str = "") -> str:
        """What asking for the command wants done, ``{target}`` where its
        record goes: its declared ``wants``, else its words mid-sentence with
        the target after them ("delete the message {target}" from "Delete a
        message"), or a variant's words for it: a verb alone acts on it
        ("block {target}"), more is done for it ("turn off updates for
        {target}")."""

        if variant:
            phrase = lower_first(self.words(variant))
            if not self.target:
                return phrase
            return f"{phrase} for {TARGET}" if " " in phrase else f"{phrase} {TARGET}"
        if self.wants:
            return self.wants
        phrase = lower_first(self.title)
        if not self.target:
            return phrase
        verb, _, rest = phrase.partition(" ")
        article, _, noun = rest.partition(" ")
        if article in ("a", "an") and noun:
            phrase = f"{verb} the {noun}"
        return f"{phrase} {TARGET}"

    def words(self, variant: str = "") -> str:
        """What a button for the command says: its verb, else its name, or
        one of its declared variants. An undeclared variant is a KeyError."""

        if variant:
            return dict(self.variants)[variant]
        return self.verb or self.title

    def does(self, variant: str = "") -> Effect:
        """What a press of the command in the mode ``variant`` does."""

        return self.milder.get(variant, self.effect)

    def requested(self, subject: str = "", *, again: bool = False) -> str:
        """What a press says once the command is asked for, in its own words."""

        return requested(self.words(), subject, again=again)


@cache
def answer_type(handler: Callable[..., object]) -> Any | None:
    """What ``handler`` answers, a capability's or a read's: the TypedDict its
    return annotation names, or None where that names no precise shape.

    The annotation is the one declaration of the answer. An unresolvable one
    answers None, so an extension's result never fails the document that
    lists it.
    """

    try:
        declared = inspect.signature(handler, eval_str=True).return_annotation
        while isinstance(declared, TypeAliasType):
            declared = declared.__value__
    except Exception:  # noqa: BLE001 - whatever an extension's annotation raises, its answer is an object
        return None
    members = get_args(declared) if get_origin(declared) is Union else (declared,)
    if not all(is_typeddict(member) for member in members):
        return None
    return members[0] if len(members) == 1 else Union[members]  # noqa: UP007 - built from a tuple of types


def requested(words: str, subject: str = "", *, again: bool = False) -> str:
    """What a press of the button saying ``words`` says once its work is asked
    for: the one sentence every action's toast is."""

    about = f" for {subject}" if subject else ""
    return ended(f"{words} {'was already requested' if again else 'requested'}{about}")


# What every adapter reads beside a resource query as the keys to return, so
# no query model may declare it (integration_validation), and what it keeps,
# as every door that takes it says so.
RESERVED_QUERY_FIELD = "fields"
FIELD_MASK = (
    "The fields to keep in each record: a name keeps that whole value (`observed_at`); a dotted path keeps "
    "only that part, in every element of a list (`items.waiting`); `*` keeps every field. Absent, a list "
    "keeps the fields `describe_resources` names as its `operations.list.fields`, and a read of one record "
    "keeps the whole record."
)
# The query field a page past the first is asked by, read by the resource
# layer around the handler (application.resources) and never passed to it.
PAGE_FIELD = "page"


def typed_keys(kind: type) -> tuple[str, ...]:
    """A TypedDict's keys, its own and those it extends, in declared order."""

    # Read as forward references, so a type the annotations name need not be
    # importable yet when a spec is declared.
    return tuple(annotationlib.get_annotations(kind, format=Format.FORWARDREF))


# The query field a list's order is asked by, which a list that declares its
# sorts takes, and the one a searched kind's text is, each read by the resource
# layer around the handler and never passed to it.
SORT_FIELD = "sort"
SEARCH_FIELD = "query"


@dataclass(frozen=True, slots=True)
class ListSort:
    """One order a list is read in: its name in the query's ``sort``, which a
    column's heading links by (``date``, ``-date``), its label, and the
    ordering it stands for (a field or an annotation, ``-`` descending),
    where that is not the name, and an example where the items do not show
    the order: it makes records and answers their identifiers in it."""

    name: str
    label: str
    ordering: tuple[str, ...] = ()
    _: KW_ONLY
    example: Callable[[], Iterable[object]] | None = None

    def __post_init__(self) -> None:
        if not self.ordering:
            object.__setattr__(self, "ordering", (self.name,))

    @classmethod
    def both(cls, name: str, label: str, reverse: str = "") -> tuple[ListSort, ListSort]:
        """The order ``name`` names and its reverse, said ``label`` and
        ``reverse``; a column of words names its own two from its heading
        alone, "Vendor A–Z" and "Vendor Z–A"."""

        if not reverse:
            label, reverse = f"{label} A–Z", f"{label} Z–A"
        return cls(name, label), cls(reversed_sort(name), reverse)


def reversed_sort(name: str) -> str:
    """The sort that reads ``name``'s order the other way: ``date`` and ``-date``."""

    return name[1:] if name.startswith("-") else f"-{name}"


# The values a list is narrowed by, as one choice: each value it takes and its words.
type Choices = Iterable[tuple[Any, str]]


@dataclass(frozen=True, slots=True)
class ListFilter:
    """One field a list is narrowed by to any of several values, sent
    comma-separated (``status=active,idea``): its name, its label, the values
    it takes with their words, or what reads them where they are a few of the
    records' own (a year), and the lookup it narrows by where that is not its
    name, or the condition the values asked keep a row by where no one lookup
    says it. One ``typed`` takes values that grow with the records (a
    subject, a delivery id), typed by the asker rather than offered, so it
    declares no ``choices``, and the ``pattern`` each is held to. One whose
    values are read declares one only where its lookup takes less than any
    text (a year, a number), and one that narrows its own way says what it
    keeps in its ``description``. ``unasked`` is what the list keeps while
    neither it nor a search is asked."""

    name: str
    label: str
    choices: Choices | Callable[[], Choices] = ()
    _: KW_ONLY
    lookup: str = ""
    pattern: str = ""
    unasked: Q | None = None
    narrows: Callable[[list[str]], Q] | None = None
    description: str = ""
    typed: bool = False
    # The tools a value is about, by the value: a page offers it where the install has one.
    tools: Mapping[str, tuple[str, ...]] = frozendict()

    def __post_init__(self) -> None:
        if not self.lookup:
            object.__setattr__(self, "lookup", self.name)
        if self.typed and self.choices != ():
            raise ValueError(f"Filter {self.name!r} is typed, so it offers no choices.")
        if self.typed and not self.pattern:
            raise ValueError(f"Filter {self.name!r} is typed, so it declares the pattern it keeps to.")
        if self.typed or callable(self.choices):
            # A value read from the records is looked up as it is sent, so only its commas say anything.
            object.__setattr__(self, "pattern", self.pattern or r"^[^,]+(?:,[^,]+)*$")
            return
        object.__setattr__(self, "choices", tuple(self.choices))
        if not self.pattern:
            object.__setattr__(self, "pattern", several_of(str(value) for value, _ in self.choices))

    @property
    def offered(self) -> tuple[str, ...]:
        """Each value it takes where every one is declared; none for one read or typed."""

        return (
            ()
            if self.typed or callable(self.choices)
            else tuple(dict.fromkeys(str(value) for value, _ in self.choices))
        )

    def options(self) -> tuple[tuple[str, str], ...]:
        """Each value it takes as it is sent, and its words; none for one typed."""

        return tuple(
            (str(value), label) for value, label in (self.choices() if callable(self.choices) else self.choices)
        )


@dataclass(frozen=True, slots=True)
class ListToggle:
    """A flag a list is narrowed by (``no_receipts=true``): its name, its
    label, what it keeps in a sentence and as the condition that keeps it,
    and its example: it makes records and answers the identifiers of those
    the flag keeps and of those it leaves out. ``unasked`` is what the list
    keeps while the flag is off, for a flag that brings rows back."""

    name: str
    label: str
    description: str
    keeps: Q
    example: Callable[[], tuple[Iterable[object], Iterable[object]]] | None = None
    _: KW_ONLY
    unasked: Q | None = None


# The query fields a list with a span is narrowed to a span of time by.
SINCE_FIELD = "since"
BEFORE_FIELD = "before"


@dataclass(frozen=True, slots=True)
class ListSpan:
    """The span of time a list is narrowed to by one moment of its records
    (``since`` and ``before``): the lookup it reads, and that moment's label
    ("Received"), which its two fields' words name."""

    lookup: str
    label: str

    def keeps(self, since: Any, before: Any) -> Q:
        """The condition the moments asked keep a row by: at or after
        ``since`` and before ``before``, each where it is asked."""

        kept = Q()
        if since is not None:
            kept &= Q(**{f"{self.lookup}__gte": since})
        if before is not None:
            kept &= Q(**{f"{self.lookup}__lt": before})
        return kept


@dataclass(frozen=True, slots=True)
class StoredRead:
    """A kind of record HQ stores, as it is listed and read one at a time: its
    rows, what one row says, whose return annotation is the list's item, and
    the unique field that names one. A list and a record are read from it
    alone, so neither can hold a row the other does not, and a name nothing
    has is refused in one sentence."""

    rows: type[Model] | QuerySet[Any, Any]
    row: Callable[..., object]
    # Blank for a kind that is only listed.
    key: str = ""
    _: KW_ONLY
    # What a read of one says, where that is more than its row.
    record: Callable[..., object] | None = None
    # Reads the rows at each read, for who asks, where they turn on that or on
    # what HQ stores: ``rows`` itself is made once, as the kind is declared.
    read: Callable[[Principal | None], QuerySet[Any, Any]] | None = None
    # The key of a record the showcase holds, the API document's example.
    example: str | int | None = None

    def __post_init__(self) -> None:
        if self.key and not self._column.unique:
            raise ValueError(f"{self._model.__name__}.{self.key} is not unique, so it names no one record.")

    @property
    def _model(self) -> type[Model]:
        return self.rows.model if isinstance(self.rows, QuerySet) else self.rows

    @property
    def _column(self) -> ModelField[Any, Any]:
        return cast("ModelField[Any, Any]", self._model._meta.get_field(self.key))

    @property
    def key_type(self) -> Any:
        """What a call names one by, from the column that holds it."""

        if isinstance(self._column, UUIDField):
            return UUID
        return RecordId if isinstance(self._column, IntegerField) else str

    def _read_by(self, principal: Principal | None) -> QuerySet[Any, Any]:
        if self.read is not None:
            return self.read(principal)
        return self.rows.all() if isinstance(self.rows, QuerySet) else self.rows._default_manager.all()

    def __call__(self, *, limit: int = 50, principal: Principal | None = None) -> ResourceCollection:
        """One page of the rows, in their own order where the list declares none."""

        rows = guarded(self._read_by(principal))
        return page_of(
            rows, limit, order=cast("tuple[str, ...]", rows.query.order_by), each=_said_to(self.row, principal)
        )

    @property
    def detail(self) -> DetailRead:
        """The read of one record."""

        says = self.record or self.row

        # Answers what ``says`` does, so it is annotated as it is.
        @wraps(says)
        def one(name: object, *, principal: Principal | None = None) -> object:
            try:
                found = self._read_by(principal).get(**{self.key: name})
            except ObjectDoesNotExist:
                # The model's and the column's own names, declared in code.
                noun, named_by = str(self._model._meta.verbose_name), lower_first(field_label(self.key))
                raise missing(cast("Sentence", noun), cast("Sentence", named_by)) from None
            return _said_to(says, principal)(found)

        return DetailRead(one, example=self.example)


def _said_to(says: Callable[..., object], principal: Principal | None) -> Callable[[Any], object]:
    return says if principal is None else partial(says, principal=principal)


@dataclass(frozen=True, slots=True)
class ListRead:
    """A resource's list read, declared whole: the reader that answers it (a
    ``StoredRead`` for a kind HQ stores), the fields of its own its query
    takes, the TypedDict one item is whole (``fields=*``), which a
    ``StoredRead`` says itself, and the keys each item keeps when the caller
    names none, so a page costs what it shows (every key of ``item`` where it
    names none). A list answers only its item's keys, and the API document
    types each item by it.

    A list that declares ``sorts`` takes ``sort``, one of their names, and is
    read in the first where it is asked none and is not searched. Each of its
    ``filters`` and ``toggles`` is a query field of its own, and ``totals``
    reads what the rows it matched add up to, answered beside its page. A
    list that declares its ``span`` takes ``since`` and ``before``."""

    # It may come from an extension, so its result is checked at the call
    # (application.resources) rather than trusted from the annotation.
    reader: Callable[..., object]
    query: type[BaseModel] = field(default_factory=lambda: BoundedQuery)
    item: type = object
    _: KW_ONLY
    fields: tuple[str, ...] = ()
    sorts: tuple[ListSort, ...] = ()
    filters: tuple[ListFilter, ...] = ()
    toggles: tuple[ListToggle, ...] = ()
    totals: Callable[[Any], Mapping[str, Any]] | None = None
    # False for a list too long to count on every read: its pages say whether
    # more follow, and no total.
    counted: bool = True
    span: ListSpan | None = None
    # Whether the resource layer cuts the page: a list derived whole, whose
    # query names no ``limit``, takes ``limit`` and ``page`` as every list does.
    cut: bool = field(init=False, default=False)

    def __post_init__(self) -> None:
        if self.item is object:
            said = answer_type(self.reader.row) if isinstance(self.reader, StoredRead) else None
            if said is None:
                raise ValueError(f"A list names the TypedDict each item is: {self.reader!r} says none.")
            object.__setattr__(self, "item", said)
        if not self.fields and is_typeddict(self.item):
            object.__setattr__(self, "fields", typed_keys(self.item))
        object.__setattr__(self, "cut", "limit" not in self.query.model_fields)

    def ordering(self, name: str | None) -> tuple[str, ...]:
        """The ordering ``sort`` names; none for no name."""

        return next((sort.ordering for sort in self.sorts if sort.name == name), ())

    def keeps(self, asked: Mapping[str, Any], *, searched: bool) -> Q:
        """The condition the filters and toggles ``asked`` keep a row by."""

        kept = Q()
        for each in self.filters:
            if values := asked.get(each.name):
                chosen = values.split(",")
                kept &= each.narrows(chosen) if each.narrows else Q(**{f"{each.lookup}__in": chosen})
            elif each.unasked is not None and not searched:
                kept &= each.unasked
        for toggle in self.toggles:
            if asked.get(toggle.name):
                kept &= toggle.keeps
            elif toggle.unasked is not None:
                kept &= toggle.unasked
        if self.span is not None:
            kept &= self.span.keeps(asked.get(SINCE_FIELD), asked.get(BEFORE_FIELD))
        return kept

    def derived_fields(self) -> tuple[str, ...]:
        """The query fields its declarations derive, which the resource layer
        reads around its handler: the sort, each filter and toggle, the span's
        two, and a page's size where it cuts the page."""

        return (
            *((SORT_FIELD,) if self.sorts else ()),
            *(each.name for each in self.filters),
            *(each.name for each in self.toggles),
            *((SINCE_FIELD, BEFORE_FIELD) if self.span else ()),
            *(("limit",) if self.cut else ()),
        )


def _asked_by(read: ListRead, *, searched: bool) -> type[BaseModel]:
    """``read``'s query taking a field for each filter and toggle it declares,
    the text it is ``searched`` by and ``sort`` where it declares sorts, so the
    API document says each and any value they do not take is refused."""

    asked: dict[str, Any] = {}
    if searched:
        asked[SEARCH_FIELD] = (SearchText, None)
    asked |= {
        each.name: (
            str | None,
            Field(
                default=None,
                title=each.label,
                max_length=2000,
                pattern=each.pattern,
                description=each.description
                or f"Only the records whose {lower_first(each.label)} is one of these, comma-separated; absent, every one.",
            ),
        )
        for each in read.filters
    }
    asked |= {
        toggle.name: (bool, Field(default=False, title=toggle.label, description=toggle.description))
        for toggle in read.toggles
    }
    if span := read.span:
        moment = lower_first(span.label)
        asked |= {
            name: (
                Moment | None,
                Field(
                    default=None,
                    title=f"{span.label} {name}",
                    description=f"Only the records {moment} {words} this moment, an ISO 8601 date-time "
                    "(a day is its first moment, and one with no offset is in HQ's time zone); absent, any.",
                ),
            )
            for name, words in ((SINCE_FIELD, "at or after"), (BEFORE_FIELD, "before"))
        }
    if read.sorts:
        names = tuple(sort.name for sort in read.sorts)
        ranked = "the best match first for a search, else " if searched else ""
        words = ended(f"The order the records come in; absent, {ranked}{lower_first(read.sorts[0].label)}")
        choice: Any = Literal[names]
        asked[SORT_FIELD] = (Annotated[choice | None, Field(description=words)], None)
    if read.cut:
        # Absent, the page is the whole list, as the handler derives it.
        asked["limit"] = (WholeLimit, None)
        asked[PAGE_FIELD] = (PageNumber, 1)
    if declared := sorted(asked.keys() & read.query.model_fields.keys()):
        raise ValueError(f"{read.query.__name__} declares {declared}, which its list's declarations derive.")
    if not asked:
        return read.query
    return create_model(read.query.__name__, __base__=read.query, __doc__=read.query.__doc__, **asked)


@dataclass(frozen=True, slots=True)
class DetailRead:
    """A resource's read of one record: the reader that answers it, its
    return annotation the TypedDict it answers, and the identifier of a record
    the showcase holds, which the API document gives as its example."""

    # Like a list's handler, checked at the call.
    reader: Callable[..., object]
    _: KW_ONLY
    example: str | int | None = None


@dataclass(frozen=True, slots=True)
class ResourceSpec(Requires):
    """One declaration of a readable domain and every operation it supports."""

    name: str
    label: str
    summary: str
    required_capability: Capability | str | tuple[Capability | str, ...]
    _: KW_ONLY
    listing: ListRead | None = None
    detail: DetailRead | None = None
    identifier: str | None = None
    # A type, or one an ``Annotated`` bounds (``RecordId``).
    identifier_type: Any = str
    search: SearchDefinition | None = None
    web_route: str = ""
    # The handlers also take ``principal=``: the answer depends on what the
    # caller may see, not only on whether it may read the resource.
    pass_principal: bool = False
    # What its list is asked with: ``ListRead.query``, and a field for each
    # thing the list and its search declare.
    query: type[BaseModel] = field(init=False, default=BaseModel)

    def __post_init__(self) -> None:
        # A stored kind's list says how one is read.
        if self.listing and isinstance(stored := self.listing.reader, StoredRead) and stored.key:
            object.__setattr__(self, "detail", stored.detail)
            object.__setattr__(self, "identifier", stored.key)
            object.__setattr__(self, "identifier_type", stored.key_type)
        if self.listing:
            # A search finds records by their identifier, so it cannot narrow a list of something else.
            searched = self.search is not None and self.lists_its_records
            object.__setattr__(self, "query", _asked_by(self.listing, searched=searched))
        # A search declared through ``SearchDefinition.of`` is this resource's
        # by name and label.
        if isinstance(self.search, SearchDefinition):
            found = replace(self.search, scope=self.search.scope or self.name, label=self.search.label or self.label)
            object.__setattr__(self, "search", found)

    @property
    def lists_its_records(self) -> bool:
        """Whether its list holds the records its identifier names: a list
        derived of items that hold none lists something else."""

        return self.listing is not None and (
            isinstance(self.listing.reader, StoredRead) or self.identifier in (None, *typed_keys(self.listing.item))
        )

    @property
    def read_around(self) -> frozenset[str]:
        """The query fields the resource layer reads around the list's handler
        and never passes to it: the page, the sort, the filters and toggles,
        a searched kind's text, and a page's size where it cuts the page."""

        declared = self.listing.derived_fields() if self.listing else ()
        return frozenset({PAGE_FIELD, *declared, *((SEARCH_FIELD,) if self.search else ())})


@dataclass(frozen=True, slots=True)
class Offer:
    """One press an instance offers: the command it runs and what it runs on,
    its target or each field of its command the instance knows, spelled as
    ``capabilities.named_by`` spells a call's. One that leaves out what its
    command must be told is refused as it is made, so every offer has
    something a call is held to."""

    command: str
    on: Named

    def __post_init__(self) -> None:
        spec = command_spec(self.command)
        stated = isinstance(self.on, str) and self.on if spec.target else isinstance(self.on, Mapping)
        if not stated or (not self.on and not _about_one_thing(spec)):
            raise ValueError(f"An offer of {self.command} names nothing it runs on: {self.on!r}.")

    def takes(self, call: Named) -> bool:
        """Whether a call of its command that names ``call`` is this press:
        the same target, or the same value of every field it names, a list in
        any order. A field it does not name is its asker's to fill."""

        if isinstance(self.on, Mapping):
            return isinstance(call, Mapping) and all(
                _values(value) == _values(call.get(name)) for name, value in self.on.items()
            )
        return self.on == call


def _values(value: object) -> frozenset[str]:
    return frozenset(map(str, value)) if isinstance(value, tuple | list) else frozenset((str(value),))


def _about_one_thing(spec: CapabilitySpec) -> bool:
    """Whether naming the command says all it runs on: it asks for no field,
    or writes the one record it keeps (``Kept``)."""

    return not capability_schema(spec).get("required") or spec.keeps is not None
