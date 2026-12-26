from datetime import timedelta
from typing import Any

from hq.domains.control_plane.models import OperationRequest
from hq.domains.control_plane.observations.github import REPOSITORY_KIND
from hq.domains.projects.models import Project
from hq.platform.core.example_estate.names import EDGE
from hq.platform.core.testing import connection, managing_everything

from ...inventory_testing import store
from ...site_flow import BEHIND
from ...site_publish import LOAD
from . import AT, NOW, Example, Examples, Raised, on

_HELD, _BEFORE = "a" * 40, "b" * 40
_LINE = "sites.caddy, line 3, is no site: import app"
_OLDER = "Its receiver is older than HQ needs: install the receiver of release hq-edge-v9 or later."


def site_server(**folder: Any) -> dict[str, str]:
    """A server whose Caddy takes its sites from a repository a project has HQ update, its ``folder`` as given."""

    repository = "example/homelab"
    url = f"https://github.com/{repository}"
    Project.objects.create(name="Example", slug="example", repository_url=url, dependency_updates=True)
    managing_everything()
    connection("ssh", EDGE, manages=True, endpoint=EDGE)
    held = {"server": EDGE, "tree": _HELD, "snippets": ["app", "signed_in"], "sites": [], "problem": "", **folder}
    store(REPOSITORY_KIND, {"connection_ref": "github", "repository": repository, "url": url, "caddy_folders": [held]})
    return {"server": EDGE}


def _loaded(tree: str) -> dict[str, Any]:
    """What the server says once it serves its folder as ``tree``."""

    return {"served": {"at": NOW.written(), "commit": "c" * 40, "tree": tree, "names": []}, "folder": tree}


def _stood(*said: dict[str, Any], refused: str = "", problem: str = "", claim: str = "") -> Example:
    """The server asked once for each of ``said``, the last refused for
    ``refused``, whose folder git now holds as ``_HELD``."""

    def given() -> None:
        server = site_server(problem=problem)["server"]
        for age, status in enumerate(reversed(said)):
            failed = bool(refused) and not age
            OperationRequest.objects.create(
                action=OperationRequest.Action.PUBLISH,
                idempotency_key=f"example-load-{age}",
                input={"repository": "example/homelab", "server": server, "was": None, "now": None},
                state=OperationRequest.State.FAILED if failed else OperationRequest.State.SUCCEEDED,
                result={"status": status, **({"message": refused} if failed else {})},
                completed_at=AT - timedelta(minutes=1, hours=age),
            )

    presses = () if said or problem else (LOAD,)
    raised = Raised(on(EDGE), gist=claim, presses=presses)
    return Example(given=given, raises=(raised,) if claim else ())


EXAMPLES = (
    Examples(
        BEHIND,
        fires=(
            _stood(claim="It never loaded its folder."),
            _stood(
                _loaded(_BEFORE), {"waits_for": "d" * 40, "folder": _HELD}, claim="Its Caddyfile waits for approval."
            ),
            _stood(
                _loaded(_BEFORE),
                {"folder": _HELD, "refused": "no answer"},
                refused="edge refused ccccccc: no answer.",
                claim="edge refused ccccccc: no answer.",
            ),
            _stood(
                _loaded(_BEFORE),
                {},
                refused="Caddy is not running on this server.",
                claim="Caddy is not running on this server.",
            ),
            # It serves what git held before the line no server can read.
            _stood(_loaded(_HELD), problem=_LINE, claim=f"{_LINE}."),
            _stood({**_loaded(_HELD), "receiver": _OLDER}, claim=_OLDER),
        ),
        quiet=(
            _stood(_loaded(_HELD)),
            # Its folder moved since it was last asked, so HQ is to have it load that.
            _stood(_loaded(_BEFORE)),
        ),
    ),
)
