from . import Example, Examples

OIDC = "hq.platform.core.oidc.HQOIDCAuthenticationBackend"
ALLOWS_ALL = '{"acls": [{"action": "accept", "src": ["*"], "dst": ["*:*"]}]}'

EXAMPLES = (
    Examples(
        "security-check-unmet",
        # Under advanced security checks, each check an HQ with nothing set up does not meet.
        fires=(
            Example(settings={"SEVERINO_POSTURE": "advanced"}, raises=("Password sign-in is installed",)),
            # A policy written in the older form that lets every device reach every other.
            Example(
                readings={"tailscale.policy": ({"record": "policy", "grants": [], "document": ALLOWS_ALL},)},
                settings={"SEVERINO_POSTURE": "advanced", "AUTHENTICATION_BACKENDS": [OIDC]},
                raises=("The tailnet policy lets every device reach every device",),
            ),
        ),
        # Otherwise an unmet check is an open item on its page, and no finding.
        quiet=(
            Example(settings={"SEVERINO_POSTURE": ""}),
            # Single sign-on alone meets the sign-in check.
            Example(settings={"SEVERINO_POSTURE": "advanced", "AUTHENTICATION_BACKENDS": [OIDC]}),
        ),
    ),
)
