from datetime import timedelta

from hq.platform.core.testing import declare

from ....tone import Tone
from .. import AT, Example, Examples, Raised, Says, on

ZONE = "cloudflare.zone"


def a_declared_zone() -> None:
    declare("example-zone", ZONE, {"zone": "example.com", "connection_ref": "example-dns"})


def registered(days: int, *, auto_renew: bool = False, raises: tuple[Says, ...] = ()) -> Example:
    """A declared zone whose registrar says it runs out in ``days``, a UTC day as a registrar writes it."""

    record = {
        "zone": "example.com",
        "connection_ref": "example-dns",
        "registration": {
            "expires_at": (AT + timedelta(days=days)).date().isoformat(),
            "auto_renew": auto_renew,
            "registrar": "Example Registrar",
        },
    }
    return Example(readings={ZONE: (record,)}, given=a_declared_zone, raises=raises)


EXAMPLES = (
    Examples(
        "registration-lapsing",
        fires=(
            registered(
                40,
                raises=(
                    Raised(on("example.com", "Expires in 40\xa0days and will not renew"), severity=Tone.ATTENTION),
                ),
            ),
            # Serious inside a month.
            registered(10, raises=(on("example.com", "Expires in 10\xa0days and will not renew"),)),
        ),
        quiet=(
            # Every domain expires every year: with auto-renew on that is a calendar.
            registered(40, auto_renew=True),
            registered(200),
        ),
    ),
)
