from datetime import timedelta

from hq.domains.control_plane.models import ProviderConnection
from hq.domains.control_plane.observations.r2 import BACKUP_KIND
from hq.platform.core.testing import connection

from ....findings.backup import BACKUP_UNIT
from ....findings.steps import ByHand, Why
from .. import AT, Example, Examples, Raised, Says, ago, on
from .unit import KIND as UNITS, failed, off, service

REF = "example-backups"
LATE = on("Cloudflare R2 backups", "Off-site backup is late")


def bucket(
    uploaded: timedelta | None,
    *,
    set_up: timedelta = timedelta(days=30),
    units: tuple[dict, ...] = (),
    raises: tuple[Says, ...] = (),
    manages: bool = True,
) -> Example:
    """A backup connection first reported ``set_up`` ago, whose bucket's
    newest archive arrived ``uploaded`` ago, or holds none, on a machine
    whose ``units`` were read."""

    def given() -> None:
        found = connection("r2", REF, manages=manages)
        ProviderConnection.objects.filter(pk=found.pk).update(created_at=AT - set_up)

    record = {
        "connection_ref": REF,
        "bucket": "example-backups",
        "key": "severino-hq-20260101T031500Z.tar.gz.age",
        "size_bytes": 48_213_904,
        "uploaded_at": ago(seconds=uploaded.total_seconds()).written() if uploaded else "",
        "copies": 90,
    }
    held = {UNITS: units} if units else {}
    return Example(readings={BACKUP_KIND: [record] if uploaded else [], **held}, given=given, raises=raises)


EXAMPLES = (
    Examples(
        "offsite-backup-late",
        fires=(
            bucket(timedelta(days=3), raises=(LATE,)),
            # Its job failed, or nothing starts it: that is the item, and this is said beneath it.
            bucket(timedelta(days=3), units=(failed(BACKUP_UNIT),), raises=(LATE,)),
            bucket(timedelta(days=3), units=(off(BACKUP_UNIT),), raises=(LATE,)),
            # Its bucket holds last night's, so the machine had backups, and now none is to come.
            bucket(
                timedelta(hours=9),
                units=(service(BACKUP_UNIT, condition="no"),),
                raises=(
                    Raised(
                        on("Cloudflare R2 backups", "Backups are no longer set up"),
                        steps=(ByHand("Set up backups", "sudo hq-host backup --key", Why.SUDO),),
                    ),
                ),
            ),
            bucket(None, raises=(on("Cloudflare R2 backups", "No off-site backup yet"),)),
            # Read only: the machine that keeps it is told it may upload, its secret left as it is.
            bucket(
                timedelta(days=3),
                manages=False,
                raises=(
                    Raised(
                        LATE,
                        steps=(
                            ByHand(
                                "Allow changes on HQ's machine",
                                f"sudo hq-host connect r2 connection_ref={REF} manages=yes",
                                Why.SUDO,
                            ),
                        ),
                    ),
                ),
            ),
        ),
        # Last night's copy, and a connection set up today whose first copy is still to come.
        quiet=(bucket(timedelta(hours=9)), bucket(None, set_up=timedelta(hours=6))),
    ),
)
