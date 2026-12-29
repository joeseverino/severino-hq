"""What a test arranges most: a person, signed in or not, a declared resource,
a provider connection, the principals a use case is called as, a template
drawn and the widths a table's columns leave at, each made one way here."""

from collections import Counter
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import replace
from datetime import datetime, timedelta
from typing import Any
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.db import transaction
from django.db.migrations.loader import MigrationLoader
from django.db.migrations.migration import Migration
from django.db.migrations.operations.base import Operation
from django.template import Context, Engine
from django.test import Client, TestCase, override_settings
from django.utils import timezone

from hq.domains.control_plane.connection_kinds import CONNECTION_CREDENTIALS
from hq.domains.control_plane.models import (
    InboundSource,
    ManagedResource,
    OperationLease,
    OperationState,
    ProviderConnection,
)
from hq.platform.application import automation_adoption, readings, roles, switched_on
from hq.platform.application.derivation_testing import Clock, frozen
from hq.platform.application.inbound_events import CHANNEL_EVERY, channel
from hq.platform.application.markup_testing import elements
from hq.platform.application.role_choices import Role
from hq.platform.application.security import Capability, Principal
from hq.platform.application.tables import Cell, DataTable, Field, Row

from .example_estate.automation import numbered
from .isolation_testing import forget_this_process
from .test_runner import no_default_role

__all__ = (
    "AGENT",
    "MANAGER",
    "MCP_READER",
    "NOBODY",
    "OPERATOR",
    "READER",
    "SignedInTestCase",
    "channel_heard",
    "connection",
    "declare",
    "leaving",
    "managing_everything",
    "one_example",
    "operator",
    "person",
    "render",
    "run_ended",
    "thrown_away",
)

# A reader, a manager of infrastructure, everything and nothing, as a test calls
# a use case; and the agents an MCP test calls as.
READER = Principal("reader", "test", frozenset({Capability.READ}))
MANAGER = Principal("operator", "test", frozenset({Capability.READ, Capability.MANAGE_INFRASTRUCTURE}))
OPERATOR = Principal("operator", "test", frozenset(Capability))
NOBODY = Principal("nobody", "test", frozenset())
MCP_READER = Principal("example-reader", "mcp", frozenset({Capability.READ}))
AGENT = Principal("example-agent", "mcp", frozenset({Capability.READ, Capability.MANAGE_INFRASTRUCTURE}))


# A test's identity provider's groups, each to the role HQ's settings give it.
# A test whose tokens name a person holds the setting to them (``GROUPS_GIVE_ROLES``).
ROLE_GROUPS = {"example-operators": Role.OPERATOR, "example-viewers": Role.VIEWER}
GROUPS_GIVE_ROLES = override_settings(SEVERINO_OIDC_ROLE_GROUPS=ROLE_GROUPS)


def resolving(role: str = Role.OPERATOR) -> dict[str, Any]:
    """The claims of a person's token that resolve ``role`` (none for ""), as the provider reads them now."""

    return {
        "groups": [group for group, given in ROLE_GROUPS.items() if given == role],
        "iat": int(timezone.now().timestamp()),
    }


def operator(client: Client | None = None, /, username: str = "operator", **fields: Any) -> Any:
    """An account holding the operator role, signed in to ``client`` when one is given."""

    user = get_user_model().objects.create_user(username, **fields)
    roles.give_operator(user)
    return _signed_in(client, user)


def person(client: Client | None = None, /, username: str = "person", **fields: Any) -> Any:
    """An account holding no role, signed in to ``client`` when one is given."""

    with no_default_role():
        user = get_user_model().objects.create_user(username, **fields)
    return _signed_in(client, user)


def _signed_in(client: Client | None, user: Any) -> Any:
    if client is not None:
        client.force_login(user)
    return user


def declare(key: str, kind: str, spec: dict[str, Any] | None = None, /, **fields: Any) -> ManagedResource:
    """A resource HQ declares, with ``fields`` for any other column a test is about."""

    return ManagedResource.objects.create(key=key, kind=kind, spec=spec or {}, **fields)


def connection(
    provider: str, connection_ref: str = "", /, *, controller_id: str = "example-controller", **fields: Any
) -> ProviderConnection:
    """A connection of ``provider`` the example controller reported now, with
    ``fields`` for any other column a test is about."""

    found, _ = ProviderConnection.objects.update_or_create(
        connection_ref=connection_ref or f"example-{provider}",
        controller_id=controller_id,
        defaults={"provider": provider, "observed_at": timezone.now(), **fields},
    )
    return found


def managing_everything(*refs: tuple[str, str]) -> None:
    """A managing connection per provider, plus each named ``(provider, ref)``."""

    for provider in CONNECTION_CREDENTIALS:
        connection(provider, manages=True)
    for provider, ref in refs:
        connection(provider, ref, manages=True)


def channel_heard(source: InboundSource = InboundSource.WORKER, *, silent: bool = False) -> None:
    """``source``'s event channel last heard a moment ago, so its events keep
    current what they cover; or, ``silent``, long enough ago that they keep
    nothing and a page opened asks for it again."""

    observed_at = timezone.now() - (3 * CHANNEL_EVERY if silent else timedelta(0))
    readings.record(readings.heartbeat(channel(source)), {}, observed_at=observed_at)


def claimed(worker: str = "example-controller", *, until: datetime | None = None) -> dict[str, Any]:
    """The members of an operation ``worker`` claimed now, its lease held for five minutes or ``until`` then."""

    now = timezone.now()
    lease = OperationLease.objects.create(expires_at=until or now + timedelta(minutes=5))
    return {"state": OperationState.CLAIMED, "claimed_by": worker, "claimed_at": now, "lease": lease}


def run_ended(operation_id: str, worker: str, *, events: Any = (), ending: str = "succeeded", **report: Any) -> None:
    """A claimed run's worker saying its tasks, as its renewals do, then how it
    ended (``ControllerReport``), as ``ending`` with the ``RunOutcome`` fields given."""

    from hq.domains.control_plane.models import OperationRequest
    from hq.platform.application.controller import ControllerReport, renew_operation, report_operation
    from hq.platform.application.run_outcome import Ending, ended_as

    if events:
        renew_operation(str(operation_id), controller_id=worker, events=list(events))
    generation = OperationRequest.objects.get(pk=operation_id).input["generation"]
    said = {field: report.pop(field) for field in ("task", "host", "message") if field in report}
    outcome = ended_as(Ending(ending), **said)
    report_operation(
        str(operation_id),
        ControllerReport(success=ending == Ending.SUCCEEDED, observed_generation=generation, outcome=outcome, **report),
        controller_id=worker,
    )


@contextmanager
def thrown_away(*, keep: bool = False) -> Iterator[None]:
    """A transaction whose writes are undone when it ends (unless ``keep``), for
    what a test arranges and draws. It is marked as Django marks a TestCase's
    own, so the code it runs reads as holding the write lock only in a
    transaction of its own (``outbound``)."""

    enabled = switched_on.held()
    block = transaction.atomic()
    block._from_testcase = True  # type: ignore[attr-defined]  # Django sets it, the stub leaves it out
    with block:
        yield
        transaction.set_rollback(not keep)
    # This process may have read a catalog of playbooks, or a choice of sections, the rollback undid.
    automation_adoption.catch_up()
    if not keep:
        switched_on.hold(enabled)


@contextmanager
def one_example() -> Iterator[tuple[Clock, Counter[str]]]:
    """One example of a state machine, begun as a new process on what its test
    arranged and undone whole when it ends: the clock it holds, and how many
    ids it has drawn, each as the example before drew it, so the same steps
    reach the same records. A machine enters it once nothing can fail its
    ``__init__``, since Hypothesis tears down only a machine it has."""

    with frozen() as clock, numbered() as drawn:
        forget_this_process()
        automation_adoption.catch_up()
        # A transaction of HQ's own, as a caller of what locks a row opens one.
        with transaction.atomic():
            yield clock, drawn
            transaction.set_rollback(True)
        # This process may have read a catalog of playbooks the rollback undid.
        automation_adoption.catch_up()


@contextmanager
def shipping(app: str, *operations: Operation, replaces: tuple[str, ...] = ()) -> Iterator[tuple[str, str]]:
    """This release with one more migration of ``app``, by its key: one no database has applied."""

    key = (app, "9999_example")
    load_disk = MigrationLoader.load_disk

    def with_one_more(loader: MigrationLoader) -> None:
        load_disk(loader)
        latest = max(name for label, name in loader.disk_migrations if label == app)
        migration = Migration(key[1], app)
        migration.dependencies, migration.operations = [(app, latest)], list(operations)
        migration.replaces = [(app, name) for name in replaces]
        loader.disk_migrations[key] = migration

    with patch.object(MigrationLoader, "load_disk", with_one_more):
        yield key


def render(source: str, **context: Any) -> str:
    """A template written in the test, drawn with ``context``."""

    return Engine.get_default().from_string(source).render(Context(context))


def leaving(*columns: Field[Any]) -> dict[str, int]:
    """The level each column leaves a narrow box at (`data-drop`), by its
    label, 0 for one it keeps, in a table of one row of values, sorted on
    the page since a server's sort is no part of it."""

    drawn = tuple(replace(column, sort="") for column in columns)
    table = DataTable("Things", drawn, (Row(tuple(Cell("1") for _ in columns)),))
    headings = elements(render("{% data_table table %}", table=table), "th")
    return {column.label: int(th.attrs.get("data-drop") or 0) for column, th in zip(columns, headings, strict=True)}


class SignedInTestCase(TestCase):
    """A test case whose client is signed in as ``self.user``, an operator."""

    user: Any

    @classmethod
    def setUpTestData(cls) -> None:
        super().setUpTestData()
        cls.user = operator()

    def setUp(self) -> None:
        super().setUp()
        self.client.force_login(self.user)
