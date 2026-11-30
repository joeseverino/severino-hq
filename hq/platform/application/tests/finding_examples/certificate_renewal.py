from datetime import timedelta

from hq.domains.control_plane.provider_adapters.tls import CERTIFICATE_KIND
from hq.platform.core.testing import declare

from ...tone import Tone
from . import AT, Example, Examples, Raised, on

CERTIFICATE = "wildcard-example-com"
# What the map names it by: the names it is issued for.
NAMED = "*.example.com"


def expiring(days: float, *faults: tuple[str, str]) -> Example:
    """The certificate HQ issues, ``days`` from expiring, renewed 30 days
    before it does, holding a ``Degraded`` condition for each of ``faults``,
    its reason and message."""

    expires = (AT + timedelta(days=days, hours=12)).isoformat()
    spec = {"certificate_name": CERTIFICATE, "domains": [NAMED], "renewal_window_days": 30}
    conditions = [{"type": "Degraded", "status": True, "reason": reason, "message": said} for reason, said in faults]
    return Example(
        given=lambda: declare(CERTIFICATE, CERTIFICATE_KIND, spec, status={"not_after": expires}, conditions=conditions)
    )


def raising(example: Example, claim: str, **said) -> Example:
    return Example(given=example.given, raises=(Raised(on(NAMED, claim), presses=("certificate.renew",), **said),))


EXAMPLES = (
    Examples(
        "certificate-renewal",
        fires=(
            # Inside its window, the renewal is the person's to ask for.
            raising(expiring(20), "Renewal due"),
            # Inside a week of expiry, it has not run.
            raising(expiring(5), "Renewal not run", severity=Tone.SERIOUS),
        ),
        # Before its window opens, it waits for it.
        quiet=(expiring(60),),
    ),
)
