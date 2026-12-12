from hq.domains.control_plane.credential_reads import credential_permissions
from hq.platform.core.testing import connection

from . import Example, Examples

OIDC = "hq.platform.core.oidc.HQOIDCAuthenticationBackend"
ADVANCED = {"SEVERINO_POSTURE": "advanced", "AUTHENTICATION_BACKENDS": [OIDC]}


def token(*beyond: str, raises: tuple[str, ...] = ()) -> Example:
    """Under Advanced HQ posture, a Cloudflare connection whose token grants
    what HQ asks of it and ``beyond`` it, as Token Details names each."""

    granted = [*(name.api for name in credential_permissions("cloudflare_api")), *beyond]
    record = {"connection_ref": "example-api", "id": "0123456789abcdef", "status": "active", "granted": granted}
    return Example(
        settings=ADVANCED,
        readings={"cloudflare.api_token": (record,)},
        given=lambda: connection("cloudflare_api", "example-api"),
        raises=raises,
    )


EXAMPLES = (
    Examples(
        "posture-unmet",
        # Under Advanced HQ posture, each check an HQ with nothing set up does
        # not meet, and a token granted a write HQ does not use.
        fires=(
            Example(settings={"SEVERINO_POSTURE": "advanced"}, raises=("Password sign-in is installed",)),
            token("Zone Settings Write (zone)", raises=("A token lacks a permission or reaches further than it must",)),
        ),
        # Otherwise an unmet check is an open item on its page, and no finding.
        quiet=(
            Example(settings={"SEVERINO_POSTURE": ""}),
            # Single sign-on alone meets the sign-in check.
            Example(settings=ADVANCED),
            # A read beyond what HQ asks costs nothing to hold.
            token("Billing Read (account)"),
        ),
    ),
)
