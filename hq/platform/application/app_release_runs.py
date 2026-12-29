"""The run that releases apps at a commit: the one adopted playbook that does,
what its runs last stated of each machine, and that run queued as the step
after another one, the merge of an app update or a setup of the machines, held
to what that step's approval named (``handed``).

An app update's is a GitHub deployment of its commit on each machine, to the
environment named for the machine. As its run starts and again once it ends,
HQ writes the ``github.deployment`` declaration of each, standing at how the
run stands, which the controller reconciles under a token for Deployments alone
(controller/providers/github_deployments.go). GitHub answers: its
deployment_status event, told as it arrives, else the repository's reading,
is how each deployment stands, never the state HQ asked for."""

import re
from collections.abc import Collection, Iterable, Iterator, Mapping
from functools import partial, reduce
from operator import or_
from pathlib import PurePosixPath
from typing import Any, Final

from django.db import transaction
from pydantic import ValidationError

from hq.domains.control_plane.models import UNENDED, OperationRequest, WorkflowInstance
from hq.domains.control_plane.observations.github import PROVIDER as GITHUB
from hq.domains.control_plane.provider_adapters.github import (
    COMMIT,
    DEPLOYMENT_KIND,
    GitHubDeploymentSpec,
    GitHubDeploymentState,
    deployments_page,
)
lazy from hq.domains.control_plane.names import normalized_hostname
lazy from hq.domains.control_plane.observations.github import HISTORY_KEPT
lazy from hq.domains.control_plane.provider_adapters.declarations import MACHINE_KIND
lazy from hq.platform.core.attribution import queued_with
lazy from hq.platform.core.tracing import chain_of

from .asks import DONE, FAILED, RUNNING, Standing
from .labels import capfirst
from .projection import projected
from .record_errors import HostRefusal, PolicyError
from .resource_operations import acting_for
from .sequence_steps import Step
from .ui import counted
lazy from .app_releases import (
    PULLED,
    RECEIPT,
    UNDOES,
    Pulls,
    carried_by,
    commit_lines,
    files_read,
    pulls_applied,
    receipt_in,
    released_apps,
)
lazy from .app_update_approval import made_by, release_merged
lazy from .app_update_flow import UPDATE as MOVES
lazy from .app_updates import managed_containers
lazy from .automation_adoption import Adoption, adopt_approved, operation_registry, scan_result, scanned_files
lazy from .automation_heads import replaced, set_up_for, settled
lazy from .automation_manifest import REVISION_INPUT as REVISION, selects
lazy from .automation_procedures import AdoptedProcedure
lazy from .automation_runs import manifest_of, may_run, queue_follow_up, resource_key
lazy from .automation_sources import holds
lazy from .automation_verdict import CHANGED, outdated, told
lazy from .capabilities import Consented, consent
lazy from .containers.findings import UPDATE
lazy from .github_estate import repositories, repository_for
lazy from .host_recap import InSync
lazy from .infrastructure import save_carried
lazy from .instance_rows import LOADS, REFUSED, beside, go_on, handed, named_by, refusal, released_by
lazy from .projection import read_once
lazy from .resource_operations import carry_on, declare_one, queue_carried
lazy from .run_evidence import CHECK, stated
lazy from .run_outcome import HEARD_LATE
lazy from .security import held_now
lazy from .sequences import declared, with_setup
lazy from .site import site_url
lazy from .work_runs import run_url, standing as run_standing

_COMMIT = re.compile(COMMIT)
# Why HQ asks GitHub for no deployment of an apply it cannot name there.
UNNAMED: Final = "HQ cannot name the apply's deployment on GitHub."
# How each of GitHub's words for a deployment's state stands; a superseded
# success reads inactive.
_STANDS = {"success": DONE, "inactive": DONE, "failure": FAILED, "error": FAILED}
# The page a playbook is adopted on, as its refusal names it.
PLAYBOOKS: Final = "Playbooks"
# What a merge hands on where its commit changes a setup, which goes on to release its app (``setups_of``).
SETUPS: Final = "setups"


def releases_apps(manifest: AdoptedProcedure) -> bool:
    """Whether ``manifest`` applies app updates: it fixes one, and takes the commit to apply."""

    return UPDATE in manifest.fixes and REVISION in manifest.input_type.model_fields


def sets_up_apps(manifest: AdoptedProcedure) -> bool:
    """Whether ``manifest`` sets up what the apps of its repository stand on:
    it previews each head, and its paths take a file in the folder of one."""

    return manifest.previews_head and any(selects(manifest.paths, path) for path in _app_files())


@projected
def _app_files() -> frozenset[str]:
    """Each file in the folder of an app the playbooks' repository holds, as its newest scan read it."""

    scan = scan_result()
    held = repository_for(scan.repository) if scan is not None and scan.repository else None
    folders = tuple(f"{PurePosixPath(path).parent}/" for path in (held.compose if held is not None else ()))
    return frozenset(
        each["path"] for each in (scan.files if scan is not None else ()) if each["path"].startswith(folders)
    )


def setups_of(repository: str, files: Iterable[str]) -> list[str]:
    """Each playbook a change of ``files`` in ``repository`` has set the
    machines up again (``sets_up_apps``) before its apps are released."""

    if (scan := scan_result()) is None or scan.repository != repository:
        return []
    setups = [manifest for manifest in operation_registry().values() if sets_up_apps(manifest)]
    return [each.id for each in setups if any(selects(each.paths, path) for path in files)]


def files_released(folder: str, before: str, after: str) -> tuple[str, ...] | None:
    """What a release of the app in ``folder`` at ``after`` reads anew since
    ``before``, as the two commits' scans hold it (``files_read``)."""

    setups = [manifest.paths for manifest in operation_registry().values() if sets_up_apps(manifest)]
    return files_read(folder, scanned_files(before), scanned_files(after), setups)


def applier(catalog: Mapping[str, AdoptedProcedure] | None = None) -> AdoptedProcedure:
    """The one playbook that applies a merged app update, of those adopted
    now or of ``catalog``: it fixes an image update and takes the commit to
    apply. Refused for none, and for more than one, which HQ never chooses between."""

    playbooks = operation_registry() if catalog is None else catalog
    found = [manifest for manifest in playbooks.values() if releases_apps(manifest)]
    if not found:
        raise PolicyError(f"No adopted playbook applies app updates. Adopt one on {PLAYBOOKS}.")
    if len(found) > 1:
        raise PolicyError(
            f"{counted(len(found), 'adopted playbook applies', 'adopted playbooks apply')} an app update. Adopt only one."
        )
    return found[0]


def applier_for(consented: Consented) -> AdoptedProcedure:
    """The playbook that applies an app update (``applier``), refused unless the person who consented may run it."""

    manifest = applier()
    may_run(manifest, consent(consented).principal)
    return manifest


def still_approved(asked: OperationRequest, onto: str) -> tuple[AdoptedProcedure, tuple[str, ...]]:
    """The playbook ``asked`` hands on (``handed``) and the machines it runs
    on, refused where it was adopted anew since the approval, where a release
    at ``onto`` would apply a commit that did not name, or where the approver
    may not run it now. Its queueing asks whether it can run there."""

    fixed = handed(asked)
    if outdated(fixed):
        raise PolicyError(CHANGED)
    manifest, hosts = operation_registry()[str(fixed["operation"])], tuple(map(str, fixed["hosts"]))
    if not set(named_on(hosts, onto)) <= set(fixed["commits"]):
        raise PolicyError("New commits since approval. Request it again.")
    may_run(manifest, held_now(acting_for(asked)))
    return manifest, hosts


def binding(manifest: AdoptedProcedure, hosts: tuple[str, ...]) -> dict[str, Any]:
    """The playbook as approved and the machines it runs on, which a run binds."""

    return {"operation": manifest.id, "revision": manifest.revision, "hosts": list(hosts)}


def _parameters(manifest: AdoptedProcedure, revision: str) -> dict[str, Any]:
    """What ``manifest`` is run with: GitHub's commit ``revision``, refused
    where it is none, since a playbook's own input may take any text."""

    if not _COMMIT.fullmatch(revision):
        raise PolicyError("GitHub reported no commit to apply, so nothing ran.")
    try:
        return manifest.input_type.model_validate({REVISION: revision}).model_dump(mode="json")
    except ValidationError as refused:
        raise PolicyError("The playbook rejected the commit. Nothing ran.") from refused


def run_input(manifest: AdoptedProcedure, revision: str, hosts: tuple[str, ...]) -> dict[str, Any]:
    """What a run of ``manifest`` at ``revision`` on ``hosts`` is queued with."""

    return {**binding(manifest, hosts), "parameters": _parameters(manifest, revision)}


def carries(hosts: Iterable[str], revision: str) -> dict[str, dict[str, Any]]:
    """The commits a release at ``revision`` applies on ``hosts``, as they stand now (``carried_by``)."""

    runs = frozenset(managed.app for _item, managed in managed_containers())
    return carried_by(hosts, revision, repositories().values(), pulls(), HISTORY_KEPT, runs)


def named_on(hosts: Iterable[str], revision: str) -> list[str]:
    """Each commit a release at ``revision`` applies, a line for each app of
    each of ``hosts``, as one step hands them to the next."""

    return [f"{host} {line}" for host in hosts for line in commit_lines(carries((host,), revision))]


@projected
def under_way() -> frozenset[str]:
    """Each commit a release under way applies, in ``named_on``'s lines."""

    keys = [resource_key(manifest.id) for manifest in operation_registry().values() if releases_apps(manifest)]
    runs = OperationRequest.objects.filter(resource__key__in=keys, state__in=UNENDED).exclude(input__has_key=CHECK)
    return frozenset(
        line
        for asked in runs.values_list("input", flat=True)
        for line in named_on(asked.get("hosts") or (), str((asked.get("parameters") or {}).get(REVISION, "")))
    )


def released_after(
    setup: AdoptedProcedure, revision: str, adoption: Adoption | None = None
) -> tuple[AdoptedProcedure, tuple[str, ...]] | None:
    """The one playbook that releases apps, as ``adoption`` leaves it, and
    each machine ``setup`` hands it at ``revision``: one it runs on that runs an
    app of the repository ``revision`` is of. None where ``setup`` is none apps
    stand on (``sets_up_apps``), or no one playbook releases them."""

    if not sets_up_apps(setup):
        return None
    try:
        manifest = applier(adoption.catalog if adoption is not None else None)
    except PolicyError:
        return None
    holding = {name for name, each in repositories().items() if any(revision == at["sha"] for at in each.history)}
    hosts = {
        normalized_hostname(item.machine.name)
        for item, managed in managed_containers()
        if managed.repository in holding
    }
    return manifest, tuple(host for host in sorted(hosts) if manifest.admits(MACHINE_KIND, host))


def release_of(setup: AdoptedProcedure, revision: str, adoption: Adoption | None = None) -> dict[str, Any]:
    """The release that follows a run of ``setup`` at ``revision``, as its
    approval binds it with its ``adoption`` (``released_after``): what it
    applies on each machine, where that is something or HQ cannot tell. {} for none."""

    if (after := released_after(setup, revision, adoption)) is None:
        return {}
    manifest, hosts = after
    found = {host: carries((host,), revision) for host in hosts}
    # A machine whose every app is past the revision has nothing to release.
    found = {host: carried for host, carried in found.items() if carried.keys() - {UNDOES}}
    return {**binding(manifest, tuple(found)), "commits": found} if found else {}


def release_after(asked: OperationRequest, revision: str, *, once: str, onto: str) -> dict[str, str]:
    """Queue the release at ``revision`` that ``asked`` hands on, once for
    ``once``, while it is ``still_approved`` onto ``onto``."""

    manifest, hosts = still_approved(asked, onto)
    bound = run_input(manifest, revision, hosts)
    return {"run": str(queue_follow_up(manifest, bound, asked=asked, once=once).pk)}


def released_since(asked: OperationRequest, revision: str) -> OperationRequest | None:
    """The later run that applied every commit the release ``asked`` hands on
    names, where that release did not; None while one is left to apply."""

    fixed = handed(asked)
    if set(named_on(fixed["hosts"], revision)) & set(fixed["commits"]):
        return None
    runs = OperationRequest.objects.filter(
        resource__key=resource_key(str(fixed["operation"])),
        state=OperationRequest.State.SUCCEEDED,
        completed_at__gt=asked.completed_at,
    )
    return runs.exclude(input__has_key=CHECK).order_by("completed_at").last()


def after_setup(run: OperationRequest) -> dict[str, Any]:
    """What a run of a playbook that sets machines up starts, once it
    succeeded with its playbook as adopted then: the release its approval
    named, and the adoption it named, which the release is queued within, by
    the playbook that adopts and before the reads that asks for; the load of
    each Caddyfile it let through, whose turn comes after that release; and what
    that release starts (``after_apply``). A preview of one starts its apply
    where that waits for no one (``SequenceSpec.on_preview``), and where it found
    nothing to change, the releases that waited for it (``_release_unchanged``)."""

    if run.completed_at is not None:
        settled()
    asked = run.input or {}
    if CHECK in asked:
        _release_unchanged(run)
        return next((ran for spec in declared() if spec.on_preview and (ran := spec.on_preview(run))), {})
    if (manifest := manifest_of(asked)) is not None and releases_apps(manifest):
        return after_apply(run)
    named = handed(run)
    if not named or run.state != OperationRequest.State.SUCCEEDED:
        return {}
    if outdated(asked):
        raise PolicyError(CHANGED)
    if (run.result or {}).get(HEARD_LATE):
        raise PolicyError("The run timed out before it reported.")
    said: dict[str, Any] = {}

    def release() -> None:
        """Queue it, or say why not, which takes nothing back of the adoption around it."""

        if "operation" not in named:
            return
        revision = str(asked["parameters"][REVISION])
        try:
            with transaction.atomic():
                said.update(release_after(run, revision, once=f"release:{run.pk}", onto=revision))
                _releases_merged(revision, said)
        except HostRefusal as refused:
            said[REFUSED] = str(refused)

    def hand_on() -> None:
        release()
        if "caddyfiles" in named:
            said[LOADS] = with_setup().starts(run, named["caddyfiles"])

    if "digest" in named:
        said["adopted"] = adopt_approved(run, named, first=hand_on)
    else:
        hand_on()
    return said


def _releases_merged(revision: str, said: Mapping[str, Any]) -> None:
    """Keep the release ``said`` at ``revision`` on each merge that left its app to it (``SETUPS``)."""

    for _row, merge in _left_to_setups(revision):
        go_on(merge, said)


def _left_to_setups(revision: str) -> Iterator[tuple[WorkflowInstance, OperationRequest]]:
    """Each merge ``revision`` holds that left its release to a setup, in its update's way."""

    for row in MOVES.open().values():
        merge = next((each for each in row.runs if made_by(each) and handed(each).get(SETUPS)), None)
        if merge is not None and holds(revision, made_by(merge)):
            yield row, merge


def _release_unchanged(preview: OperationRequest) -> None:
    """Release each merge that waited for a setup once ``preview`` finds that
    one nothing to change and none is left (``set_up_for``): what its own
    approval handed on, as a merge that changes no setup goes on to it."""

    ended = preview.state == OperationRequest.State.SUCCEEDED and not (preview.result or {}).get(HEARD_LATE)
    asked = preview.input or {}
    if not ended or outdated(asked) or replaced(preview) or not isinstance(told(preview), InSync):
        return
    for row, merge in _left_to_setups(str((asked.get("parameters") or {}).get(REVISION, ""))):
        fixed, made = handed(merge), made_by(merge)
        waits = merge == row.runs[0] and not released_by(merge)
        # One released by a later run already has nothing left to apply.
        if (
            waits
            and all(set_up_for(setup, fixed["hosts"], made) for setup in fixed[SETUPS])
            and carries(fixed["hosts"], made).keys() - {UNDOES}
        ):
            carry_on(merge, release_merged)


def after_apply(run: OperationRequest) -> dict[str, Any]:
    """What an apply starts: its deployment on each machine, under way as it
    begins and as it went once it ended."""

    if run.completed_at is None:
        return ask_deployment(run)
    succeeded = run.state == OperationRequest.State.SUCCEEDED
    return ask_deployment(run, pulls_applied(stated(run.result or {})) if succeeded else ())


# How many runs are taken from the database at a time: a machine's newest pull names every
# app it releases, so the first few answer for each app but one that keeps failing.
_READ: Final = 10


@projected
def pulls() -> Pulls:
    """What the runs of the playbooks that apply or read an app update last
    stated of each machine's pulls, newest first, no further back than answers
    for each app a container is of and each its machine releases."""

    keys = [
        resource_key(manifest.id)
        for manifest in operation_registry().values()
        if REVISION in manifest.input_type.model_fields and UPDATE in (*manifest.fixes, *manifest.investigates)
    ]
    unanswered = {
        (normalized_hostname(item.machine.name), managed.app)
        for item, managed in (managed_containers() if keys else ())
    }
    released: dict[tuple[str, str], str] = {}
    releases: dict[str, frozenset[str] | None] = {}
    for revision, readings in _stated(keys) if unanswered else ():
        for host, kinds in readings.items():
            if host not in releases and (receipt := receipt_in(kinds.get(RECEIPT) or ())) is not None:
                releases[host] = receipt.releases
                if receipt.releases is not None:
                    unanswered = {each for each in unanswered if each[0] != host}
                    unanswered |= {(host, app) for app in receipt.releases} - released.keys()
            for app, done in released_apps(kinds.get(PULLED) or ()).items():
                if done:
                    released.setdefault((host, app), revision)
                    unanswered.discard((host, app))
        if not unanswered:
            break
    return Pulls(released, {host: apps for host, apps in releases.items() if apps is not None})


def _stated(keys: list[str]) -> Iterator[tuple[str, Mapping[str, Mapping[str, Any]]]]:
    """The revision and the readings of each run of the playbooks ``keys``
    that stated some, newest first."""

    runs = (
        OperationRequest.objects.filter(
            action=OperationRequest.Action.RUN, resource__key__in=keys, result__stated__has_key="readings"
        )
        .order_by("-created_at", "-id")
        .values_list(f"input__parameters__{REVISION}", "result__stated__readings")
    )
    return ((str(revision or ""), readings or {}) for revision, readings in runs.iterator(chunk_size=_READ))


def applied_at(machine: str, app: str) -> str:
    """The revision ``machine`` last released ``app`` at, however the run that
    did ended, or "" where none has."""

    return pulls().released.get((normalized_hostname(machine), app), "")


def _applied(run: OperationRequest) -> tuple[str, str, tuple[str, ...]]:
    """The repository, the commit and the machines of an apply's run; the
    repository is "" for an apply of no app update."""

    asked = run.input or {}
    sha = str((asked.get("parameters") or {}).get(REVISION) or "")
    return named_by(run).get("repository", ""), sha, tuple(str(host) for host in asked.get("hosts") or ())


def ask_deployment(run: OperationRequest, applied: Collection[str] | None = None) -> dict[str, Any]:
    """Write each machine's deployment of the apply ``run``, under way until it
    ended and then a success on the machines it ``applied`` on alone, and
    queue its reconcile as the run's own next step, once per change: what was
    asked, by each declaration's key."""

    repository, sha, hosts = _applied(run)
    if not repository:
        return {}
    acting = acting_for(run)
    log = site_url(run_url(str(run.pk)))
    keys = []
    for host in hosts:
        ended: GitHubDeploymentState = "success" if host in (applied or ()) else "failure"
        state = "in_progress" if applied is None else ended
        spec = {"repository": repository, "environment": host, "sha": sha, "run": str(run.pk)}
        try:
            spec = GitHubDeploymentSpec.model_validate({**spec, "state": state, "log_url": log}).model_dump()
        except ValidationError as refused:
            raise PolicyError(UNNAMED) from refused
        save = partial(save_carried, principal=acting)
        resource, _ = declare_one(DEPLOYMENT_KIND, spec, save)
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
    held = repository_for(repository)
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
        elif (ask := _asks(run).get(host)) is not None:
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
    by machine: the reconciles queued in its chain (``ask_deployment``)."""

    runs = beside(run)

    def made() -> list[OperationRequest]:
        asked = reduce(or_, (queued_with(each.traceparent) for each in runs if each.action == run.action))
        kept = OperationRequest.objects.filter(
            asked, action=OperationRequest.Action.RECONCILE, resource__kind=DEPLOYMENT_KIND
        )
        return list(kept.select_related("resource").order_by("created_at"))

    chain = chain_of(run.traceparent)
    found = read_once(f"app_release_runs.asks.{runs[0].pk}", made)
    own = (each for each in found if chain and chain_of(each.traceparent) == chain)
    return {str(each.resource.spec.get("environment") or ""): each for each in own if each.resource is not None}
