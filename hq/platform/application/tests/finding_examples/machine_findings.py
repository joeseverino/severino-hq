from hq.platform.core.testing import declare

from ...tone import Tone
from . import Example, Examples, Raised, ago, on, stored

ADDRESS = "100.64.0.5"
RECORD = {"zone": "example.com", "name": "app.example.com", "record_type": "A", "content": ADDRESS}


def serving() -> None:
    """A declared record that points app.example.com at example-host."""

    declare("app-record", "cloudflare.dns_record", RECORD, conditions=[{"type": "Ready", "status": True}])


def away(
    *, tags: tuple[str, ...] | None = ("tag:server",), read: bool = True, raises: tuple[Raised, ...] = (), **age: float
) -> Example:
    """example-host, which serves app.example.com, last seen by Tailscale
    ``age`` ago, which answered the last try or, not ``read``, did not."""

    host = {
        "name": "example-host",
        "online": False,
        "addresses": [ADDRESS],
        "last_seen": ago(**age),
        **({} if tags is None else {"tags": list(tags)}),
    }
    return Example(readings={"tailscale.device": stored(host, reachable=read)}, given=serving, raises=raises)


EXAMPLES = (
    Examples(
        "machine-offline",
        # Serving a name, it is serious, and so is one whose tags went unread,
        # which nothing says is a person's.
        fires=tuple(
            away(tags=tags, hours=5, raises=(Raised(on("example-host"), severity=Tone.SERIOUS),))
            for tags in (("tag:server",), None)
        ),
        # A restart, a person's own device asleep, which is no outage, and one
        # nobody can say is off while Tailscale does not answer.
        quiet=(away(minutes=5), away(tags=(), hours=48), away(read=False, hours=5)),
    ),
)
