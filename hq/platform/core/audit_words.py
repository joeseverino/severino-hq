"""What an audit row says in words: what it is about, its message from the
fields it changed, and its title from the operation it was written in.

A row stores what moved as data (``metadata.changes``) and its operation by
name (``metadata.operation``). The same words are derived from those when the
row is written and when an older row is read, so every row reads the same way.
A reader that shows a row reads its words here, never its stored text, so a
row whose words its reader may not be told (``audit_specs.told``) tells none,
and one about a record that holds a private field (``private_fields``) tells a
demo what was done, to what kind of thing, and none of that field's values.
"""

from collections.abc import Mapping
from typing import Any

from django.core.exceptions import ValidationError
from django.utils.text import Truncator

from hq.platform.application.labels import short_digests
from hq.platform.application.payload_words import ChangeRow, Entry, path_words, value_words
from hq.platform.application.ui import counted
lazy from hq.domains.control_plane.bridge_actions import ACTIONS
lazy from hq.domains.control_plane.models import CapabilityRule
lazy from hq.domains.control_plane.provider_adapters.pocket_id import API_RECORD
lazy from hq.domains.reports.services import EXPORT
lazy from hq.platform.application import capabilities
lazy from hq.platform.application.agent_access import DECLARE
lazy from hq.platform.application.approvals import (
    AUDIT_LABEL as APPROVAL_AUDIT_LABEL,
    LAPSE,
    REQUEST,
    private_requests,
)
lazy from hq.platform.application.automation_heads import PREVIEW_HEAD
lazy from hq.platform.application.automation_sources import SCAN
lazy from hq.platform.application.doors import Attribution, by_name
lazy from hq.platform.application.entity_links import entity_link
lazy from hq.platform.application.outbound_work import job_names
lazy from hq.platform.application.references import Kind, Reference
lazy from hq.platform.application.release_snapshots import TAKE
lazy from hq.platform.application.security import MCP_OPERATION, is_agent
lazy from hq.platform.core.demo_mode import showing_demo

lazy from .audit import (
    audited_labels,
    audited_subjects,
    derived_fields,
    field_titles,
    private_fields,
    subject_of,
)
lazy from .models import AgentDevice, AgentIdentity, AuditLog

# What a value whose words never reach the log is stored as.
REDACTED = "«redacted»"
# The change of a field whose values its reader is not told.
HIDDEN = [REDACTED, REDACTED]
# A message is one short line: past this many fields it counts the rest.
FIELDS_SAID = 3
MESSAGE_CHARS = 160
# What a row about a doc calls it to a reader who may not name it.
NAME_WITHHELD = "Doc, name withheld"


def change_rows(object_type: str, changes: Any) -> tuple[ChangeRow, ...]:
    """Each field a row about an ``object_type`` changed, named and valued in
    words, HQ's own fields left out (``audit.derived_fields``).

    A plain field is stored as its pair of values; a record or list as the
    values in it that moved, each already in words, by where it is. A field
    whose values never reach the log says only that it changed, as blank
    ``before`` and ``after`` with ``redacted`` set.
    """

    if not isinstance(changes, dict):
        return ()
    derived = derived_fields(object_type)
    titles = field_titles(object_type)
    return _rows({field: change for field, change in changes.items() if field not in derived}, titles)


def _rows(changes: dict[str, Any], titles: Mapping[str, str]) -> tuple[ChangeRow, ...]:
    rows: list[ChangeRow] = []
    for field, change in changes.items():
        named = titles.get(field) or path_words((str(field),))
        if isinstance(change, dict):
            rows.extend(
                _row(path_words((Entry(0, inner),)) if inner else named, pair)
                for inner, pair in change.items()
                if isinstance(pair, list) and len(pair) == 2
            )
        elif isinstance(change, list) and len(change) == 2:
            rows.append(_row(named, change))
    return tuple(rows)


def _row(field: str, pair: list[Any]) -> ChangeRow:
    # The log keeps an image's digest whole; a row says its short form.
    before, after = (short_digests(value_words(value)) for value in pair)
    if REDACTED in (before, after):
        return ChangeRow(label=field, before="", after="", change="changed", redacted=True)
    change = "added" if not before else "cleared" if not after else "changed"
    return ChangeRow(label=field, before=before, after=after, change=change)


def changes_said(object_type: str, changes: Any) -> str:
    """What a row's ``changes`` moved, in one short line: "State: claimed, was queued"."""

    return _said(change_rows(object_type, changes))


def _said(rows: tuple[ChangeRow, ...]) -> str:
    said = [row.said for row in rows[:FIELDS_SAID]]
    if len(rows) > FIELDS_SAID:
        said.append(counted(len(rows) - FIELDS_SAID, "more field", "more fields"))
    return Truncator("; ".join(said)).chars(MESSAGE_CHARS)


def _titled() -> dict[str, str]:
    """The operations HQ binds that no capability, job or controller action
    declares, each titled where it is bound."""

    return {
        operation: operation.words
        for operation in (REQUEST, LAPSE, MCP_OPERATION, EXPORT, SCAN, PREVIEW_HEAD, TAKE, DECLARE)
    }


# A controller's call runs as ``bridge.<action>``, and one the bridge turned
# away as ``bridge.<action>.refused``, as the bridge binds them.
BRIDGE = "bridge."
REFUSED = ".refused"
REFUSED_TITLE = "HQ turned away a controller's call"
# An agent's call that was refused, which bound no operation but its door's.
CALL_REFUSED = "HQ refused an agent's call"


def title_of(operation: str) -> str | None:
    """What a person calls the operation named ``operation``, in the words of
    whatever declared it, or None when nothing did: a capability's title, a
    job's label, a controller action's title, or the title bound beside its
    name.

    The one place an operation's name becomes its title, so a name nothing
    declares is never shown as its code dressed up as words.
    """

    if not operation:
        return None
    spec = capabilities.capability_spec(operation)
    if spec is not None:
        return spec.title
    if title := job_names().get(operation) or _titled().get(operation):
        return title
    if operation.startswith(BRIDGE):
        action = operation.removeprefix(BRIDGE)
        refused = action.endswith(REFUSED)
        name = action.removesuffix(REFUSED)
        for declared in ACTIONS:
            if declared.name == name:
                return REFUSED_TITLE if refused else declared.title
    return None


def operation_title(row: AuditLog) -> str:
    """The title of the operation a stored row names (``title_of``), never its
    stored text, which on older rows is a code or a state; "" for none."""

    metadata = row.metadata if isinstance(row.metadata, dict) else {}
    operation = metadata.get("operation")
    if operation == MCP_OPERATION and row.action == AuditLog.Action.DENIED:
        return CALL_REFUSED
    return title_of(operation if isinstance(operation, str) else "") or ""


def withheld(row: AuditLog) -> bool:
    """Whether ``row``'s words name a doc its reader may not, as the read that
    fetched it for that reader marked it (``audit_specs.told``)."""

    return bool(vars(row).get("withheld"))


def masked(row: AuditLog) -> bool:
    """Whether a demo is reading ``row`` and its record holds a private field,
    as a request held for one does: the name and the message it stored may
    hold that field's value."""

    if not showing_demo():
        return False
    return bool(private_fields(row.object_type)) or (
        row.object_type == APPROVAL_AUDIT_LABEL and row.object_id in private_requests()
    )


def called(row: AuditLog) -> str:
    """What a person called the thing ``row`` is about, that it is a doc this
    reader is not told the name of, or its kind to a demo (``masked``)."""

    if withheld(row):
        return NAME_WITHHELD
    return row.type_label if masked(row) else _agents_named(row, row.object_repr)


def _agents_named(row: AuditLog, text: str, *clients: str) -> str:
    """``text`` of ``row`` with ``clients``, and the agent and device its record is of, by name (``by_name``)."""

    labels, called = audited_labels(), row.object_repr
    first, last = called.partition(" ")[0], called.rpartition(" ")[2]
    device = bool(last) and row.object_type == labels[AgentDevice]
    if device or row.object_type == labels[AgentIdentity]:
        clients += (first,)
    elif row.object_type == labels[CapabilityRule]:
        clients += (last,)
    elif isinstance(row.metadata, dict) and row.metadata.get("subject") == API_RECORD:
        # Each grant of HQ's API is filed under its client's id. The metadata is
        # read, since every row that is named holds it (``AuditLog.subject``).
        clients += (*text.split(),)
    said = by_name(text, *clients)
    return said.replace(last, entity_link(Kind.DEVICE, last).label) if device else said


def changed_in(row: AuditLog) -> tuple[ChangeRow, ...]:
    """What ``row`` changed as its reader may be told it (``change_rows``):
    a private field without its values to a demo."""

    changes = row.metadata.get("changes") if isinstance(row.metadata, dict) else None
    if masked(row) and changes:
        # A held request's changes are its call's, whose fields are another record's.
        hidden = (private_fields(row.object_type) or changes.keys()) & changes.keys()
        changes = {**changes, **dict.fromkeys(hidden, HIDDEN)}
    return change_rows(row.object_type, changes)


def titled(row: AuditLog) -> str:
    """What was done and what it was done to, never by its raw identifier:
    "Updated Example Hosting"; for a row about nothing, what it says."""

    done, subject = row.get_action_display(), called(row) or row.type_label
    return f"{done} {subject}" if subject else _first_line(row) or done


def summary_of(row: AuditLog) -> str:
    """What happened, in a line: the message, else what was done to what."""

    return _first_line(row) or titled(row)


def _first_line(row: AuditLog) -> str:
    return next(iter(message_of(row).strip().splitlines()), "")[:120]


def message_of(row: AuditLog) -> str:
    """What a stored row says happened, whenever it was written: the message it
    stored, else what its changes moved, said again without HQ's own fields
    where the stored message is a list of changes that holds some; an agent
    in it by its name (``by_name``)."""

    if withheld(row):
        return ""
    if masked(row):
        return _said(changed_in(row))
    metadata = row.metadata if isinstance(row.metadata, dict) else {}
    # The agent that acted, whose id may be any word: told by its door, so no row reads who its person is.
    agent = str(metadata.get("actor") or "") if is_agent(str(metadata.get("interface") or "")) else ""
    said = _agents_named(row, row.message, agent)
    changes = metadata.get("changes")
    if not isinstance(changes, dict):
        return said
    if said and derived_fields(row.object_type) & changes.keys():
        # A list of changes opens with the first one's name, as rows that hold HQ's own fields stored it.
        said = "" if any(said.startswith(each.named) for each in _rows(changes, {})[:1]) else said
    return said or changes_said(row.object_type, changes)


def subject_reference(stored: str) -> Reference:
    """The thing a row's stored ``subject`` names, as ``subject_of`` stored it."""

    return Reference.parse(stored) or Reference(Kind.RESOURCE, stored)


def subject_key(event: AuditLog) -> str:
    """The key of the record ``event`` is about: the one it stored, else, for a
    row written before rows named one, its object's while that object exists."""

    if event.subject or not event.object_id:
        return event.subject
    labels = audited_labels()
    for model in audited_subjects():
        if labels[model] == event.object_type:
            try:
                return subject_of(model._default_manager.filter(pk=event.object_id).first()) or ""
            except ValueError, ValidationError:  # an id its model's key cannot hold
                return ""
    return ""


def who(event: AuditLog) -> Attribution:
    """Who did ``event``, through which door or agent, and who approved it."""

    metadata = event.metadata or {}
    return Attribution(
        event.actor_label,
        # The metadata ``interface`` is generated from, so a row not yet saved says it too.
        str(metadata.get("interface") or ""),
        through=str(metadata.get("actor") or ""),
        approved_by=str(metadata.get("approved_by") or ""),
        approval=str(metadata.get("approval") or ""),
    )
