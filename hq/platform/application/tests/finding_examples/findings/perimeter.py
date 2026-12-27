from collections.abc import Callable

from hq.platform.core.testing import connection, declare

from ....connections.reachable import ConnectionInstance, ConnectionLink, ConnectionSpec
from ....plugin_testing import offering
from ....security import Capability
from ...test_paths import estate, record
from .. import Example, Examples, Raised, Says, on, played, visited

PERIMETER = "host.perimeter"


def an_edge() -> None:
    connection("ssh", "example-edge", endpoint="203.0.113.5:22")


def a_home_server() -> None:
    connection("ssh", "example-edge", endpoint="10.100.200.50:22")


def perimeter(raises: tuple[Says, ...] = (), *, given=an_edge, **record) -> Example:
    """The edge's perimeter as its controller tested it: shut, by default."""

    return Example(
        readings={
            PERIMETER: (
                {
                    "record": "perimeter",
                    "connection_ref": "example-edge",
                    "firewall_unit": "active",
                    "public_addresses": ["203.0.113.5"],
                    "ports_checked": [22, 80, 443],
                    "answered_publicly": [],
                    **record,
                },
            )
        },
        given=given,
        raises=raises,
    )


def an_unchecked_record() -> None:
    """A name HQ holds a DNS record of and nothing more, not checked yet."""

    spec = record("plain.example.com", "A", "203.0.113.9")
    declare("plain-example-com-a", "cloudflare.dns_record", {k: v for k, v in spec.items() if k != "connection_ref"})


def reaching(
    *hosts: str,
    measured: tuple[str, ...] = (),
    sites: Callable[[], object] | None = None,
    raises: tuple[Says, ...] = (),
) -> Example:
    """A connection that reaches ``hosts``, analytics counting visitors to
    those ``measured``, beside what ``sites`` holds."""

    def given():
        if sites:
            sites()
        visited(*measured)
        instance = ConnectionInstance(
            "one",
            "One",
            "example",
            "good",
            "Healthy",
            targets=tuple(ConnectionLink(host) for host in hosts),
            credential_model="none",
        )
        return offering(
            ConnectionSpec(
                "example.reach",
                "Reaching routes",
                "A synthetic connection family that reaches named hosts.",
                Capability.READ,
                lambda: (instance,),
            ),
            alone=True,
        )

    return Example(given=given, raises=raises)


EXAMPLES = (
    Examples(
        "perimeter-open",
        fires=(perimeter(answered_publicly=[443], raises=(on("SSH", "Open to the internet on port 443"),)),),
        quiet=(perimeter(),),
    ),
    Examples(
        "perimeter-unchecked",
        fires=(
            # An empty probe set is not a pass.
            perimeter(ports_checked=[], raises=(on("SSH"),)),
            # No public address checked nothing either.
            perimeter(public_addresses=[], raises=(on("SSH"),)),
        ),
        quiet=(
            perimeter(),
            perimeter(answered_publicly=[443]),
            # A machine with no public address has no perimeter to test.
            perimeter(given=a_home_server, public_addresses=[]),
        ),
    ),
    Examples(
        "firewall-stopped",
        fires=(
            perimeter(
                firewall_unit="inactive",
                raises=(Raised(on("SSH"), presses=played("firewall-stopped")),),
            ),
        ),
        quiet=(perimeter(),),
    ),
    Examples(
        "reached-but-unmeasured",
        fires=(
            # An unmeasured site beside a measured one.
            reaching(
                "counted.example.com",
                "example.com",
                measured=("counted.example.com",),
                sites=estate,
                raises=(on("example.com"),),
            ),
        ),
        quiet=(
            # A name HQ knows of only as a connection's target is no site of its own.
            reaching("counted.example.com", "uncounted.example.com", measured=("counted.example.com",)),
            # A name that only redirects has no visitors of its own to count.
            reaching("counted.example.com", "example.net", measured=("counted.example.com",), sites=estate),
            # Nor has one that is a DNS record alone, however that record stands.
            reaching(
                "counted.example.com",
                "plain.example.com",
                measured=("counted.example.com",),
                sites=an_unchecked_record,
            ),
            # A connection nothing measures is not a per-name gap.
            reaching("a.example.com", "b.example.com"),
            # A fully measured one.
            reaching("a.example.com", "b.example.com", measured=("a.example.com", "b.example.com")),
        ),
    ),
)
