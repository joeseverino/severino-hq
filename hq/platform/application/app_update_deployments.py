"""An app update's apply on each machine as a GitHub deployment of the commit
it runs, to the environment named for the machine.

HQ asks: as the apply's run starts and again once it ends, it writes the
``github.deployment`` declaration of each machine, standing at how the run
stands, which the controller reconciles under a token for Deployments alone
(controller/providers/github_deployments.go). GitHub answers: its
deployment_status event, told as it arrives, else the repository's reading,
is how each deployment stands, never the state HQ asked for.
"""

from functools import partial
from typing import Any, Final

from django.conf import settings
from django.utils.text import capfirst
from pydantic import ValidationError

from hq.domains.control_plane.models import UNENDED, ManagedResource, OperationRequest
from hq.domains.control_plane.observations.github import PROVIDER as GITHUB, DeploymentStatus
from hq.domains.control_plane.provider_adapters.github import (
    DEPLOYMENT_KIND,
    DeploymentState,
    GitHubDeploymentSpec,
    deployments_page,
)
lazy from hq.platform.core.audit import made_under

from .asks import DONE, FAILED, RUNNING, Standing
from .record_errors import PolicyError
from .sequences import Step
lazy from .automation_manifest import REVISION_INPUT as REVISION
lazy from .automation_runs import CHECK
lazy from .github_estate import repositories
lazy from .inbound_events import told
lazy from .infrastructure import ManagedResourceCommand, save_carried, suggest_key
lazy from .projection import read_once
lazy from .resource_operations import THEN, acting_for, queue_carried, refusal
lazy from .work_runs import run_row, run_url, standing_of

# Why HQ asks GitHub for no deployment of an apply it cannot name there.
UNNAMED: Final = "HQ cannot name the apply's deployment on GitHub."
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
            raise PolicyError(UNNAMED) from refused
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
    the ask, while GitHub holds none of it yet; refused, where HQ refused to ask."""

    repository, sha, hosts = _applied(run)
    held = repositories().get(repository) if repository else None
    if held is None:
        return ()
    # A deployment HQ refused to ask for stands refused, whatever GitHub last held of it.
    if (refused := refusal(run)) is not None:
        return tuple(Step(host, refused, by=GITHUB) for host in hosts)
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
        elif (ask := read_once(f"app_update_deployments.asks.{run.pk}", partial(_asks, run)).get(host)) is not None:
            standing = standing_of(run_row(ask))
        else:
            continue
        # GitHub catching up on a run that ended holds no step open.
        if standing.live and run.state not in UNENDED:
            standing = Standing(word=standing.label, url=standing.url)
        parts.append(Step(host, standing, by=GITHUB, told=told_it))
    return tuple(parts)


def _asks(run: OperationRequest) -> dict[str, OperationRequest]:
    """The newest ask for each machine's deployment that ``run`` itself made,
    by machine: the reconciles its own chain queued (``asked``)."""

    made = made_under(run, OperationRequest).filter(action=OperationRequest.Action.RECONCILE)
    made = made.filter(resource__kind=DEPLOYMENT_KIND).select_related("resource").order_by("created_at")
    return {str(each.resource.spec.get("environment") or ""): each for each in made}
