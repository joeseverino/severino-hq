"""What a restore settles in the archive's database before HQ starts on it (``release --restored``)."""

from django.contrib.sessions.models import Session
from django.db import transaction

from hq.domains.control_plane.models import UNENDED, OperationRequest, ReadRequest
from hq.platform.core.models import AuditLog

from .agent_access import pause_agents
from .app_update_open import refuse_fixes
from .moments import when_exact
from .resource_operations import end
from .run_outcome import OUTCOME, Ending, ended_as
from .ui import counted

RESTORED = "HQ was restored from a backup"


def last_act() -> str:
    """When the archive's last recorded act was. Asked before the database is migrated, which may record more."""

    at = AuditLog.objects.values_list("created_at", flat=True).order_by("-created_at").first()
    return when_exact(at) if at else "an unknown moment"


@transaction.atomic
def settle() -> str:
    """End what the archive held waiting or under way, and let in no agent or
    session it did, which HQ may have shut out since. Says how much it ended."""

    ended = 0
    # One at a time: a run that had begun may ask its next step as it ends.
    while operation := OperationRequest.objects.filter(state__in=UNENDED).order_by("created_at", "pk").first():
        end(operation, OperationRequest.State.CANCELLED, {OUTCOME: ended_as(Ending.CANCELLED, message=RESTORED)})
        ended += 1
    refuse_fixes(RESTORED)
    ReadRequest.objects.all().delete()
    pause_agents(paused=True)
    Session.objects.all().delete()
    return counted(ended, "piece of work", "pieces of work")
