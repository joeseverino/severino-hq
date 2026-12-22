from datetime import timedelta

from hq.domains.control_plane.provider_adapters.tls import CERTIFICATE_KIND
from hq.platform.core.testing import declare

from ...decisions import Doing
from ...report_testing import certificate_served
from ...tone import Tone
from . import AT, Example, Examples, Raised, managed, on

CERTIFICATE = "wildcard-example-com"
# What the map names it by: the name declared for it, apart from its key.
NAMED = "example-wildcard"


def expiring(days: float, *faults: tuple[str, str]) -> Example:
    """The certificate HQ issues, ``days`` from expiring, renewed 30 days
    before it does, holding a ``Degraded`` condition for each of ``faults``,
    its reason and message."""

    expires = (AT + timedelta(days=days, hours=12)).isoformat()
    spec = {"certificate_name": NAMED, "domains": ["*.example.com"], "renewal_window_days": 30}
    conditions = [{"type": "Degraded", "status": True, "reason": reason, "message": said} for reason, said in faults]

    def given() -> None:
        managed(CERTIFICATE_KIND)
        declare(
            CERTIFICATE, CERTIFICATE_KIND, spec, status=certificate_served(not_after=expires), conditions=conditions
        )

    return Example(given=given)


def raising(example: Example, claim: str, **said) -> Example:
    return Example(given=example.given, raises=(Raised(on(NAMED, claim), **said),))


EXAMPLES = (
    Examples(
        "certificate-renewal",
        fires=(
            # Inside its window HQ renews it on its own, so it waits, offering nothing.
            raising(expiring(20), "Renewal due", asks=Doing.WAITING),
            # Inside a week of expiry, it has not run: the person renews it.
            raising(expiring(5), "Renewal not run", severity=Tone.SERIOUS, presses=("certificate.renew",)),
        ),
        # Before its window opens, it waits for it.
        quiet=(expiring(60),),
    ),
)
