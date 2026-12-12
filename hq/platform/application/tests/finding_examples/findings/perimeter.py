from hq.platform.core.testing import connection

from ....connections.reachable import ConnectionInstance, ConnectionLink, ConnectionSpec
from ....plugin_testing import offering
from ....security import Capability
from ...test_paths import estate
from .. import Example, Examples, Raised, Says, on, played, visited

PERIMETER = "host.perimeter"


def an_edge() -> None:
    connection("ssh", "example-edge")


def perimeter(raises: tuple[Says, ...] = (), **record) -> Example:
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
        given=an_edge,
        raises=raises,
    )


def reaching(
    *hosts: str, measured: tuple[str, ...] = (), sites: bool = False, raises: tuple[Says, ...] = ()
) -> Example:
    """A connection that reaches ``hosts``, analytics counting visitors to
    those ``measured``, and with ``sites`` the sites ``test_paths.estate`` serves."""

    def given():
        if sites:
            estate()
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
            perimeter(ports_checked=[], raises=(on("SSH", "Not tested for open ports"),)),
            # No public address checked nothing either.
            perimeter(public_addresses=[], raises=(on("SSH", "Not tested for open ports"),)),
        ),
        quiet=(perimeter(), perimeter(answered_publicly=[443])),
    ),
    Examples(
        "firewall-stopped",
        fires=(
            perimeter(
                firewall_unit="inactive",
                raises=(Raised(on("SSH", "Its firewall is not running"), presses=played("firewall-stopped")),),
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
                sites=True,
                raises=(on("example.com", "No visitor counts"),),
            ),
        ),
        quiet=(
            # A name HQ knows of only as a connection's target is no site of its own.
            reaching("counted.example.com", "uncounted.example.com", measured=("counted.example.com",)),
            # A connection nothing measures is not a per-name gap.
            reaching("a.example.com", "b.example.com"),
            # A fully measured one.
            reaching("a.example.com", "b.example.com", measured=("a.example.com", "b.example.com")),
        ),
    ),
)
