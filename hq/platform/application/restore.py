"""What a restore settles in the archive's database before HQ starts on it (``release --restored``)."""

from django.contrib.sessions.models import Session
from django.db import connection, transaction

from hq.domains.control_plane.models import UNENDED, OperationRequest
from hq.domains.control_plane.sealed_secret import SealedSecret
from hq.platform.core.models import AuditLog, LinkedAccount
from hq.platform.core.secrets import sealed_to

from . import reading_due
from .agent_access import pause_agents
from .app_update_open import refuse_fixes
from .moments import when_exact
from .resource_operations import end
from .run_outcome import OUTCOME, Ending, ended_as
from .ui import counted

RESTORED = "HQ was restored from a backup"


def damage() -> str:
    """What SQLite finds wrong with the archive's database, "" for one that is whole."""

    with connection.cursor() as cursor:
        cursor.execute("PRAGMA integrity_check")
        found = cursor.fetchone()[0]
    return "" if found == "ok" else found


def sealing_keys() -> list[str]:
    """The id of each controller's key a secret in the database was sealed to."""

    secrets = SealedSecret.objects.values_list("sealed", flat=True)
    grants = LinkedAccount.objects.exclude(grant="").values_list("grant", flat=True)
    return sorted({sealed_to(value) for value in (*secrets, *grants)})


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
    reading_due.forget()
    pause_agents(paused=True)
    Session.objects.all().delete()
    return counted(ended, "piece of work", "pieces of work")
