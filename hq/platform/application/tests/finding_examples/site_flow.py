from datetime import timedelta
from typing import Any

from hq.domains.control_plane.models import OperationHost, OperationRequest, WorkflowInstance
from hq.domains.control_plane.observations.caddy import SERVER_KIND
from hq.domains.control_plane.observations.forgejo import REPOSITORY_KIND as FORGEJO_KIND
from hq.domains.control_plane.observations.github import PULL_REQUEST_KIND, REPOSITORY_KIND
from hq.domains.projects.models import Project
from hq.platform.core.example_estate.names import EDGE
from hq.platform.core.testing import connection, managing_everything

from ...inventory_testing import store
from ...site_flow import BEHIND
from ...site_loads import APPROVE
from ...site_publish import WORKFLOW
from ...site_servers import file_of, folder_of
from . import AT, NOW, Example, Examples, Raised, on

REPOSITORY = "example/homelab"
_HELD, _BEFORE = {"caddyfile": "a" * 40, "sites": "a" * 40}, {"caddyfile": "b" * 40, "sites": "a" * 40}
_UNREAD = {"file": "sites.caddy", "line": 3, "said": "line 3 of sites.caddy is not a site, a comment or empty"}
_REFUSED = {"file": "Caddyfile", "line": 12, "said": "caddy adapt failed at line 12 of Caddyfile"}
_UNSHARED = {"file": "shared.caddy", "line": 4, "said": "caddy adapt failed at line 4 of shared.caddy"}
_UNREADY = {"file": "", "line": 0, "said": "caddy adapt failed"}
_SILENT = {"file": "", "line": 0, "said": "no answer through Caddy from app.example.com"}
_ANSWERED = {"at": NOW.written(), "sites": [{"name": "app.example.com", "answers": False}]}
_OLDER = "install the receiver of release hq-edge-v8 or later"
_OLDER_ELSEWHERE = "install the receiver of release hq-edge-v9 or later"


def site_server(
    *,
    kind: str = REPOSITORY_KIND,
    holds: dict[str, str] | None = _HELD,
    says: dict[str, Any] = frozendict(),
    **folder: Any,
) -> dict[str, str]:
    """A server whose Caddy takes its sites from a repository a project has HQ
    update, its ``folder`` as given and what its receiver ``holds`` and ``says``."""

    url = f"https://github.com/{REPOSITORY}"
    Project.objects.create(name="Example", slug="example", repository_url=url, dependency_updates=True)
    managing_everything()
    connection("ssh", EDGE, manages=True, endpoint=EDGE)
    held = {"server": EDGE, "files": _HELD, "snippets": ["app", "sso"], "sites": [], "fault": None, **folder}
    record = {"connection_ref": "github", "repository": REPOSITORY, "url": url, "default_branch": "main"}
    store(kind, {**record, "caddy_folders": [held]})
    store(SERVER_KIND, {"connection_ref": EDGE, "running": True, "installed": holds, "outdated": "", **says})
    return {"server": EDGE}


def _pull(number: int, file: str) -> dict[str, Any]:
    """An open pull request that changes ``file`` of the server's."""

    url = f"https://github.com/{REPOSITORY}/pull/{number}"
    files = [{"path": file_of(EDGE, file)}]
    return {"connection_ref": "github", "repository": REPOSITORY, "number": number, "url": url, "files": files}


def _stood(
    *said: dict[str, Any],
    refused: str = "",
    title: str = "",
    claim: str = "",
    presses: tuple[str, ...] = (),
    pulls: tuple[dict[str, Any], ...] = (),
    primary: tuple[str, str] | None = None,
    **server: Any,
) -> Example:
    """The server asked once for each of ``said``, the last refused for
    ``refused``, whose folder git now holds as ``_HELD``."""

    def given() -> None:
        named = site_server(**server)["server"]
        store(PULL_REQUEST_KIND, *pulls)
        for age, status in enumerate(reversed(said)):
            failed = bool(refused) and not age
            # What waits on a person stays open, and its workflow offers the approval.
            key = folder_of(named)
            names = {"hostname": key, "server": named, "connection_ref": named, "repository": "example/homelab"}
            open_row = {"workflow": WORKFLOW, "key": key, "carries": {"names": names}}
            work = OperationRequest.objects.create(
                instance=WorkflowInstance.objects.create(**open_row) if status.get("waits_for") else None,
                action=OperationRequest.Action.PUBLISH,
                idempotency_key=f"example-load-{age}",
                input={"repository": "example/homelab", "server": named, "was": None, "now": None},
                state=OperationRequest.State.FAILED if failed else OperationRequest.State.SUCCEEDED,
                result={"status": status, **({"message": refused} if failed else {})},
                completed_at=AT - timedelta(minutes=1, hours=age),
            )
            OperationHost.objects.create(operation=work, host=named)

    raised = Raised(on(EDGE, title), gist=claim, presses=presses, primary=primary)
    return Example(given=given, raises=(raised,) if title else ())


_LOADED: dict[str, Any] = {"applied": {"at": NOW.written()}, "judged": _BEFORE}

EXAMPLES = (
    Examples(
        BEHIND,
        fires=(
            _stood(
                _LOADED,
                {"waits_for": _HELD["caddyfile"], "judged": _HELD},
                holds=_BEFORE,
                title="Caddy files need approval",
                presses=(APPROVE,),
            ),
            _stood(
                _LOADED,
                {"judged": _HELD, "refused": _REFUSED},
                refused="edge refused ccccccc: caddy adapt failed at line 12 of Caddyfile.",
                holds=_BEFORE,
                title="Config rejected",
                claim="Caddy adapt failed at line 12 of Caddyfile. Needs a new commit. Still running the previous config.",
            ),
            # A site that answered until those files loaded, which another try of them would stop again.
            _stood(
                _LOADED,
                {"judged": _HELD, "refused": _SILENT, "answered": _ANSWERED},
                refused="edge refused ccccccc: no answer through Caddy from app.example.com.",
                holds=_BEFORE,
                title="Config rejected",
                claim="No answer through Caddy from app.example.com. Needs a new commit. Still running the previous config.",
                pulls=(_pull(8, "Caddyfile"), _pull(9, "sites.caddy"), _pull(10, "README.md")),
                primary=("Open pull request", _pull(9, "")["url"]),
            ),
            # The file its Caddyfile shares with other servers is refused as its own is.
            _stood(
                _LOADED,
                {"judged": _HELD, "refused": _UNSHARED},
                refused="edge refused ccccccc: caddy adapt failed at line 4 of shared.caddy.",
                holds=_BEFORE,
                title="Config rejected",
                claim="Caddy adapt failed at line 4 of shared.caddy. Needs a new commit. Still running the previous config.",
                primary=("Open line 4", f"https://github.com/{REPOSITORY}/blob/main/reverse-proxy/shared.caddy#L4"),
            ),
            # What it says of itself may be put right with no commit, so HQ asks again.
            _stood(
                _LOADED,
                {"judged": _HELD, "refused": _UNREADY},
                refused="edge refused ccccccc: caddy adapt failed.",
                holds=_BEFORE,
                title="Config rejected",
                claim="Caddy adapt failed. Still running the previous config. Retrying.",
            ),
            _stood(
                _LOADED,
                {"judged": _HELD},
                refused="GitHub did not answer.",
                holds=_BEFORE,
                title="Not loaded",
                claim="GitHub did not answer. Retrying.",
            ),
            # Whether or not it holds what git does.
            _stood(_LOADED, says={"running": False}, title="Caddy is not running"),
            _stood(
                _LOADED,
                fault=_UNREAD,
                title="Config not readable",
                claim="Line 3 of sites.caddy is not a site, a comment or empty.",
            ),
            _stood(says={"outdated": _OLDER}, holds=None, title="Receiver out of date", claim=f"I{_OLDER[1:]}."),
            _stood(
                kind=FORGEJO_KIND,
                says={"outdated_elsewhere": _OLDER_ELSEWHERE},
                title="Receiver out of date",
                claim=f"I{_OLDER_ELSEWHERE[1:]}.",
            ),
        ),
        quiet=(
            # Whoever put them there: HQ need not have loaded it.
            _stood(),
            # New enough for the files GitHub keeps.
            _stood(says={"outdated_elsewhere": _OLDER_ELSEWHERE}),
            # Its folder moved since it was last asked, so HQ is to have it load that.
            _stood(_LOADED, holds=_BEFORE),
            # It never loaded, so HQ is to have it load that too.
            _stood(holds=_BEFORE),
        ),
    ),
)
