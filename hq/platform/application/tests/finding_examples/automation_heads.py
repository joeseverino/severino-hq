from contextlib import ExitStack

from django.utils import timezone

from hq.domains.control_plane.models import OperationRequest
from hq.domains.control_plane.playbook_models import AdoptedCatalog
from hq.platform.core.testing import declare

from ... import automation_adoption
from ...automation_runs import APPLY, REJECT
from ...head_moves import PREVIEW
from ...head_moves_testing import branch_read, move, ran_at
from ..procedures import APP, AT_REVISION, SOURCE, adopted, catalog, manifest, reported, scan_found
from . import Example, Examples, Raised, answering, on

PLAYBOOK = "example.host_apply"
HEAD, ROOT = "a" * 40, "0" * 40


def previewed(changed: int, *, machine: str = APP, outdated: bool = False, adopts: bool = False) -> Example:
    """A playbook that previews each head, whose preview at the head passed,
    saying ``changed`` tasks would change on ``machine``, of the playbook as
    adopted now unless ``outdated``. It runs on ``APP`` alone. The head
    changes the playbook itself too where it ``adopts``."""

    def given() -> ExitStack:
        from ...automation_heads import head_flow
        from ...automation_runs import resource_key
        from ...automation_sources import proposal
        from ...instances import file_in

        playbook = manifest(id=PLAYBOOK, inputs=AT_REVISION, hosts=(APP,), previews_head=True)
        AdoptedCatalog.objects.create(procedures=[playbook.model_dump(mode="json")], digest="example")
        automation_adoption.catch_up()
        record = declare(resource_key(PLAYBOOK), "automation.operation", {"operation": PLAYBOOK})
        preview = OperationRequest.objects.create(
            resource=record,
            action=OperationRequest.Action.RUN,
            idempotency_key="example-preview",
            state=OperationRequest.State.SUCCEEDED,
            completed_at=timezone.now(),
            input={
                "operation": PLAYBOOK,
                "revision": HEAD if outdated else playbook.revision,
                "parameters": {"revision": HEAD},
                "hosts": [APP],
                "check": True,
            },
            result={
                "stated": {
                    "readings": {
                        APP: {
                            "host.recap": [
                                {"host": machine, "ok": 9, "changed": changed, "unreachable": 0, "failed": 0}
                            ]
                        }
                    }
                }
            },
        )
        file_in(preview, head_flow(playbook, preview.input))
        if adopts:
            moved = [{"path": playbook.playbook, "object": HEAD}]
            scan = proposal(catalog(reported(playbook), revision=HEAD, files=moved))
            scan.operation = preview
            scan.save()
        stack = answering({"automation_heads.source_head": HEAD})
        stack.callback(automation_adoption.forget)
        return stack

    changes = (changed or machine != APP) and not outdated
    step, presses = ("Apply approval", (APPLY, REJECT)) if changes else ("Adopt", (automation_adoption.ADOPT,))
    raised = Raised(on("Restart a service", step), presses=presses)
    return Example(given=given, raises=(raised,) if changes or adopts else ())


def landed(*moves: dict[str, str]) -> Example:
    """The branch's head, scanned and never previewed, each of ``moves`` made since a run of the playbook started."""

    def given() -> None:
        adopted(manifest(id=PLAYBOOK, inputs=AT_REVISION, hosts=(APP,), previews_head=True))
        ran_at(PLAYBOOK, ROOT)
        branch_read(SOURCE, HEAD, list(moves))
        scan_found(catalog(revision=HEAD))

    raised = Raised(on("Restart a service", "Preview approval"), presses=(PREVIEW,))
    return Example(given=given, raises=(raised,))


EXAMPLES = (
    Examples(
        "head-change-waits",
        # Its preview says a task would change, or tells of another machine and not its own: the apply is yours to
        # approve, once, whatever it changes of HQ's playbooks.
        fires=(previewed(2), previewed(0, machine="example-other"), previewed(2, adopts=True)),
        # Nothing would change, or its playbook was adopted anew since: nothing waits on anyone.
        quiet=(previewed(0), previewed(2, outdated=True)),
    ),
    # A push to the branch, or a merge by an account of no person HQ knows. One whose list lacks it is asked for too.
    Examples(
        "head-preview-waits",
        fires=(landed(move(ROOT, HEAD, how="push")), landed(move(ROOT, HEAD)), landed(move(HEAD, ROOT))),
        quiet=(previewed(0),),
    ),
    # Nothing is left to apply, and the head changes HQ's playbooks: that alone is yours to decide.
    Examples("head-adoption-waits", fires=(previewed(0, adopts=True),), quiet=(previewed(0),)),
)
