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

from pydantic import ValidationError

from hq.domains.control_plane.models import UNENDED, OperationRequest
from hq.domains.control_plane.observations.github import PROVIDER as GITHUB
from hq.domains.control_plane.provider_adapters.github import (
    DEPLOYMENT_KIND,
    GitHubDeploymentSpec,
    GitHubDeploymentState,
    deployments_page,
)
lazy from hq.platform.core.audit import made_under
lazy from hq.platform.core.models import AuditLog

from .asks import DONE, FAILED, RUNNING, Standing
from .labels import capfirst
from .record_errors import PolicyError
from .sequence_steps import Step
lazy from .automation_manifest import REVISION_INPUT as REVISION
lazy from .derivations import written_with
lazy from .github_estate import repositories
lazy from .infrastructure import declare, save_carried
lazy from .instance_rows import named_by
lazy from .projection import read_once
lazy from .resource_operations import acting_for, queue_carried, refusal
lazy from .site import site_url
lazy from .work_runs import run_url, standing as run_standing

# Why HQ asks GitHub for no deployment of an apply it cannot name there.
UNNAMED: Final = "HQ cannot name the apply's deployment on GitHub."
# How each of GitHub's words for a deployment's state stands; a superseded
# success reads inactive.
_STANDS = {"success": DONE, "inactive": DONE, "failure": FAILED, "error": FAILED}


def _applied(run: OperationRequest) -> tuple[str, str, tuple[str, ...]]:
    """The repository, the commit and the machines of an apply's run; the
    repository is "" for an apply of no app update."""

    asked = run.input or {}
    sha = str((asked.get("parameters") or {}).get(REVISION) or "")
    return named_by(run).get("repository", ""), sha, tuple(str(host) for host in asked.get("hosts") or ())


def asked(run: OperationRequest, state: GitHubDeploymentState) -> dict[str, Any]:
    """Write each machine's deployment of the apply ``run`` at ``state`` and
    queue its reconcile as the run's own next step, once per change: what was
    asked, by each declaration's key."""

    repository, sha, hosts = _applied(run)
    if not repository:
        return {}
    acting = acting_for(run)
    log = site_url(run_url(str(run.pk)))
    keys = []
    for host in hosts:
        spec = {"repository": repository, "environment": host, "sha": sha, "run": str(run.pk)}
        try:
            spec = GitHubDeploymentSpec.model_validate({**spec, "state": state, "log_url": log}).model_dump()
        except ValidationError as refused:
            raise PolicyError(UNNAMED) from refused
        save = partial(save_carried, principal=acting)
        resource = declare(DEPLOYMENT_KIND, spec, "repository", "environment", save=save)
        queue_carried(
            resource,
            OperationRequest.Action.RECONCILE,
            asked=run,
            once=f"deployment:{resource.pk}:g{resource.generation}",
        )
        keys.append(resource.key)
    return {"deployments": keys}


def deployed(run: OperationRequest) -> tuple[Step, ...]:
    """How the deployment of each machine an apply ran on stands, as GitHub
    says (the repository's read, with its events since laid over it), else
    the ask, while GitHub holds none of it yet; refused, where HQ refused to ask."""

    repository, sha, hosts = _applied(run)
    held = repositories().get(repository) if repository else None
    if held is None:
        return ()
    # A deployment HQ refused to ask for stands refused, whatever GitHub last held of it.
    if (refused := refusal(run)) is not None:
        return tuple(Step(host, refused, by=GITHUB) for host in hosts)
    parts = []
    for host in hosts:
        found = next(
            (item for item in held.deployments if (item.environment, item.sha, item.run) == (host, sha, str(run.pk))),
            None,
        )
        state = found.state if found is not None else ""
        page = deployments_page(repository, host)
        if state:
            standing = Standing(_STANDS.get(state, RUNNING), word=capfirst(state.replace("_", " ")), url=page)
        elif (ask := read_once(f"app_update_deployments.asks.{run.pk}", partial(_asks, run)).get(host)) is not None:
            standing = run_standing(ask)
        else:
            continue
        # GitHub catching up on a run that ended holds no step open.
        if standing.live and run.state not in UNENDED:
            standing = Standing(word=standing.label, url=standing.url)
        parts.append(Step(host, standing, by=GITHUB))
    return tuple(parts)


def _asks(run: OperationRequest) -> dict[str, OperationRequest]:
    """The newest ask for each machine's deployment that ``run`` itself made,
    by machine: the reconciles its own chain queued (``asked``)."""

    # The audit row of each ask is written with the ask, so it moves with the asks' table.
    with written_with(AuditLog._meta.db_table, frozenset({OperationRequest._meta.db_table})):
        made = made_under(run, OperationRequest).filter(action=OperationRequest.Action.RECONCILE)
        made = made.filter(resource__kind=DEPLOYMENT_KIND).select_related("resource").order_by("created_at")
    return {str(each.resource.spec.get("environment") or ""): each for each in made if each.resource is not None}
