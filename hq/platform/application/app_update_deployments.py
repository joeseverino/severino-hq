"""An app update's apply on each machine as a GitHub deployment of the commit
it runs, to the environment named for the machine.

HQ asks: as the apply's run starts and again once it ends, it writes the
``github.deployment`` declaration of each machine, standing at how the run
stands, which the controller reconciles under a token for Deployments alone
(controller/providers/github_deployments.go). GitHub answers: its
deployment_status event, told as it arrives, else the repository's reading,
is how each deployment stands, never the state HQ asked for.
"""

from typing import Any

from django.conf import settings
from django.utils.text import capfirst
from pydantic import ValidationError

from hq.domains.control_plane.models import ManagedResource, OperationRequest
from hq.domains.control_plane.observations.github import PROVIDER as GITHUB, DeploymentStatus
from hq.domains.control_plane.provider_adapters.github import (
    DEPLOYMENT_KIND,
    DeploymentState,
    GitHubDeploymentSpec,
    deployments_page,
)

from .asks import DONE, FAILED, RUNNING, Standing
from .record_errors import PolicyError
from .sequences import Step
lazy from .automation_manifest import REVISION_INPUT as REVISION
lazy from .automation_runs import CHECK
lazy from .github_estate import repositories
lazy from .inbound_events import told
lazy from .infrastructure import ManagedResourceCommand, save_carried, suggest_key
lazy from .projection import read_once
lazy from .resource_operations import THEN, acting_for, queue_carried
lazy from .work_runs import UNENDED, run_row, run_url, standing_of

# How each of GitHub's words for a deployment's state stands; a superseded
# success reads inactive.
_STANDS = {"success": DONE, "inactive": DONE, "failure": FAILED, "error": FAILED}


def _applied(run: OperationRequest) -> tuple[str, str, tuple[str, ...]]:
    """The repository, the commit and the machines of an apply's run; the
    repository is "" for a preview, or an apply of no app update."""

    asked = run.input or {}
    then = asked.get(THEN) or {}
    if asked.get(CHECK) is True or not isinstance(then, dict):
        return "", "", ()
    sha = str((asked.get("parameters") or {}).get(REVISION) or "")
    return str(then.get("repository") or ""), sha, tuple(str(host) for host in asked.get("hosts") or ())


def run_started(run: OperationRequest, _then: dict[str, Any]) -> dict[str, Any]:
    """Ask for each machine's deployment of an apply, under way, as its run starts."""

    return asked(run, "in_progress")


def asked(run: OperationRequest, state: DeploymentState) -> dict[str, Any]:
    """Write each machine's deployment of the apply ``run`` at ``state`` and
    queue its reconcile as the run's own next step, once per change: what was
    asked, by each declaration's key."""

    repository, sha, hosts = _applied(run)
    if not repository:
        return {}
    acting = acting_for(run)
    log = f"https://{settings.SEVERINO_SITE_HOST}{run_url(str(run.pk))}"
    keys = []
    for host in hosts:
        spec = {"repository": repository, "environment": host, "sha": sha, "run": str(run.pk)}
        try:
            spec = GitHubDeploymentSpec.model_validate({**spec, "state": state, "log_url": log}).model_dump()
        except ValidationError as refused:
            raise PolicyError("HQ cannot name the apply's deployment on GitHub.") from refused
        current = (
            ManagedResource.objects.select_for_update()
            .filter(kind=DEPLOYMENT_KIND, spec__repository=repository, spec__environment=host)
            .first()
        )
        key = current.key if current else suggest_key(DEPLOYMENT_KIND, spec)
        save_carried(
            ManagedResourceCommand(key=key, kind=DEPLOYMENT_KIND, spec=spec),
            principal=acting,
            current_key=key if current else None,
        )
        resource = ManagedResource.objects.get(key=key)
        queue_carried(
            resource,
            OperationRequest.Action.RECONCILE,
            asked=run,
            once=f"deployment:{resource.pk}:g{resource.generation}",
        )
        keys.append(key)
    return {"deployments": keys}


def deployed(run: OperationRequest) -> tuple[Step, ...]:
    """How the deployment of each machine an apply ran on stands, as GitHub
    says: its newest event since the repository's read, else that read, else
    the ask, while GitHub holds none of it yet."""

    repository, sha, hosts = _applied(run)
    held = repositories().get(repository) if repository else None
    if held is None:
        return ()
    said = read_once(f"app_update_deployments.told.{repository}", lambda: told(GITHUB, {repository: held.read_at}))
    parts = []
    for host in hosts:
        state, told_it = "", False
        for each in said.get(repository, {}).get(sha, ()):
            fact = each.fact
            if isinstance(fact, DeploymentStatus) and (fact.environment, fact.run) == (host, str(run.pk)):
                state, told_it = fact.state, True
        if not state:
            state = next(
                (
                    str(item.get("state") or "")
                    for item in held.record.deployments
                    if (item.get("environment"), item.get("sha"), item.get("run")) == (host, sha, str(run.pk))
                ),
                "",
            )
        page = deployments_page(repository, host)
        if state:
            standing = Standing(_STANDS.get(state, RUNNING), word=capfirst(state.replace("_", " ")), url=page)
        elif (standing := _ask(run, repository, host)) is None:
            continue
        # GitHub catching up on a run that ended holds no step open.
        if standing.live and run.state not in UNENDED:
            standing = Standing(word=standing.label, url=standing.url)
        parts.append(Step(host, standing, by=GITHUB, told=told_it))
    return tuple(parts)


def _ask(run: OperationRequest, repository: str, host: str) -> Standing | None:
    """How the newest ask for ``host``'s deployment since ``run`` stands, while
    GitHub holds none of it; None where none was asked."""

    operation = (
        OperationRequest.objects.select_related("resource")
        .filter(
            action=OperationRequest.Action.RECONCILE,
            resource__kind=DEPLOYMENT_KIND,
            resource__spec__repository=repository,
            resource__spec__environment=host,
            created_at__gte=run.created_at,
        )
        .order_by("-created_at")
        .first()
    )
    return standing_of(run_row(operation)) if operation is not None else None
