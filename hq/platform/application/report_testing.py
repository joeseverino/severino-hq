"""Controller reports for tests and the example estate, complete as the bridge contract states them.

A test names the members it is about; the rest take the values a controller
sends when it has nothing to say.

A report reaches its writer the way the bridge sends it (``bridged``): a
request of its own, whatever surrounds the call, served by the bridge's own
path (``Action.serve``), so a test cannot pass where the bridge fails.
"""

from collections.abc import Iterable
from datetime import datetime, timedelta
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


def certificate_served(
    *, consumers: Iterable[dict[str, Any]] = (), unreachable: Iterable[dict[str, str]] = (), **members: Any
) -> dict[str, Any]:
    """What an apply reports of a certificate HQ issues, with ``members`` set
    and each consumer it read of ``consumers`` and could not of ``unreachable``."""

    read = dict.fromkeys(("domain", "not_after", "fingerprint_sha256", "issuer", "consumer", "consumer_kind"), "")
    missed = {"consumer": "", "domain": "", "endpoint": "", "port": "", "reason": ""}
    quiet: dict[str, Any] = {
        **dict.fromkeys(("issuer", "not_after", "artifact_not_after", "certificate_pem"), ""),
        "verified_domains": [],
        "consumers": [{**read, "sans": [], **each} for each in consumers],
    }
    return {**quiet, "unreachable_consumers": [missed | each for each in unreachable], **members}


def certificate_until(expires: datetime, **members: Any) -> dict[str, Any]:
    """What a record keeps of a certificate HQ issues that ``expires`` then,
    due 30 days before as a 90-day one is, with ``members`` of its status set."""

    due = {"fingerprint_sha256": "", "due": (expires - timedelta(days=30)).isoformat(), "ask_again": ""}
    return {"status": certificate_served(not_after=expires.isoformat(), **members), "renewal": due}


def refused_part(part: str, **members: Any) -> dict[str, Any]:
    """One ``RefusedPart`` with ``members`` set."""

    quiet = {"refusal": "", "reason": "", "scope": "", "connection_ref": ""}
    return {"part": part, **quiet, **members}
