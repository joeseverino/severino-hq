from hq.domains.control_plane.provider_adapters.contracts import CREDENTIAL_REFUSAL
from hq.platform.core.testing import connection, declare

from ....findings.steps import Do
from ....report_testing import certificate_served, report_connections
from ....tone import Tone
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
OLDER = "the receiver is older than HQ needs: install the receiver of release hq-edge-v8 or later"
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


def adguard(detail: str, failure: str) -> None:
    """An AdGuard connection whose last probe failed for ``failure``."""

    report_connections(
        [
            {
                "connection_ref": "example-adguard",
                "provider": "adguard",
                "endpoint": "https://dns.example.com",
                "ok": False,
                "detail": detail,
                "failure": failure,
            }
        ],
        controller_id="example-controller",
    )


def signed_in() -> None:
    """A connection whose address answered with a sign-in page, not the API."""

    adguard("The address answered with a sign-in page at sso.example.com, not the API.", "address")


def certificate(
    *consumers: dict,
    claim: str = "",
    gist: str | None = None,
    severity: Tone | None = None,
    presses=(RECONCILE,),
    serves=(),
    readings=None,
) -> Example:
    """A certificate whose last apply could not check ``consumers``, and read
    those that ``serves`` names serving the right one, which says ``claim``."""

    read = [{"consumer": each, "domain": f"{each}.example.com", "matches_expected": True} for each in serves]

    def given() -> None:
        managed("tls.certificate")
        declare("a-certificate", "tls.certificate", status=certificate_served(consumers=read, unreachable=consumers))

    return Example(
        readings=readings or {},
        given=given,
        raises=(Raised((f"a-certificate: {claim}", claim), gist=gist, severity=severity, presses=presses),)
        if claim
        else (),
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
                given=lambda: adguard("Provider request failed: URLError.", "network"),
                raises=(
                    Raised(
                        on("AdGuard Home", "Not answering"),
                        steps=(
                            Do(
                                "Check that dns.example.com is up and the controller can reach it",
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
                        evidence=(("Error", BLOCKED[0]), ("Response", BLOCKED[1]), ("Last checked", "just now")),
                    ),
                ),
            ),
            # An address that is not the API is said to be one.
            Example(
                given=signed_in,
                raises=(on("AdGuard Home", "The address is not AdGuard Home's API"), LEFT_OUT),
            ),
            # A provider with one address of its own is asked for none.
            Example(
                given=lambda: connection(
                    "cloudflare_api", "example-cf", reachable=False, detail="A web page.", failure="address"
                ),
                raises=(
                    Raised(
                        on("Cloudflare API", "The address is not Cloudflare API's API"),
                        steps=(Do("Open the connection and fix what its error says.", label="Fix connection"),),
                    ),
                ),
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
            # Servers too old to be asked, whose every site serves the right one: said once, and nothing urgent.
            certificate(
                {"consumer": "edge-caddy", "reason": OLDER},
                {"consumer": "server-caddy", "reason": OLDER},
                serves=("edge-caddy", "server-caddy"),
                claim="Could not check it on edge-caddy and server-caddy",
                gist="The receiver is older than HQ needs: install the receiver of release hq-edge-v8 or later.",
                severity=Tone.ATTENTION,
            ),
            # One that did not answer at all may serve any.
            certificate(
                {"consumer": "edge-caddy", "reason": "timed out"},
                {"consumer": "edge-caddy", "domain": "app.example.com"},
                claim="Could not check it on edge-caddy",
                gist="Timed out.",
                severity=Tone.SERIOUS,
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
