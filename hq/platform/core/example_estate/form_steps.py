"""An app added or removed from its form, each step through the path a real one
takes: the form sent, its workflow started, run and read by the controller, the
pull request of what it wrote, and the merge the playbooks' repository brings."""

from datetime import timedelta
from functools import partial

from hq.domains.control_plane.models import OperationRequest
from hq.domains.control_plane.observations.github import PULL_REQUEST_KIND, REPOSITORY_KIND, WORKFLOW_RUN_KIND
from hq.platform.application.capabilities import run_capability
from hq.platform.application.instance_rows import named_by
from hq.platform.application.repository_forms import SEND, forms_due

from . import automation, doors
from .names import BUILT, GITHUB, hexed, iso
from .site_steps import covers_playbooks
from .sweep import amend
from .update_steps import Passes
from .work import APPS, app_update, check_run

_RUN, _NUMBER = 5101, 81
_WRITES, _CHECKED = timedelta(seconds=40), timedelta(minutes=2)
_COMMITTED, _MERGED = (hexed("form", which, length=40) for which in ("written", "merged"))
_WRITE = ("github.workflow", "write")
# What each state is sent, where it is not the new app of the rest.
_NEW = {"name": "notes", "image": "ghcr.io/example/notes:1.4.0", "port": "8090", "public": "true"}
MERGED = ("waits", "done")


def sent(owner, at: str, *, passes: Passes = lambda _by: None) -> None:
    """A form sent by ``owner``, or asked for by the agent, and left as ``at`` says."""

    person, agent, _ = automation.askers(owner)
    form, given = ("remove-app", {"name": "immich"}) if at == "removing" else ("new-app", _NEW)
    values = [{"name": name, "value": value} for name, value in given.items()]
    repository = automation.SOURCE_REPOSITORY if at in MERGED else f"example/{APPS}"
    payload = {"repository": repository, "form": form, "values": values}
    if at in MERGED:
        covers_playbooks()
    if at == "asked":
        with doors.mcp():
            doors.held(run_capability(SEND, payload, principal=agent, idempotency_key="example-form"))
        return
    automation.pressed(SEND, payload, person=person, key="example-form")
    url = f"https://github.com/{repository}"
    run_url = f"{url}/actions/runs/{_RUN}"
    started = {"run": _RUN, "run_url": run_url}
    doors.settled(_WRITE, started, works=partial(passes, timedelta(seconds=4)))
    branch = named_by(OperationRequest.objects.get(action=OperationRequest.Action.WRITE))["branch"]
    if at == "writing":
        return
    named = {"connection_ref": GITHUB, "repository": repository}
    said = {"step": "Write the files", "error": "Notes is taken. Choose another name.", "log": []}
    failed = {"conclusion": "failure", "failures": {"write": said}} if at == "refused" else {"conclusion": "success"}
    run = {"id": _RUN, "name": form, "event": "workflow_dispatch", "branch": branch, "status": "completed", **failed}
    passes(_WRITES)
    amend(WORKFLOW_RUN_KIND, {**named, **run, "url": run_url, "created_at": iso(_WRITES), "sha": "", "workflow_id": 41})
    _read()
    if at == "refused":
        # Its branch, deleted.
        doors.settled(_WRITE, started, works=partial(passes, timedelta(seconds=2)))
        return
    proposed = {"number": _NUMBER, "committed": _COMMITTED, "url": f"{url}/pull/{_NUMBER}", "files": 3}
    doors.settled(_WRITE, proposed, works=partial(passes, timedelta(seconds=5)))
    passes(_CHECKED)
    checks = {"checks-failed": "failure"}.get(at, "success" if at in MERGED else "")
    pull = {
        **app_update(APPS, BUILT, _NUMBER, {BUILT: ""}),
        "title": "New app: notes",
        "url": proposed["url"],
        "created_at": iso(_CHECKED),
        "updated_at": iso(),
        "head": _COMMITTED,
        "branch": branch,
        "head_repository": repository,
        "files": [],
        "changed_files": 3,
        "apps": [],
        "check_runs": [check_run("validate", checks, timedelta(minutes=1), seconds=38)],
    }
    amend(PULL_REQUEST_KIND, {**named, **pull})
    _read()
    if at not in MERGED:
        return
    doors.settled(("github.pull_request", "merge"), {"merge_sha": _MERGED}, works=partial(passes, timedelta(seconds=6)))
    amend(PULL_REQUEST_KIND, change=lambda _each: None, number=_NUMBER)
    changed = {automation.SETUP_ROLE: hexed("form", "setup", length=40)}
    ended = automation.HOST_IN_SYNC if at == "done" else automation.HOST_CHANGES
    automation.head_lands(_MERGED, f"New app: notes (#{_NUMBER})", ended, ago=timedelta(0), files=changed)


def _read() -> None:
    # As the sweep that stored the read does.
    with doors.controller("inventory"):
        forms_due((REPOSITORY_KIND,))
