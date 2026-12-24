"""What an audit row says in words: what it is about, its message from the
fields it changed, and its title from the operation it was written in.

A row stores what moved as data (``metadata.changes``) and its operation by
name (``metadata.operation``). The same words are derived from those when the
row is written and when an older row is read, so every row reads the same way.
A reader that shows a row reads its words here, never its stored text, so a
row whose words its reader may not be told (``audit_specs.told``) tells none,
and one an extension wrote tells a demo what was done and to what kind of thing.
"""

from typing import Any

from django.core.exceptions import ValidationError
from django.utils.text import Truncator

from hq.platform.application.labels import short_digests
from hq.platform.application.payload_words import ChangeRow, Entry, path_words, value_words
from hq.platform.application.ui import counted
lazy from hq.domains.control_plane.bridge_actions import ACTIONS
lazy from hq.domains.reports.services import EXPORT
lazy from hq.platform.application import capabilities
lazy from hq.platform.application.agent_access import DECLARE
lazy from hq.platform.application.approvals import LAPSE, REQUEST
lazy from hq.platform.application.automation_sources import PREVIEW_HEAD, SCAN
lazy from hq.platform.application.demo import showing_demo
lazy from hq.platform.application.doors import Attribution
lazy from hq.platform.application.outbound_work import job_names
lazy from hq.platform.application.plugins import installed_plugin_apps
lazy from hq.platform.application.references import Kind, Reference
lazy from hq.platform.application.release_snapshots import TAKE
lazy from hq.platform.application.security import MCP_OPERATION

lazy from .audit import audited_labels, audited_subjects, derived_fields, subject_of
lazy from .models import AuditLog

# What a value whose words never reach the log is stored as.
REDACTED = "«redacted»"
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
    return _rows({field: change for field, change in changes.items() if field not in derived})


def _rows(changes: dict[str, Any]) -> tuple[ChangeRow, ...]:
    rows: list[ChangeRow] = []
    for field, change in changes.items():
        named = path_words((str(field),))
        if isinstance(change, dict):
            rows.extend(
                _row(path_words((str(field), Entry(0, inner))) if inner else named, pair)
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
    """What a row's ``changes`` moved, in one short line: "State: queued to claimed"."""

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
    return title_of(operation if isinstance(operation, str) else "") or ""


def withheld(row: AuditLog) -> bool:
    """Whether ``row``'s words name a doc its reader may not, as the read that
    fetched it for that reader marked it (``audit_specs.told``)."""

    return bool(vars(row).get("withheld"))


def masked(row: AuditLog) -> bool:
    """Whether a demo is reading ``row`` and an extension wrote it. The row
    keeps the words its record had, which no stand-in is made of, and only the
    extension knows which of them its pages mask, so a demo is told none."""

    if not showing_demo():
        return False
    packages = {name.partition(".")[0] for name in installed_plugin_apps()}
    return any(
        label == row.object_type and model.__module__.partition(".")[0] in packages
        for model, label in audited_labels().items()
    )


def called(row: AuditLog) -> str:
    """What a person called the thing ``row`` is about, that it is a doc this
    reader is not told the name of, or its kind to a demo (``masked``)."""

    if withheld(row):
        return NAME_WITHHELD
    return row.type_label if masked(row) else row.object_repr


def changed_in(row: AuditLog) -> tuple[ChangeRow, ...]:
    """What ``row`` changed as its reader may be told it (``change_rows``):
    each field without its values to a demo (``masked``)."""

    changes = row.metadata.get("changes") if isinstance(row.metadata, dict) else None
    if not masked(row):
        return change_rows(row.object_type, changes)
    # By its field alone, since an entry within one may be named by its value.
    return change_rows(row.object_type, {field: [REDACTED, REDACTED] for field in changes or ()})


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
    where the stored message is a list of changes that holds some."""

    if withheld(row):
        return ""
    if masked(row):
        return _said(changed_in(row))
    changes = row.metadata.get("changes") if isinstance(row.metadata, dict) else None
    if not isinstance(changes, dict):
        return row.message
    said = row.message
    if said and derived_fields(row.object_type) & changes.keys():
        # A list of changes opens with the first one's name.
        said = "" if any(said.startswith(each.named) for each in _rows(changes)[:1]) else said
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
