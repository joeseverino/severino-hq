"""The doors the estate's events come through, each bound as its real one binds
it, so the log says how each thing was really done whatever surrounds the
seeding (a test's arrangement, the shell's demo command).

Each binding is one request of its own, under an id of its own, as a browser's
or an agent's call is.
"""

from collections.abc import Callable, Iterator
from contextlib import AbstractContextManager, contextmanager
from typing import Any
from uuid import NAMESPACE_URL, uuid5

from django.db import transaction
from django.utils import timezone
from pydantic import MISSING

from hq.domains.control_plane.bridge_actions import CONTROLLER
from hq.domains.control_plane.provider_adapters.github_account import GitHubMadeAs
from hq.platform.application.approvals import is_held
from hq.platform.application.capabilities import Ran
from hq.platform.application.record_errors import Refused
from hq.platform.application.routes import reverse
from hq.platform.application.security import CLI_INTERFACE, CONTROLLER_INTERFACE, MCP_INTERFACE, MCP_OPERATION
from hq.platform.core import bindings, doorway
from hq.platform.core.attribution import bound
from hq.platform.core.middleware import request_operation

# Where a person's sign-in lands: the identity provider's callback, which
# signs them in and records the accounts it names.
SIGN_IN = "oidc_authentication_callback"


_REQUESTS = uuid5(NAMESPACE_URL, "https://example.com/requests")


def _request_id(door: str) -> str:
    """The id of a request through ``door`` now: its door and its moment, so an
    estate built twice on one clock shows the same ids."""

    return uuid5(_REQUESTS, f"{door} {timezone.now().isoformat()}").hex


def request(path: str) -> AbstractContextManager[None]:
    """A request for ``path``, through the web or the machine API, named by its route."""

    return request_operation(path, operation_id=_request_id(path))


def page(route: str, /, **kwargs: Any) -> AbstractContextManager[None]:
    """A request for ``route``, with the arguments its address takes."""

    return request(reverse(route, kwargs=kwargs or None))


def arrival() -> AbstractContextManager[None]:
    """The sign-in of whoever opens the built estate. Its id is its door's
    alone: the clock moves with each read of it, so an id made from the moment
    would change whenever the build reads the clock once more or less."""

    return request_operation(reverse(SIGN_IN), operation_id=uuid5(_REQUESTS, SIGN_IN).hex)


def mcp() -> AbstractContextManager[None]:
    """A request to the MCP server, as its mount binds one."""

    return doorway.opened(interface=MCP_INTERFACE, operation=MCP_OPERATION, operation_id=_request_id(MCP_OPERATION))


def seeding(command: str) -> AbstractContextManager[None]:
    """A shell command that builds data sets, as a test process holds one:
    binding nobody, so each write a set makes is bound by the door it names."""

    return doorway.opened(interface=CLI_INTERFACE, operation=f"manage.{command}", operation_id="")


def done(ran: Ran | Refused) -> dict[str, Any]:
    """What a step the estate builds on answered; the estate stops where it was refused."""

    if isinstance(ran, Refused):
        raise RuntimeError(f"A step the estate builds on was refused: {ran}")
    return ran.answer


def held(ran: Ran | Refused) -> None:
    """Stop the estate where an ask it meant for the operator was not held."""

    if not is_held(answer := done(ran)):
        raise RuntimeError(f"An ask the estate meant for the operator was not held: {answer}")


@contextmanager
def controller(action: str) -> Iterator[None]:
    """The controller's report of ``action``: a request of its own, which the
    bridge binds as the controller's."""

    operation = f"bridge.{action}"
    with (
        doorway.opened(interface=CONTROLLER_INTERFACE, operation=operation, operation_id=_request_id(operation)),
        bindings.operation_context(interface=CONTROLLER_INTERFACE, actor=CONTROLLER, operation=operation),
    ):
        yield


def stamp(door: AbstractContextManager[None]) -> dict[str, Any]:
    """What ``door`` binds, as an ``audit.stamped`` answer: for a row the
    estate dates after the fact, written outside the door it names."""

    with door:
        context = bound()
    if context is None:
        raise RuntimeError(f"{door!r} bound no operation")
    return {
        "metadata": {"interface": context.interface, "operation": context.operation},
        "operation_id": context.operation_id,
    }


@contextmanager
def committed() -> Iterator[None]:
    """A request that commits as the block ends, so what it starts once it
    commits runs then: a set is planted in one transaction, which would run it
    after everything planted since, or never."""

    waiting = transaction.get_connection().run_on_commit
    held = len(waiting)
    yield
    while len(waiting) > held:
        waiting.pop(held)[1]()


def settled(
    claims: tuple[str, str],
    status: dict[str, Any],
    *,
    works: Callable[[], None] = lambda: None,
    refused: str = "",
    told: str = "",
) -> bool:
    """The controller's claim of the operation ``claims`` names, reported done
    with ``status`` and what it ``told``, once it ``works``, or ``refused`` in
    those words, through its real report, which queues what follows it; whether one waited."""

    from hq.domains.control_plane.models import OperationRequest
    from hq.platform.application.controller import ControllerReport, claim_next_operation, report_operation

    with controller("claim"):
        pending = claim_next_operation(CONTROLLER, capabilities=(claims,))
    claimed = pending["operation"]
    if claimed is None:
        return False
    works()
    landed = any(status.get(each) for each in ("merged", "merge_sha"))
    author = pending.get("author")
    login = author["login"] if author and author["grant"] else ""
    named = GitHubMadeAs(login=login, because=author["withheld"] if author else None)
    generation = OperationRequest.objects.get(pk=claimed["id"]).input["generation"]
    with controller("report"):
        report_operation(
            claimed["id"],
            ControllerReport(
                success=not refused,
                observed_generation=generation,
                status=status,
                message=refused or told,
                made_as=named if landed and not refused else MISSING,
            ),
            controller_id=CONTROLLER,
        )
    return True
