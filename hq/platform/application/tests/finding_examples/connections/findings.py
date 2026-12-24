from hq.domains.control_plane.provider_adapters.contracts import CREDENTIAL_REFUSAL
from hq.platform.core.testing import connection, declare

from ....findings.steps import Do
from ....report_testing import certificate_served, report_connections
from .. import Example, Examples, Raised, Says, managed, on, stored
from ..restart_flow import OUT_OF_DATE

OPERATOR = "someone@example.test"
# HQ's machine, which took the reading, and an edge that admits it on 80 alone.
TAILNET = {
    "tailscale.device": (
        {"name": "a-controller", "user": OPERATOR, "addresses": ["100.64.0.1"], "self": True},
        {
            "name": "an-edge",
            "addresses": ["100.64.0.2"],
            "reach": [{"port": 80, "who": [OPERATOR], "rules": []}, {"port": 443, "who": ["tag:admin"], "rules": []}],
        },
    )
}
RECONCILE = "infrastructure.resource.reconcile"
# A refused credential as the controller reports it: HQ's sentence, the provider's words behind it.
BLOCKED = (
    "Cloudflare refused HQ's credential",
    "HTTP 403: Cannot use the access token from location: 192.0.2.1",
)
# The controller every estate has, which the report under test leaves out.
LEFT_OUT = on("Tailscale", "No longer reported")


def ssh(*, reachable: bool, raises: tuple[Says, ...] = ()) -> Example:
    failed = {} if reachable else {"detail": "Timed out", "failure": "network"}
    return Example(
        given=lambda: connection("ssh", "example-ssh", endpoint="192.0.2.9:22", reachable=reachable, **failed),
        raises=raises,
    )


def npm(detail: str, failure: str) -> None:
    """A Nginx Proxy Manager connection whose last probe failed for ``failure``."""

    report_connections(
        [
            {
                "connection_ref": "example-npm",
                "provider": "npm",
                "endpoint": "https://proxy.example.com",
                "ok": False,
                "detail": detail,
                "failure": failure,
            }
        ],
        controller_id="example-controller",
    )


def signed_in() -> None:
    """A connection whose address answered with a sign-in page, not the API."""

    npm("The address answered with a sign-in page at sso.example.com, not the API.", "address")


def certificate(*consumers: dict, claim: str = "", presses=(RECONCILE,), readings=None) -> Example:
    """A certificate whose last sweep could not reach ``consumers``, which says ``claim``."""

    def given() -> None:
        managed("tls.certificate")
        declare("a-certificate", "tls.certificate", status=certificate_served(unreachable=consumers))

    return Example(
        readings=readings or {},
        given=given,
        raises=(Raised((f"a-certificate: {claim}", claim), presses=presses),) if claim else (),
    )


EXAMPLES = (
    Examples(
        "connection-not-answering",
        fires=(
            # A probe that got no answer asks to check the machine it named.
            ssh(
                reachable=False,
                raises=(
                    Raised(
                        on("SSH", "Not answering"),
                        steps=(
                            Do(
                                "Check that 192.0.2.9 is up and the controller can reach it",
                                label="Check service",
                            ),
                        ),
                    ),
                ),
            ),
            Example(
                given=lambda: npm("Provider request failed: URLError.", "network"),
                raises=(
                    Raised(
                        on("Nginx Proxy Manager", "Not answering"),
                        steps=(
                            Do(
                                "Check that proxy.example.com is up and the controller can reach it",
                                label="Check service",
                            ),
                        ),
                    ),
                    LEFT_OUT,
                ),
            ),
            # One that answers, whose reading failed until its last answer was out of date.
            Example(
                readings={"cloudflare.alert": stored(age=OUT_OF_DATE, reachable=False, error="unreachable")},
                given=lambda: connection("cloudflare_api", "example-cf"),
                raises=(Raised(on("Cloudflare API", "Read failed"), presses=("infrastructure.controller.refresh",)),),
            ),
            # A credential refused says refused, the provider's words with its evidence.
            Example(
                readings={
                    "cloudflare.alert": stored(
                        reachable=False, refusal=CREDENTIAL_REFUSAL, error=BLOCKED[0], detail=BLOCKED[1]
                    )
                },
                given=lambda: connection("cloudflare_api", "example-cf"),
                raises=(
                    Raised(
                        on("Cloudflare API", "Credential refused"),
                        evidence=(("Error", BLOCKED[0]), ("Said", BLOCKED[1]), ("Last checked", "just now")),
                    ),
                ),
            ),
            # An address that is not the API is said to be one.
            Example(
                given=signed_in,
                raises=(on("Nginx Proxy Manager", "The address is not Nginx Proxy Manager's API"), LEFT_OUT),
            ),
        ),
        quiet=(ssh(reachable=True),),
    ),
    Examples(
        "unreachable-consumer",
        fires=(
            certificate({"domain": "health.example.com"}, claim="Could not check it on health.example.com"),
            # Every name it could not read, since each is a place it may be stale.
            certificate(
                {"domain": "one.example.com"},
                {"domain": "two.example.com"},
                {"domain": "three.example.com"},
                claim="Could not check it in 3 places",
            ),
            # The tailnet refusing the path is offered the amendment to it.
            certificate(
                {"domain": "app.example.com", "endpoint": "100.64.0.2", "port": "443"},
                readings=TAILNET,
                claim="Could not check it on app.example.com",
                presses=("tailnet.reach.allow", RECONCILE),
            ),
            # A path the policy admits is not sent at the policy.
            certificate(
                {"domain": "app.example.com", "endpoint": "100.64.0.2", "port": "80"},
                readings=TAILNET,
                claim="Could not check it on app.example.com",
            ),
        ),
        quiet=(certificate(),),
    ),
)
