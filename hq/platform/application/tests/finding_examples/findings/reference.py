from hq.domains.control_plane.names import normalized_hostname
from hq.platform.core.testing import connection, declare

from .. import Example, Examples, Raised, Says, on, stored

ZONE, RECORD, TARGET = "cloudflare.zone", "cloudflare.dns_record", "tls.delivery_target"


def record(key: str, zone: str, *, enabled: bool = True, **spec) -> None:
    declare(
        key,
        RECORD,
        {"zone": zone, "name": f"app.{normalized_hostname(zone)}", "record_type": "A", "content": "192.0.2.10", **spec},
        enabled=enabled,
    )


def target(key: str, ref: str) -> None:
    declare(key, TARGET, {"kind": "caddy", "connection_ref": ref, "name": key})


LISTED = ({"zone": "example.com", "connection_ref": "example-dns"},)


def in_zones(*records: dict, read=LISTED, raises: tuple[Says, ...] = ()) -> Example:
    """Records in a DNS connection whose read listed example.com, unless
    ``read`` says otherwise (None: never read)."""

    def given() -> None:
        connection("cloudflare_dns", "example-dns")
        for each in records:
            if each.get("expected"):
                declare("expected", ZONE, {"zone": each["expected"]})
            else:
                record(**each)

    return Example(readings={} if read is None else {ZONE: read}, given=given, raises=raises)


def targets(*pairs: tuple[str, str], raises: tuple[Says, ...] = ()) -> Example:
    def given() -> None:
        connection("ssh", "example-edge")
        for key, ref in pairs:
            target(key, ref)

    return Example(given=given, raises=raises)


def unconnected() -> None:
    connection("ssh", "example-edge")
    declare("unconnected", "machine", {"name": "example"})


EXAMPLES = (
    Examples(
        "names-nothing",
        fires=(
            # A record in a domain HQ neither expects nor reads, called what every page calls it.
            in_zones(
                {"key": "in-a-domain", "zone": "example.com"},
                {"key": "in-no-domain", "zone": "typo.example"},
                raises=(
                    Raised(
                        on("app.typo.example at 192.0.2.10", "In typo.example, which HQ does not have"),
                        presses=("infrastructure.resource.update",),
                    ),
                ),
            ),
            # One that uses a connection no controller has.
            targets(
                ("on-the-edge", "example-edge"),
                ("on-nothing", "example-edge-2"),
                raises=(
                    Raised(
                        on("on-nothing on example-edge-2", "Uses a connection no controller has"),
                        presses=("infrastructure.resource.update",),
                    ),
                ),
            ),
            # Both links of one record.
            in_zones(
                {"key": "lost", "zone": "typo.example", "connection_ref": "example-other"},
                raises=(
                    Raised(
                        on("app.typo.example at 192.0.2.10", "In typo.example, which HQ does not have"),
                        presses=("infrastructure.resource.update",),
                    ),
                    Raised(
                        on("app.typo.example at 192.0.2.10", "Uses a connection no controller has"),
                        presses=("infrastructure.resource.update",),
                    ),
                ),
            ),
        ),
        quiet=(
            # A domain HQ expects is there whether or not it was read.
            in_zones({"expected": "Example.ORG"}, {"key": "in-an-expected-domain", "zone": "example.org"}),
            # Spelled another way is the same domain.
            in_zones({"key": "spelled-differently", "zone": "Example.COM."}),
            # Without a list of the domains, nothing is said.
            in_zones({"key": "in-no-domain", "zone": "typo.example"}, read=None),
            in_zones(
                {"key": "in-no-domain", "zone": "typo.example"}, read=stored(reachable=False, error="The read failed.")
            ),
            # A record switched off.
            in_zones({"key": "in-no-domain", "zone": "typo.example", "enabled": False}),
            # A record that names no connection.
            Example(given=unconnected),
        ),
    ),
)
