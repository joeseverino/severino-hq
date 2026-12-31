"""The connections page's tables."""

from collections.abc import Iterable
from dataclasses import replace
from operator import attrgetter
from typing import Any

from django.template import Context

from hq.domains.control_plane.names import normalized_hostname
from hq.platform.application.asks import read_ask
from hq.platform.application.connections.contracts import kept
from hq.platform.application.connections.lifecycle import Lifecycle
from hq.platform.application.connections.setup import ProviderSetup, documentation
from hq.platform.application.display_words import Code, Quoted
from hq.platform.application.entity_links import connection_anchor, declared_link, entity_link
from hq.platform.application.freshness import reading_age
from hq.platform.application.labels import Listed
from hq.platform.application.moments import when
from hq.platform.application.pages import PageAction, offered_now
from hq.platform.application.pieces import Partial
from hq.platform.application.routes import reverse
from hq.platform.application.tables import Below, Cell, DataTable, Field, Group, Piece, Row
from hq.platform.application.ui import counted
from hq.platform.application.workflow_contracts import ActionLink
from hq.platform.core.templatetags.value_tags import is_this_page


def _value(field: Any) -> Cell:
    """What goes in a field: its value, else the secret, else the reader's own."""

    if field.value:
        return Cell(Code(field.value), readout=True)
    return Cell("the secret" if field.secret else "yours", muted=True)


FIELD_COLUMNS = (
    Field("Field", kind="identifier", value=lambda field: Cell(Code(field.name), readout=True)),
    Field("Value", kind="identifier", drop=2, value=_value),
    Field("Description", css="optional-col", drop=1, value=lambda field: Cell(field.note, muted=True)),
)


def setup_fields(setup: ProviderSetup) -> DataTable:
    """A provider's 1Password item fields."""

    return DataTable.of(f"{setup.label} fields", FIELD_COLUMNS, setup.fields)


SETTING_COLUMNS = (
    Field("Setting", kind="identifier", value=lambda setting: Cell(Code(setting.name), readout=True)),
    Field("Description", value=lambda setting: Cell(setting.note, muted=True)),
)


def setup_settings(setup: ProviderSetup) -> DataTable:
    """What a provider's connection command takes and asks for."""

    return DataTable.of(f"{setup.label} settings", SETTING_COLUMNS, setup.settings)


def connections_table(found: Any, request: Any) -> DataTable:
    """Every connection HQ has, a group for each part of HQ that uses some
    (``connections.purposes``), each part's heading only where there are
    two, so every part shares one set of columns."""

    purposes = tuple(found.purposes)
    return DataTable(
        "Connections",
        CONNECTION_COLUMNS,
        groups=tuple(
            Group(
                purpose if len(purposes) > 1 else "", tuple(_connection_row(row, request) for row in rows), counted=True
            )
            for purpose, rows in purposes
        ),
    )


CONNECTION_COLUMNS = (
    Field("Connection", kind="identifier"),
    Field("Reads", drop=3),
    Field("Reaches", css="optional-col", drop=1),
    Field("Status", kind="status", css="key-col"),
)


def _connection_row(row: Any, request: Any) -> Row:
    connection = row.connection
    # A way only to this page is its own state, and one its reader may not open is left out.
    actions = tuple(
        action
        for link in (*filter(None, (connection.recommended_action,)), *connection.row_actions)
        for action in (_action(link, row),)
        if (action.method == "post" or not is_this_page(Context({"request": request}), action.url))
        and offered_now(action.url)
    )
    return Row(
        (
            replace(_name(row), below=_name_below(row)),
            Cell(
                parts=Listed(
                    *_pieces(row, Partial.CONNECTION_READ, "read", row.reads, attrgetter("label"), attrgetter("opens"))
                ),
                fit=True,
                below=(
                    (
                        Below(
                            "Changes",
                            _pieces(row, Partial.CONNECTION_ABILITY, "state", row.changes, attrgetter("ability.label")),
                        ),
                    )
                    if row.changes
                    else ()
                ),
            ),
            _reaches(connection.instance),
            _state(row),
        ),
        actions=actions,
        asks=(read_ask(read.label, read.url, title=read.reason, compact=True),) if (read := row.read_now) else (),
        id=connection_anchor(str(connection.instance.label or "")),
    )


def _action(link: ActionLink, row: Any) -> PageAction:
    """``link`` as a control, the way to the connection's links saying how many it leads to."""

    action = PageAction.of(link)
    return replace(action, label=counted(row.links, "link")) if link.name == "relationships" else action


def _name(row: Any) -> Cell:
    """The connection, its endpoint, and the one thing under them a person
    needs first: a refusal, else its token running out, else how HQ reaches it."""

    instance = row.connection.instance
    endpoint = Cell(Code(instance.endpoint), readout=True) if instance.endpoint else Cell()
    return replace(
        Cell.of(entity_link("connection", instance.label)), lines=(endpoint, _asks(row) or _reached(row.reach))
    )


def _asks(row: Any) -> Cell | None:
    """What asks for attention of its credential: the refusal of it, else that it runs out soon."""

    if row.sight is not None and row.sight.credential_refusal:
        return Cell.toned(row.sight.credential_refusal, Lifecycle.REVOKED.tone)
    if row.fix and row.fix.expiring and not row.fix.refused:
        return Cell.toned(row.fix.expiry, "attention")
    return None


def _reached(reach: Any) -> Cell:
    """How HQ reaches it, on one quiet line."""

    if reach is None or not reach.summary:
        return Cell()
    after = "," if reach.relay else ""
    said = (
        (Cell(f"{reach.label} {reach.machine_word}"), replace(Cell.of(reach.machine), after=after))
        if reach.machine
        else (Cell(reach.label, after=after),)
    )
    relay = Cell(reach.relay) if reach.relay else None
    return Cell(muted=True, shows="narrow-more", parts=Listed(*said, relay, join="spaced"))


def _provider(row: Any) -> Cell:
    """Where its provider keeps its secrets, and the provider's documentation and page."""

    instance, spec = row.connection.instance, row.group.spec
    return Cell(
        parts=Listed(
            Cell("No key needed" if instance.keyless else f"Secrets {kept(instance.secret_store)}"),
            Cell("Docs", url) if (url := documentation(spec)) else None,
            Cell("Manage", reverse(spec.management_route)) if spec.management_route else None,
        )
    )


def _name_below(row: Any) -> tuple[Below, ...]:
    """Its provider, the facts it states, and how it is reached where what asks
    for attention stands in its place; then what its provider said refusing the
    credential, what else it would see, the steps of its fix, and the one that
    lets HQ change things through it."""

    reach, said = row.reach, row.sight.credential_refusal_detail if row.sight else ""
    # A controller that is the machine the reach names is said once.
    machine = normalized_hostname(reach.machine.label) if reach is not None and reach.machine else None
    return (
        Below(row.group.spec.label, (_provider(row),)),
        *((Below("Reached", (replace(_reached(reach), muted=False, shows=""),)),) if reach and _asks(row) else ()),
        *(
            Below(fact.label, (Cell(fact.value),))
            for fact in row.connection.instance.facts
            if not (fact.label == "Controller" and normalized_hostname(fact.value) == machine)
        ),
        *((Below("Error", (Cell(Quoted(said)),)),) if said else ()),
        *((Below("Also has access to", tuple(Cell(line) for line in row.more_scope)),) if row.more_scope else ()),
        *(
            (Below("To fix", (Cell(piece=Piece(Partial.CREDENTIAL_FIX, {"fix": row.fix}, row.fix.words)),)),)
            if row.fix and row.fix.words
            else ()
        ),
        *(
            (Below("Read-only", (Cell(piece=Piece(Partial.OPERATOR_STEPS, {"steps": (step,)}, step.label)),)),)
            if (step := row.allow_changes)
            else ()
        ),
    )


def _pieces(
    row: Any, partial: Partial, key: str, items: Iterable[Any], label: Any, more: Any = lambda _item: False
) -> tuple[Cell, ...]:
    """Each of a connection's items (what it reads, what it lets HQ change) drawn as its part,
    ``more`` saying which hold words for the row's open line."""

    return tuple(
        Cell(piece=Piece(partial, {key: item, "connection": row.connection}, label(item), more=more(item)))
        for item in items
    )


def _reaches(instance: Any) -> Cell:
    """The targets it reaches and the dependencies it names, every name a part of its own."""

    links = (*instance.targets, *instance.dependencies)
    return Cell(parts=Listed(*(Cell.of(declared_link(link.label, link.url)) for link in links)), fit=True)


def _state(row: Any) -> Cell:
    """Its state in one word, and at most one plain line under it: since when,
    what is missing, or what happens next, then its open problems."""

    connection = row.connection
    instance = connection.instance
    line = None
    below: tuple[Below, ...] = ()
    if row.read_requested_at:
        line = Cell(f"Refresh requested {when(row.read_requested_at)}", muted=True, shows="narrow-more")
    elif (said := connection.state_line) and (name := connection.quiet_name):
        below = (Below(name, (Cell(said),)),)
    elif said:
        line = replace(
            Cell.toned(said, "serious", connection.state_url) if connection.says_fault else Cell(said),
            muted=True,
            shows="narrow-more",
        )
    # A connection nothing has tested was never checked or read, whenever it was reported.
    elif not instance.observed_at or connection.lifecycle is Lifecycle.UNPROBED:
        pass
    elif row.changes_only:
        line = Cell(f"Checked {when(instance.observed_at)}", muted=True, shows="narrow-more")
    elif not (row.sight and row.sight.sights):
        line = Cell(piece=reading_age(at=instance.observed_at), muted=True, shows="narrow-more")
    problems = (Cell.toned(counted(row.problems, "problem"), "attention", row.problems_url),) if row.problems else ()
    state = Cell.toned(row.state_label, row.lifecycle.tone, dot=True)
    return replace(state, lines=(*((line,) if line else ()), *problems), below=below)
