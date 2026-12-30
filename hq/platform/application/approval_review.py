"""What a person is shown of a held request: the comparison it is decided on, and the sentence it is read by.

Apart from ``approvals``, which holds, fingerprints and decides a request, so
the words and the diff move without touching the gate.
"""

from collections.abc import Iterable, Mapping
from dataclasses import dataclass, replace
from difflib import unified_diff
from typing import Any, NamedTuple

from django.utils import timezone

from hq.domains.control_plane.models import ApprovalRequest, ApprovalState, ManagedResource
lazy from hq.domains.control_plane.observations.forgejo import ForgejoRepositoryRecord
lazy from hq.domains.control_plane.provider_adapters.automation import OPERATION_KIND
lazy from hq.domains.control_plane.provider_spec import ProviderSpec, connection_fields
lazy from hq.domains.control_plane.providers import PROVIDERS, read_spec

from .approval_subjects import COMPARED, DECLARATIONS, WARNINGS, ToRun
from .approvals import NO_OFFER, offers
from .contracts import Effect
from .doors import NOBODY, Attribution
from .held_answer import stands
from .labels import dotted
from .page_body import Notice
from .payload_words import UNREAD, ChangeRow, as_written, changed_words, document, path_words
from .pieces import Partial
from .quoted import Quoted
from .security import Principal, is_interactive
from .tables import Cell, Fact, Piece
from .tone import Phrase, Tone
lazy from . import capabilities
lazy from .action_links import read_link
lazy from .asks import DONE, Standing, decided
lazy from .automation_heads import brings
lazy from .automation_runs import PREVIEWED, manifest_of
lazy from .automation_verdict import preview_of
lazy from .command_fields import named_records
lazy from .command_forms import switch_field, switched
lazy from .command_targets import item_name
lazy from .entity_links import entity_link, kind_label, record_name
lazy from .facts import records_of
lazy from .history import asked_by, asking, who_did_each
lazy from .infrastructure import managed
lazy from .instance_rows import carried
lazy from .integration_specs import ADD, TARGET, CapabilitySpec, capability_fields, capability_schema
lazy from .labels import capfirst, lower_first, one, say
lazy from .linked_accounts import merger, would_be
lazy from .moments import when
lazy from .pages import PageAction
lazy from .playbook_about import held_title
lazy from .resource_operations import serialize_operation
lazy from .resources import resource_registry
lazy from .sensitivity import readable_records, reads_whole
lazy from .ui import counted
lazy from .work_runs import call_work, cancel_action


@dataclass(frozen=True, slots=True)
class ChangeGroup:
    """One record of the many a comparison holds, such as a playbook of a
    catalog: the fields of it that move, each named within it, and none when
    it stays as it is."""

    label: str
    rows: tuple[ChangeRow, ...]
    # What the record is at a glance, from its ``SUMMARY``: its name and what it does.
    summary: ChangeRow | None = None
    # Whether the change lets the record do more, as a request's warning
    # that names it says; its row is marked for attention, never said again.
    widens: bool = False

    @property
    def changed(self) -> bool:
        return bool(self.rows)

    @property
    def named(self) -> tuple[ChangeRow, ...]:
        """Its fields that move, each named by the record too ("Empty a cache › Access")."""

        return tuple(replace(row, within=self.label) for row in self.rows)

    @property
    def whole(self) -> str:
        """ "added" or "removed" when the record comes or goes as a whole, so
        its one row says it and its fields fold; "" otherwise."""

        changes = {row.change for row in self.rows}
        return changes.pop() if len(changes) == 1 and changes <= {"added", "removed"} else ""


def _listed(rows: list[ChangeRow]) -> ChangeGroup:
    """The record of a list ``rows`` are the fields of, at a glance by the first that says more than its name."""

    fields = tuple(replace(row, label=row.listed.label) for row in rows if row.listed is not None)
    name = next(row.listed.name for row in rows if row.listed is not None)
    glance = next((row for row in fields if name not in (row.before, row.after)), None)
    return ChangeGroup(name, fields, glance and replace(glance, after=glance.after or glance.before))


@dataclass(frozen=True, slots=True)
class ChangePreview:
    """The comparison a decision is taken on.

    ``rows`` compares a parsed document value by value; ``lines`` is the
    unified diff for content that will not parse; ``groups`` holds each record
    of a comparison of many.
    """

    label: str
    rows: tuple[ChangeRow, ...]
    lines: tuple[str, ...]
    # Whether the request sets these values on its record, so one that moves
    # is said as the change itself.
    amends: bool = False
    groups: tuple[ChangeGroup, ...] = ()
    # Whether the change is made, as an audit entry's is, so each row says
    # what it did; one held for approval says what it would do.
    made: bool = False
    # What every row that moves says under Status once its request is settled
    # and the change is not made (``settled``): how the work making it stands,
    # or how the request ended; None while it is held or once it is made.
    stands: Phrase | None = None
    # What the card says where no row or line is shown, so an empty
    # comparison is never one left out; "" where nothing was compared to decide on.
    nothing: str = ""
    # The rows a notification row says, where its title says the others (a run's inputs,
    # what a record still to be made holds).
    leads: tuple[ChangeRow, ...] = ()
    # The whole change where the rows show part of it (an update's files on
    # GitHub), the section's quiet link; "" for none.
    more_label: str = ""
    more_url: str = ""
    # What the change does beside the values it moves (an update's run), as
    # the card's first facts, and as its notification row says it after the move.
    facts: tuple[Fact, ...] = ()
    beside: str = ""

    @property
    def changes(self) -> tuple[ChangeRow, ...]:
        """Every value that moves, a grouped one named by its record too."""

        return (*self.rows, *(row for group in self.groups for row in group.named))

    @property
    def folded(self) -> tuple[tuple[ChangeRow, ...], tuple[ChangeGroup, ...]]:
        """``rows`` and ``groups`` as a table draws them: where several records
        of a list come or go whole, each a group of its own."""

        listed: dict[str, list[ChangeRow]] = {}
        for row in self.rows:
            if row.listed is not None:
                listed.setdefault(row.listed.record, []).append(row)
        found = {record: group for record, rows in listed.items() if (group := _listed(rows)).whole and len(rows) > 1}
        if len(found) < 2:
            return self.rows, self.groups
        rest = tuple(row for row in self.rows if row.listed is None or row.listed.record not in found)
        return rest, (*found.values(), *self.groups)

    @property
    def moves(self) -> tuple[Any, ...] | None:
        """The things a reader sees move: each value apart from any record,
        and each record that changes as one; None for a diff, which counts none."""

        if not self.rows and not self.groups:
            return None
        return (*self.rows, *(group for group in self.groups if group.changed))

    @property
    def unchanged(self) -> tuple[str, ...]:
        """The records that stay as they are, named on one line rather than shown."""

        return tuple(group.label for group in self.groups if not group.changed)

    @property
    def empty(self) -> bool:
        return not self.changes and not self.lines

    @property
    def compares(self) -> bool:
        """Whether there is a before to show, or only what would be written."""

        return any(row.change != "added" for row in self.changes)


# What an empty comparison says: every value sent is the one held, or what a
# deletion takes was not read. An act that sends none is said whole by its title.
NO_CHANGE = "No value changes"
NOT_READ = "Current value unknown"


def _text_fields(before: dict[str, Any], after: dict[str, Any]) -> tuple[str, ...]:
    """Fields that stayed unparsed text on both sides, differ, and run over
    lines. A one-line value is a value, said as a row like any other.
    """

    def text(value: Any) -> bool:
        return isinstance(document(value), str)

    return tuple(
        sorted(
            field
            for field in set(before) | set(after)
            if text(was := before.get(field, ""))
            and text(now := after.get(field, ""))
            and str(was) != str(now)
            and "\n" in f"{was}{now}"
        )
    )


def compare(
    before: dict[str, Any],
    after: dict[str, Any],
    *,
    label: str,
    amends: bool = False,
    schema: Mapping[str, Any] | None = None,
) -> ChangePreview:
    """The values that differ between two specs, each named and said in words,
    through the ``schema`` of their kind when there is one, and a line diff
    where a document will not parse.
    """

    text = _text_fields(before, after)
    structural_before = {key: value for key, value in before.items() if key not in text}
    structural_after = {key: value for key, value in after.items() if key not in text}
    rows = changed_words(structural_before, structural_after, schema=schema)
    lines: list[str] = []
    for field in text:
        diff = tuple(
            unified_diff(
                str(before.get(field, "")).splitlines(),
                str(after.get(field, "")).splitlines(),
                fromfile=f"{field} (now)",
                tofile=f"{field} (requested)",
                lineterm="",
                n=2,
            )
        )
        # What a lone text is, and where it moves first, its heading and its lines say.
        lines.extend(diff[3:] if len(text) == 1 else diff)
    return ChangePreview(label=label, rows=rows, lines=tuple(lines), amends=amends, nothing=NO_CHANGE)


def _records(value: Any) -> bool:
    """Whether a field holds many records of one kind, each by its name."""

    return isinstance(value, Mapping) and bool(value) and all(isinstance(each, Mapping) for each in value.values())


# The key a record of a grouped comparison names itself by at a glance: a
# mapping of ``label`` (its name, which its group is headed by) and ``value``
# (what it does, in a sentence), the one row a record that comes or goes shows.
SUMMARY = "_summary"


def _summary(record: Mapping[str, Any], change: str) -> ChangeRow | None:
    said = record.get(SUMMARY)
    if not isinstance(said, Mapping):
        return None
    # As written: a record's name may be its author's (``quoted.Quoted``).
    words = said.get("value", "")
    return ChangeRow(label=said.get("label", ""), before=words, after=words, change=change)


def _fields(record: Any) -> dict[str, Any]:
    return {field: value for field, value in dict(record or {}).items() if field != SUMMARY}


def _group(name: Any, was: Any, now: Any) -> ChangeGroup:
    """One record of a grouped comparison: its fields that move, and its
    summary from the side it is on."""

    shown = _summary(now or was or {}, "added" if now is not None else "removed")
    label = shown.label if shown is not None and shown.label else as_written(str(name))
    return ChangeGroup(label=label, rows=changed_words(_fields(was), _fields(now)), summary=shown)


def grouped(
    before: Mapping[str, Any], after: Mapping[str, Any], *, label: str, schema: Mapping[str, Any] | None = None
) -> ChangePreview:
    """``compare``, with each record of a field that holds many (a catalog's
    playbooks) a group of its own: its fields that move, none when it stays."""

    fields = [*before, *(key for key in after if key not in before)]
    held = [key for key in fields if _records(before.get(key)) or _records(after.get(key))]
    rest = compare(
        {key: value for key, value in before.items() if key not in held},
        {key: value for key, value in after.items() if key not in held},
        label=label,
        schema=schema,
    )
    groups: list[ChangeGroup] = []
    for key in held:
        was, now = dict(before.get(key) or {}), dict(after.get(key) or {})
        groups.extend(_group(name, was.get(name), now.get(name)) for name in sorted(set(was) | set(now)))
    return replace(rest, groups=tuple(groups))


def preview(held: ApprovalRequest, reader: Principal | None = None) -> ChangePreview:
    """What approving this request would change, as ``reader`` may read it
    (``_rows_for``). None is any reader: an AI-facing surface's, or whoever
    reads a sentence HQ keeps, so one left out never tells more.

    The comparison is what the call would change as it was asked
    (``approval_subjects.Change``): amending a declaration is read against
    what HQ intends, and applying one against what was last found live.
    """

    spec = capabilities.capability_spec(held.capability)
    if spec is not None and spec.shown is not None:
        return spec.shown(held)
    return compared_with(held, reader)


def compared_with(held: ApprovalRequest, reader: Principal | None = None) -> ChangePreview:
    """The comparison ``held`` was asked on, or what its call sends where it has none (``asked_with``)."""

    spec = capabilities.capability_spec(held.capability)
    compared = held.baseline.get(COMPARED)
    if isinstance(compared, Mapping):
        provider = PROVIDERS.get(compared.get("kind", ""))
        before, after = compared["before"], compared["after"]
        schema = provider.schema() if provider is not None else None
        shown = grouped(before, after, label=_headed(held, before, after, compared["label"]), schema=schema)
        if provider is not None and schema is not None and _made(held):
            shown = replace(shown, leads=_leads(held, reader, _settings(provider, after), schema))
        if spec is None or _SETTINGS not in capability_fields(spec):
            return shown
        # What it sends beside the settings, or without them: whether HQ keeps the record, its key and its type.
        filed = {"key": held.target, "kind": held.resource_kind, "enabled": held.baseline.get("enabled", UNREAD)}
        sent = _record_preview(spec, held, filed, reader)
        return replace(shown, amends=True, rows=(*shown.rows, *sent.rows), leads=(*shown.leads, *sent.leads))
    return asked_with(held, reader)


def asked_with(held: ApprovalRequest, reader: Principal | None = None) -> ChangePreview:
    """What ``held``'s call sends, against what it changes as it was read (``_record_preview``)."""

    spec = capabilities.capability_spec(held.capability)
    if spec is None:
        # Its command left the catalog, and its fields' words with it.
        return grouped({}, {}, label="Will change")
    # What a call does to a declaration beside its settings is its own act, never a value of the record.
    holds = {} if spec.subject_resource == DECLARATIONS else held.baseline
    return _record_preview(spec, held, holds, reader)


def _headed(held: ApprovalRequest, before: Mapping[str, Any], after: Mapping[str, Any], label: str) -> str:
    """What heads a change to a declaration: its kind's words for what it does
    (``ProviderSpec.change_words``), else ``label``."""

    provider = PROVIDERS.get(held.resource_kind)
    said = provider.change_words(before, after) if provider is not None and provider.change_words else ""
    return said or label


# Fields that steer a request rather than being written by it.
_CONTROL_FIELDS = frozenset({"confirm", "idempotency_key", "reason"})
# A declaration's settings, which ``compare`` reads as the document they are.
_SETTINGS = "spec"


# Said beside every field that names docs, to a reader not every doc is told
# to: always, so it never tells whether the request links one.
DOCS_UNTOLD = "Sensitive docs are not shown"


def _names_docs(field: Mapping[str, Any]) -> bool:
    named = named_records(field)
    return named is not None and named["resource"] == "documentation"


def _rows_for(
    reader: Principal | None, before: Mapping[str, Any], after: Mapping[str, Any], schema: Mapping[str, Any]
) -> tuple[ChangeRow, ...]:
    """The values that differ as ``reader`` may read them. To one who reads
    not every doc, a field that names docs (``Names``) compares only those it
    may, says so, and is said to change where none of those moves."""

    fields = schema["properties"]
    docs = () if reads_whole(reader) else [name for name in {**before, **after} if _names_docs(fields.get(name, {}))]
    if not docs:
        return changed_words(before, after, schema=schema)
    rest = [{name: value for name, value in side.items() if name not in docs} for side in (before, after)]
    rows = [*changed_words(*rest, schema=schema)]
    for name in docs:
        if name not in before and not after.get(name):
            # A record made with none.
            continue
        key = (named_records(fields[name]) or {}).get("key") or "doc_id"
        told = [{name: _readable(side[name], key, reader)} if name in side else {} for side in (before, after)]
        unmoved = ChangeRow(
            label=path_words((name,), schema),
            before="",
            after="",
            change="changed" if name in before else "added",
            redacted=True,
        )
        rows += [replace(row, note=DOCS_UNTOLD) for row in changed_words(*told, schema=schema) or (unmoved,)]
    return tuple(rows)


def _readable(value: Any, key: str, reader: Principal | None) -> Any:
    """The docs ``value`` names by ``key``, one or several, that ``reader`` may read."""

    if not value or value is UNREAD:
        return value
    several = isinstance(value, (list, tuple))
    named = value if several else (value,)
    readable = set(readable_records(reader).filter(**{f"{key}__in": named}).values_list(key, flat=True))
    kept = [each for each in named if each in readable]
    return kept if several else next(iter(kept), None)


def _record_preview(spec, held: ApprovalRequest, holds: Mapping[str, Any], reader: Principal | None) -> ChangePreview:
    """Each field the call sends, as the record ``holds`` it and as it would be,
    in the order the command declares them. A field sent blank clears the
    record's (``saves.written``), so it is a value like any other, and one
    not read is shown as sent."""

    fields = capability_fields(spec)
    schema = {**capability_schema(spec), "properties": fields}
    if spec.effect is Effect.DESTRUCTIVE:
        rows = _rows_for(reader, holds, {}, schema)
        return ChangePreview(label="Will be deleted", rows=rows, lines=(), nothing=NOT_READ)
    order = [*(name for name in fields if name in held.payload), *(name for name in held.payload if name not in fields)]
    sent = {name: held.payload[name] for name in order if name not in {*_CONTROL_FIELDS, _SETTINGS}}
    amends = bool(held.target)
    before = {name: holds.get(name, UNREAD) for name in sent} if amends else {}
    return ChangePreview(
        # With no target the sentence says what it wants; these are the values it sends.
        label="Will change" if amends else "Inputs",
        rows=_rows_for(reader, before, sent, schema),
        lines=(),
        amends=amends,
        nothing=NO_CHANGE if amends and sent else "",
        leads=_leads(held, reader, sent, schema) if _made(held) else (),
    )


def _settings(provider: ProviderSpec, spec: Mapping[str, Any]) -> dict[str, Any]:
    """The settings of a record to be made that say what it is: where it leads
    first, and never which connection HQ reaches it through."""

    origin = (provider.origin and read_spec(provider.kind, spec, provider.origin)) or ""
    leads, apart = {origin, *origin.rsplit(":", 1)}, connection_fields(provider.spec_type)
    named = sorted(spec, key=lambda name: str(spec[name]) not in leads)
    return {name: spec[name] for name in named if name not in apart}


def _leads(
    held: ApprovalRequest, reader: Principal | None, sent: Mapping[str, Any], schema: Mapping[str, Any]
) -> tuple[ChangeRow, ...]:
    """The values ``sent`` for a record still to be made that say what it does,
    in the order given: each that is not the schema's own default, the key
    HQ files it under or what its title says (its kind and ``_made``)."""

    spec = capabilities.command_spec(held.capability)
    filed = resource_registry()[spec.subject_resource].identifier if spec.subject_resource else None
    name, fields = _made(held), schema["properties"]
    chosen = {
        field: value
        for field, value in sent.items()
        if field != filed and value != fields.get(field, {}).get("default", UNREAD)
    }
    titled = {name, *name.split(), kind_label(held.resource_kind)}
    return tuple(row for row in _rows_for(reader, {}, chosen, schema) if row.after not in titled)


# The most changes named after their count; more are a wall no line holds.
_NAMED = 3
# The longest a file's moved lines are said whole in a phrase.
_LINES = 160


def change_said(held: ApprovalRequest, reader: Principal | None = None) -> Phrase:
    """What approving ``held`` moves, as ``reader`` may read it (``preview``),
    in the one phrase its notification row says: its one value from and to, or how
    many and then the names of a few (``_NAMED``), so a line cut short never
    hides that there are more; every input of a run, or value of a record still to be made;
    that nothing changes; else when it was asked, for an act its title says
    whole; and then what it does beside that (``ChangePreview.beside``). The
    lines of a file it moves come after its values, which a narrow row cuts
    last, or whose file it is where they are more than a phrase holds."""

    shown = preview(held, reader)
    said = _moves_said(held, shown)
    if shown.lines:
        if len(shown.changes) <= _NAMED:
            said = Phrase(Quoted(", ".join(row.said for row in shown.changes)))
        moved = " ".join(each for each in shown.lines if each[:1] in ("+", "-") and each[:4] not in ("+++ ", "--- "))
        lines = Phrase(Quoted(moved) if len(moved) <= _LINES else shown.label)
        said = say(t"{said} · {lines}") if shown.changes else lines
    return say(t"{said}\N{NO-BREAK SPACE}· {Phrase(shown.beside)}") if shown.beside else said


def _moves_said(held: ApprovalRequest, shown: ChangePreview) -> Phrase:
    if shown.leads:
        return Phrase(Quoted(", ".join(row.said for row in shown.leads)))
    # A record that goes is its title's.
    moves = [row for row in shown.changes if shown.amends or row.change != "removed"]
    if moves:
        if len(moves) == 1:
            return Phrase(Quoted(moves[0].said))
        if len(moves) > _NAMED:
            return Phrase(counted(len(moves), "change"))
        names = Quoted(", ".join(lower_first(row.named) for row in moves))
        return say(t"{len(moves)} changes: {names}")
    if shown.empty and shown.nothing == NO_CHANGE:
        return Phrase(NO_CHANGE)
    return say(t"Requested {when(held.created_at)}")


# Held requests are decided on their audit entry. State stays on ApprovalRequest.


@dataclass(frozen=True, slots=True)
class Asked:
    """What a held request wants done, as the one sentence a person reads it
    by, cut around its target so a page can link it."""

    actor: str
    before: str
    target: str
    after: str
    # Whether it says the whole change (one value moved, a record that goes), never said again.
    whole: bool = False

    def __str__(self) -> str:
        # An agent named after the person it acted for is set off from the verb.
        return f"{self.actor}{',' if ', ' in self.actor else ''} {self.before}{self.target}{self.after}"


# The longest value a sentence says inline; a longer one is left to the table.
_SAID_INLINE = 60


def asked(
    held: ApprovalRequest,
    reader: Principal | None = None,
    *,
    shown: ChangePreview | None = None,
    who: Attribution | None = None,
) -> Asked:
    """The sentence for ``held``: who asked for it, as the audit row that
    holds the ask names them (``Attribution.named``), and what its capability
    says it wants (``CapabilitySpec.wanted``), a switch as the side it sets,
    and a change of one value as that change; it wants it while it waits for
    a decision, and asked for it once decided. ``shown`` is ``reader``'s
    preview of it and ``who`` its asker, each when already read."""

    shown = preview(held, reader) if shown is None else shown
    spec = capabilities.capability_spec(held.capability)
    # A switch is said as the side it sets, never as a value moving.
    moved = _one_move(shown) if spec is not None and spec.target and not switch_field(spec) else None
    said = spec.said if spec is not None else None
    if said is not None:
        # A handler that measures its own subject says the whole of it.
        phrase = said(held)
    elif spec is not None and moved is not None:
        expected = "expected " if spec.subject_resource == DECLARATIONS else ""
        phrase = _move_words(moved, f"the {expected}“{moved.label}” of {TARGET}")
    else:
        phrase = _wanted(spec, held)
    name = _named(held) or ", ".join(_about(held))
    if not held.target:
        phrase = phrase.replace(f" {TARGET}", "").replace(TARGET, "")
        if said is None and name:
            phrase = f"{phrase}: {TARGET}{_on(held)}"
    before, _, after = phrase.partition(TARGET)
    who = who if who is not None else asked_by(ApprovalRequest, (held,)).get(str(held.pk), NOBODY)
    return Asked(
        who.named,
        f"{'wants' if stands(held) == ApprovalState.PENDING else 'asked'} to {before}",
        name if TARGET in phrase else "",
        after,
        whole=said is not None or moved is not None or (spec is not None and spec.effect is Effect.DESTRUCTIVE),
    )


def _named(held: ApprovalRequest) -> str:
    """What a person knows the target by: a record's name, or the name a
    declaration answers for, from what was read when it was asked; its key
    where neither says one. A record still to be made is known as ``_made``
    says, and what is no record of HQ's as its change names it on its machines."""

    if not held.target:
        return _made(held) or (str(held.baseline.get("name") or "") if _hosts(held) else "")
    declared = held.baseline.get("spec")
    if held.resource_kind and isinstance(declared, dict):
        return record_name(held.resource_kind, declared, held.target, leads=False)
    read = held.baseline.get("resource", held.baseline)
    return (item_name(read) if isinstance(read, dict) else "") or held.target


def _made(held: ApprovalRequest) -> str:
    """What the record ``held`` asks to make will be known by: the name its
    kind gives it once made, else the one sent for it. "" for a request that
    makes none, and for a document, whose title may be restricted where
    anyone may read a request's."""

    spec = capabilities.capability_spec(held.capability)
    # What it adds to a machine it is asked on is no record of its own.
    if (
        held.target
        or spec is None
        or spec.subject_resource in (None, "documentation")
        or held.resource_key in _hosts(held)
    ):
        return ""
    compared = held.baseline.get(COMPARED)
    if isinstance(compared, Mapping) and held.resource_kind:
        made = not compared["before"]
        return record_name(held.resource_kind, compared["after"], held.resource_key, leads=False) if made else ""
    return item_name(_sent(held))


def title(held: ApprovalRequest) -> str:
    """What the audit log calls ``held``: its command, and what it acts on as a
    reader knows it: the record it names or would make, after its kind where
    the command acts on any (``_of_kind``), the machines a run is
    bound to (``automation_runs.running``), or what the request holds of its
    subject (``_about``). The key HQ files it under links the record and is
    never its title."""

    command = _command(held)
    what = _of_kind(command, held)
    if (made := _made(held)) or what != command:
        return say(t"{Phrase(what)}: {Quoted(made or _named(held))}")
    name = Quoted(_named(held))
    if name and not held.target:
        return say(t"{Phrase(what)}: {name}{Phrase(_on(held))}")
    return titled(what, name or _hosts(held) or _about(held))


def _hosts(held: ApprovalRequest) -> list[str]:
    """The machines ``held`` is asked on, as read when it was."""

    hosts = held.baseline.get("hosts")
    return hosts if isinstance(hosts, list) else []


def _on(held: ApprovalRequest) -> str:
    return titled("", _hosts(held))


def _command(held: ApprovalRequest) -> str:
    """What ``held`` runs, by name: the playbook a run or the apply of a
    preview is of, else its command's title, or its words for the variant ``held`` is."""

    if held.resource_kind == OPERATION_KIND and held.baseline.get("operation"):
        by = preview_of({"operation_id": held.baseline.get(PREVIEWED)})
        return brings(manifest_of(held.baseline), held.baseline, before=held.created_at, by=by) or held_title(held)
    spec = capabilities.capability_spec(held.capability)
    if spec is not None and (variant := _variant(spec, held)):
        return spec.words(variant)
    return capabilities.capability_title(held.capability)


def _variant(spec: CapabilitySpec, held: ApprovalRequest) -> str:
    """Which of its command's variants ``held`` is: the side it sets a switch
    to, or the one that adds, where what it changes stood nowhere; "" for the command itself."""

    if side := switched(spec, held.payload):
        return side
    compared = held.baseline.get(COMPARED)
    adds = ADD in dict(spec.variants) and isinstance(compared, Mapping) and not compared["before"]
    return ADD if adds else ""


def _of_kind(words: str, held: ApprovalRequest) -> str:
    """``words``, a command's for any "record", saying the kind of the one
    ``held`` is of: "Add an internal DNS record"."""

    if held.resource_kind not in PROVIDERS:
        return words
    provider, record = PROVIDERS[held.resource_kind], managed().noun
    noun = lower_first(provider.label)
    some = noun if provider.label == provider.many else one(noun)
    return words.replace(one(record), some).replace(f"the {record} ", f"the {noun} ")


# The fields that say what a request is about where it neither targets a
# record HQ holds nor makes one.
_ABOUT = ("app", "hostname", "zone", "login", "address", "server")


def _about(held: ApprovalRequest) -> tuple[str, ...]:
    """What ``held`` says it is about, each thing once: as read when it was
    asked, else as sent. A value written and never shown again (a feed's
    address) is never said."""

    lists = (value for value in held.baseline.values() if isinstance(value, list))
    return _names((held.baseline, *(each for listed in lists for each in listed))) or _names((_sent(held),))


def _sent(held: ApprovalRequest) -> dict[str, Any]:
    """Each value ``held`` sends that may be said again."""

    spec = capabilities.capability_spec(held.capability)
    fields = capability_fields(spec) if spec else {}
    return {
        name: held.payload[name]
        for name, field in fields.items()
        if name in held.payload and not field.get("writeOnly")
    }


def _names(reads: Iterable[object]) -> tuple[str, ...]:
    found = (
        next((str(read[field]) for field in _ABOUT if read.get(field)), "") for read in reads if isinstance(read, dict)
    )
    return tuple(dict.fromkeys(filter(None, found)))


def titled(what: str, on: str | Iterable[object]) -> str:
    """What work is and where, the same words while it is asked, runs and
    once it ended: "Write a note on scratch-host"."""

    if isinstance(on, Quoted) and on:
        return say(t"{Phrase(what)} on {on}")
    where = on if isinstance(on, str) else ", ".join(map(str, on))
    return f"{what} on {where}" if where else what


def _wanted(spec, held: ApprovalRequest) -> str:
    if spec is None:
        # A command HQ no longer registers is said by its name, as running it.
        phrase = f"run “{capabilities.capability_title(held.capability)}”"
        return f"{phrase} on {TARGET}" if held.target else phrase
    variant = _variant(spec, held)
    return spec.wanted(variant) if variant else _of_kind(spec.wanted(), held)


def _move_words(row: ChangeRow, what: str) -> str:
    """``row`` as what is asked of ``what``: cleared, set where nothing is
    known to have stood, or changed from one value to the other."""

    if not row.after:
        return f"clear {what}"
    return f"change {what} from {row.before} to {row.after}" if row.before else f"set {what} to {row.after}"


def _one_move(shown: ChangePreview) -> ChangeRow | None:
    """The one value an amendment moves, when it moves one short enough to say."""

    if not shown.amends or len(shown.changes) != 1 or shown.lines:
        return None
    (row,) = shown.changes
    # A value cleared is said without the one it held, however long.
    said = (row.before, row.after) if row.after else ()
    if row.redacted or row.note or any(len(value) > _SAID_INLINE or "\n" in value for value in said):
        return None
    return row


def following(shown: ChangePreview, standing: Standing | None, cancel: PageAction | None = None) -> dict[str, Any]:
    """What a card says of the ``standing`` work an approved request started (``call_work``),
    beside ``shown``: a change that compares says it under each row's Status
    and opens the run as a button; one that only lists what it sends (a run's
    parameters, which have no state of their own) says it once, as its Run
    fact, which opens the run. ``cancel`` stays a button either way, and
    ``work`` is what the card follows while it is live."""

    said = standing if standing is not None and not shown.compares else None
    opened = read_link("open", "Open run", standing.url) if standing and said is None and standing.url else None
    return {"work": standing, "run_fact": said, "run": tuple(action for action in (opened, cancel) if action)}


def settled(shown: ChangePreview, held: ApprovalRequest, standing: Standing | None) -> ChangePreview:
    """``shown`` as each of its rows stands once ``held`` is settled: what
    approving would do while it waits; once approved, how the ``standing``
    work making it stands, or made once that work is done or there is none;
    else how the request ended."""

    if (state := stands(held)) == ApprovalState.PENDING:
        return shown
    if state != ApprovalState.APPROVED:
        standing = decided(held)
    if standing is None or standing.state == DONE:
        return replace(shown, made=True)
    return replace(shown, stands=Phrase(standing.label, standing.tone))


def review(held: ApprovalRequest, principal: Principal) -> dict[str, Any]:
    """What the decision card shows ``principal``: ``tone`` marks one still
    waiting for a decision, ``who`` who asked for it, and ``offer`` the
    decisions it offers them (``approvals.offers``)."""

    work = call_work(held)
    standing = work.standing if work is not None else None
    shown, warnings = marked(settled(preview(held, principal), held, standing), _warnings(held))
    asker, settler = who_did_each(asking(ApprovalRequest, (held,)), asking(ApprovalRequest, (held,), changed="state"))
    who = asker.get(str(held.pk), NOBODY)
    # Whoever settled an approval or a rejection decided it; any other end
    # (lapsed, superseded, withdrawn) nobody decided.
    state = stands(held)
    by_person = state in (ApprovalState.APPROVED, ApprovalState.REJECTED)
    sentence = asked(held, principal, shown=shown, who=who)
    found = ManagedResource.objects.filter(key=held.resource_key).first() if held.resource_kind else None
    cancel = cancel_action(serialize_operation(work.at), principal) if work is not None else None
    # The card opens the page the record lives on, which its own page would redirect to.
    record = replace(entity_link("resource", held.resource_key), url=found.get_absolute_url()) if found else None
    decided_by = settler.get(str(held.pk), NOBODY) if by_person else NOBODY
    shown, label, url = applies_to(shown, _resource_label(held, record, sentence), record.url if record else "")
    entry = {
        "held": held,
        "state": state,
        "who": who,
        "decided_by": decided_by,
        "tone": Tone.ATTENTION if state == ApprovalState.PENDING else "",
        # A settled request offers nothing, and its facts say how it ended.
        "offer": offers(principal, (held,))[held.pk] if state == ApprovalState.PENDING else NO_OFFER,
        "preview": shown,
        "asks": str(sentence),
        "warnings": warnings,
        "ends": ends(held) if state == ApprovalState.PENDING else "",
        "resource_url": url,
        "resource_label": label,
        "merges_as": _merges_as(held, principal) if state == ApprovalState.PENDING else None,
        # Once approved, it follows its work and cancels it while nothing has taken it.
        **following(shown, standing, cancel),
    }
    return entry | {"facts": approval_facts(entry)}


def _merges_as(held: ApprovalRequest, principal: Principal) -> Fact | None:
    """Whom the change ``held`` is merged on GitHub as once ``principal``, a person, approves it."""

    spec = capabilities.capability_spec(held.capability)
    if spec is None or not spec.lands or not is_interactive(principal):
        return None
    repository = carried(held.instance).names.get("repository", "") if held.instance is not None else ""
    if any(kept.repository == repository for kept in records_of(ForgejoRepositoryRecord)):
        return None
    return merger(would_be(principal), label="Merges as")


def approval_facts(entry: Mapping[str, Any]) -> tuple[Fact, ...]:
    """What it does beside the values it moves, who asked and until when it
    waits or how it ended, why, and what it acts on."""

    held, state, ran = entry["held"], entry["state"], entry["run_fact"]
    if state == ApprovalState.PENDING:
        ended = Fact("Expires", held.expires_at)
    elif entry["decided_by"]:
        ended = Fact(f"{state.label} by", dotted(Quoted(entry["decided_by"].words), held.decided_at))
    else:
        # One no sweep has settled yet expired at its expiry, or ended before now.
        ended = Fact(state.label, held.decided_at or min(held.expires_at, timezone.now()))
    return (
        *entry["preview"].facts,
        Fact("Requested by", dotted(Quoted(entry["who"].asker), held.created_at)),
        ended,
        # Said already where a row of what it changes holds it.
        Fact("Reason", Quoted("" if any(row.after == held.reason for row in entry["preview"].rows) else held.reason)),
        Fact("Note", Quoted(held.decision_note)),
        Fact("Cancelled if", entry["ends"]),
        Fact("Target", entry["resource_label"] if entry["resource_url"] else "", url=entry["resource_url"]),
        *((entry["merges_as"],) if entry["merges_as"] else ()),
        Fact("Run", ran and dotted(Cell.toned(ran.label, ran.tone, ran.url), ran.note, ran.stated)),
    )


def applies_to(shown: ChangePreview, label: str, url: str) -> tuple[ChangePreview, str, str]:
    """``shown``, and the record it applies to as its card's fact names it
    (``label`` at ``url``), said once: where a field's value already names
    the record, that value opens it and the fact is left out."""

    if not url or all(row.after != label for row in shown.rows):
        return shown, label, url
    rows = tuple(replace(row, url=url) if row.after == label else row for row in shown.rows)
    return replace(shown, rows=rows), "", ""


def _resource_label(held: ApprovalRequest, record: Any, sentence: Asked) -> str:
    """What the card names the record it applies to: the sentence's own name
    for it, else its name, else (a record filed by its key alone) its kind."""

    # The machine its title says it is asked on is not said again.
    if record is None or held.resource_key in _hosts(held):
        return ""
    if held.resource_kind == OPERATION_KIND:
        return _command(held)
    return sentence.target or (record.label if record.title else kind_label(held.resource_kind))


# The fact a held request's card says what waiting elsewhere would end it under.
ENDS_ON = "Cancelled if"


def ends(held: ApprovalRequest) -> str:
    """What waiting elsewhere would end ``held`` once done, as its handler
    says it (``CapabilitySpec.ends``): "The waiting playbook changes are adopted",
    or "" when nothing waits."""

    spec = capabilities.capability_spec(held.capability)
    said = spec.ends if spec is not None else None
    return capfirst(said(held)) if said is not None else ""


def _warnings(held: ApprovalRequest) -> tuple[str | ToRun, ...]:
    """What the request reaches that a person should weigh, as the handler
    that measured it says (``WARNINGS``)."""

    kept = held.baseline.get(WARNINGS) or ()
    return tuple(ToRun(*each) if isinstance(each, list | tuple) else str(each) for each in kept)


def check_first(warnings: Iterable[str | ToRun]) -> tuple[Notice, ...]:
    """A change's warnings, as the page that asks for it says them before its press."""

    said = [
        cell
        for each in warnings
        for cell in (
            (Cell(each.said), Cell(piece=Piece(Partial.COMMAND, {"text": each.command}, words=each.command)))
            if isinstance(each, ToRun)
            else (Cell(each),)
        )
    ]
    return (Notice("Check first", tuple(said)),) if said else ()


def marked[W: (str, str | ToRun)](shown: ChangePreview, warnings: tuple[W, ...]) -> tuple[ChangePreview, tuple[W, ...]]:
    """``shown`` with each changed record a warning names, as a handler that
    measures a catalog writes them ("Empty a cache gains ..."), marked as
    widening, and the warnings no record carries. A record's own row already
    says what moved, so its warning is not said again."""

    changed = sorted((group.label for group in shown.groups if group.changed), key=len, reverse=True)
    carried: set[str] = set()
    rest = []
    for warning in warnings:
        named = next((label for label in changed if str(warning).startswith(f"{label} ")), None)
        if named is None:
            rest.append(warning)
        else:
            carried.add(named)
    groups = tuple(replace(group, widens=True) if group.label in carried else group for group in shown.groups)
    return replace(shown, groups=groups), tuple(rest)


class ChangeKind(NamedTuple):
    made: str
    held: str
    tone: Tone


# What a row's kind of change is called: as a change made says it, and as one
# held for approval says what it will do. Its tone: what comes is good news,
# what moves asks attention, what goes is serious. A record that comes or goes
# whole with no summary of its own says the same on its row.
CHANGE_KINDS = {
    "added": ChangeKind("New", "Will add", Tone.GOOD),
    "changed": ChangeKind("Changed", "Will change", Tone.ATTENTION),
    "removed": ChangeKind("Removed", "Will remove", Tone.SERIOUS),
    "cleared": ChangeKind("Cleared", "Will clear", Tone.SERIOUS),
    "sent": ChangeKind("Set", "Will set", Tone.ATTENTION),
}


def change_words(kind: str, preview: ChangePreview | None) -> str:
    """What ``kind`` is called in ``preview``: what it did once made, else
    what approving it would do, as a table of no preview is held too."""

    said = CHANGE_KINDS[kind]
    return said.made if preview is not None and preview.made else said.held


def change_cell(kind: str, preview: ChangePreview | None = None) -> Cell:
    """A row's kind of change as its Status column's state, the missing mark
    for a row that stays: how the row stands once its request is settled and
    the change not made (``ChangePreview.stands``), else its kind's words."""

    if kind not in CHANGE_KINDS:
        return Cell()
    if preview is not None and preview.stands is not None:
        return Cell.toned(preview.stands, preview.stands.tone)
    return Cell.toned(change_words(kind, preview), CHANGE_KINDS[kind].tone)
