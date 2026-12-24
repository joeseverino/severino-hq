from contextlib import ExitStack
from unittest import mock

from django.utils import timezone

from hq.domains.control_plane.models import OperationRequest
from hq.platform.core.testing import declare

from ..procedures import APP, AT_REVISION, manifest
from . import Example, Examples, Raised, on

PLAYBOOK = "example.host_apply"
HEAD = "a" * 40


def previewed(changed: int, *, machine: str = APP, outdated: bool = False) -> Example:
    """A playbook that previews each head, whose preview at the head passed,
    saying ``changed`` tasks would change on ``machine``, of the playbook as
    adopted now unless ``outdated``. It runs on ``APP`` alone."""

    def given() -> ExitStack:
        from ...automation_runs import resource_key
        from ...automation_sources import head_flow
        from ...instances import file_in

        adopted = manifest(id=PLAYBOOK, inputs=AT_REVISION, hosts=(APP,), previews_head=True)
        record = declare(resource_key(PLAYBOOK), "automation.operation", {"operation": PLAYBOOK})
        preview = OperationRequest.objects.create(
            resource=record,
            action=OperationRequest.Action.RUN,
            idempotency_key="example-preview",
            state=OperationRequest.State.SUCCEEDED,
            completed_at=timezone.now(),
            input={
                "operation": PLAYBOOK,
                "revision": HEAD if outdated else adopted.revision,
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
        file_in(preview, head_flow(adopted, preview.input))
        stack = ExitStack()
        for name, value in (
            ("automation_sources.operation_registry", {PLAYBOOK: adopted}),
            ("automation_verdict.operation_registry", {PLAYBOOK: adopted}),
            ("automation_runs.operation_registry", {PLAYBOOK: adopted}),
            ("automation_sources.source_head", HEAD),
        ):
            stack.enter_context(mock.patch(f"hq.platform.application.{name}", return_value=value))
        return stack

    return Example(
        given=given,
        raises=(Raised(on(PLAYBOOK, "Approve")),) if (changed or machine != APP) and not outdated else (),
    )


EXAMPLES = (
    Examples(
        "head-change-waits",
        # Its preview says a task would change, or tells of another machine and not its own: the apply is yours to approve.
        fires=(previewed(2), previewed(0, machine="example-other")),
        # Nothing would change, or its playbook was adopted anew since: nothing waits on anyone.
        quiet=(previewed(0), previewed(2, outdated=True)),
    ),
)
