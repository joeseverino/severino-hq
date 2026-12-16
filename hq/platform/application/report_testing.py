"""Controller reports for tests and the example estate, complete as the bridge contract states them.

A test names the members it is about; the rest take the values a controller
sends when it has nothing to say.

A report reaches its writer the way the bridge sends it (``bridged``): a
request of its own, whatever surrounds the call, served by the bridge's own
path (``Action.serve``), so a test cannot pass where the bridge fails.
"""

from typing import Any

from hq.domains.control_plane.bridge_actions import DECLARED
lazy from hq.platform.core.example_estate import doors

_QUIET_CONNECTION = {
    "endpoint": "",
    "manages": False,
    "probed": True,
    "ok": True,
    "detail": "",
    "reaches": [],
}


def bridged(action: str, payload: Any, *, controller_id: str = "") -> Any:
    """``payload`` reported as the controller ``controller_id`` sends the bridge's ``action``."""

    with doors.controller(action):
        return DECLARED[action].serve({"controller-id": controller_id}, payload)


def connection_record(**members: Any) -> dict[str, Any]:
    """One ``ConnectionRecord`` with ``members`` set, its ``provider`` among them."""

    return {**_QUIET_CONNECTION, **members}


def report_connections(connections: list[dict[str, Any]], *, controller_id: str = "") -> dict[str, Any]:
    """Record ``connections`` as one controller's report."""

    return bridged(
        "connections", [connection_record(**connection) for connection in connections], controller_id=controller_id
    )


def refused_part(part: str, **members: Any) -> dict[str, Any]:
    """One ``RefusedPart`` with ``members`` set."""

    quiet = {"refusal": "", "reason": "", "scope": "", "connection_ref": ""}
    return {"part": part, **quiet, **members}
