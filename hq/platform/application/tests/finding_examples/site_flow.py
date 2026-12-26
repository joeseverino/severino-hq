from datetime import timedelta
from typing import Any

from hq.domains.control_plane.models import OperationHost, OperationRequest
from hq.domains.control_plane.observations.caddy import SERVER_KIND
from hq.domains.control_plane.observations.github import REPOSITORY_KIND
from hq.domains.control_plane.provider_inventory import ProviderInventory
from hq.domains.projects.models import Project
from hq.platform.core.example_estate.names import EDGE
from hq.platform.core.testing import connection, managing_everything

from ...inventory_testing import store
from ...report_testing import refused_part
from ...site_flow import BEHIND
from ...site_publish import LOAD
from . import AT, NOW, Example, Examples, Raised, on

_HELD, _BEFORE = {"caddyfile": "a" * 40, "sites": "a" * 40}, {"caddyfile": "b" * 40, "sites": "a" * 40}
_UNREAD = {"file": "sites.caddy", "line": 3, "said": "line 3 of sites.caddy is not a site, a comment or empty"}
_REFUSED = {"file": "Caddyfile", "line": 12, "said": "caddy adapt failed at line 12 of Caddyfile"}
_OLDER = "Its receiver is older than HQ needs: install the receiver of release hq-edge-v7 or later"


def site_server(
    *, holds: dict[str, str] | None = _HELD, says: dict[str, Any] = frozendict(), **folder: Any
) -> dict[str, str]:
    """A server whose Caddy takes its sites from a repository a project has HQ
    update, its ``folder`` as given and what its receiver ``holds`` and ``says``."""

    repository = "example/homelab"
    url = f"https://github.com/{repository}"
    Project.objects.create(name="Example", slug="example", repository_url=url, dependency_updates=True)
    managing_everything()
    connection("ssh", EDGE, manages=True, endpoint=EDGE)
    held = {"server": EDGE, "files": _HELD, "snippets": ["app", "signed_in"], "sites": [], "fault": None, **folder}
    store(REPOSITORY_KIND, {"connection_ref": "github", "repository": repository, "url": url, "caddy_folders": [held]})
    store(SERVER_KIND, {"connection_ref": EDGE, "running": True, "installed": holds, "outdated": "", **says})
    return {"server": EDGE}


def _stood(*said: dict[str, Any], refused: str = "", claim: str = "", unread: str = "", **server: Any) -> Example:
    """The server asked once for each of ``said``, the last refused for
    ``refused``, whose folder git now holds as ``_HELD``."""

    def given() -> None:
        named = site_server(**server)["server"]
        if unread:
            part = refused_part(
                "", connection_ref=EDGE, refusal="network", reason=unread, detail="", read_at=AT.isoformat()
            )
            ProviderInventory.objects.filter(kind=SERVER_KIND).update(refused_parts=[part])
        for age, status in enumerate(reversed(said)):
            failed = bool(refused) and not age
            work = OperationRequest.objects.create(
                action=OperationRequest.Action.PUBLISH,
                idempotency_key=f"example-load-{age}",
                input={"repository": "example/homelab", "server": named, "was": None, "now": None},
                state=OperationRequest.State.FAILED if failed else OperationRequest.State.SUCCEEDED,
                result={"status": status, **({"message": refused} if failed else {})},
                completed_at=AT - timedelta(minutes=1, hours=age),
            )
            OperationHost.objects.create(operation=work, host=named)

    presses = () if said or server.get("fault") or server.get("says") or unread else (LOAD,)
    raised = Raised(on(EDGE), gist=claim, presses=presses)
    return Example(given=given, raises=(raised,) if claim else ())


_LOADED: dict[str, Any] = {"applied": {"at": NOW.written()}, "judged": _BEFORE}

EXAMPLES = (
    Examples(
        BEHIND,
        fires=(
            _stood(holds=_BEFORE, claim="It never loaded its folder."),
            _stood(
                _LOADED,
                {"waits_for": _HELD["caddyfile"], "judged": _HELD},
                holds=_BEFORE,
                claim="Its Caddyfile waits for approval.",
            ),
            _stood(
                _LOADED,
                {"judged": _HELD, "refused": _REFUSED},
                refused="edge refused ccccccc: caddy adapt failed at line 12 of Caddyfile.",
                holds=_BEFORE,
                claim="caddy adapt failed at line 12 of Caddyfile.",
            ),
            _stood(
                _LOADED,
                {"judged": _HELD},
                refused="GitHub did not answer.",
                holds=_BEFORE,
                claim="GitHub did not answer.",
            ),
            _stood(holds=_BEFORE, unread="No route to host", claim="HQ cannot reach it, and tries again by itself."),
            # Whether or not it holds what git does.
            _stood(_LOADED, says={"running": False}, claim="Caddy is not running on this server."),
            _stood(_LOADED, fault=_UNREAD, claim=f"{_UNREAD['said']}."),
            _stood(says={"outdated": _OLDER}, holds=None, claim=f"{_OLDER}."),
        ),
        quiet=(
            # Whoever put them there: HQ need not have loaded it.
            _stood(),
            # Its folder moved since it was last asked, so HQ is to have it load that.
            _stood(_LOADED, holds=_BEFORE),
        ),
    ),
)
