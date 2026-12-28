from collections.abc import Callable
from datetime import timedelta

from hq.platform.core.testing import connection, declare

from ....display_words import Code
from ....findings.steps import Do
from ....inventory_testing import store
from ....tone import Tone
from ...test_paths import record
from ...test_zone_fixes import renewing
from .. import AT, Example, Examples, Raised, Says, on, visited

ZONE = "cloudflare.zone"
RECORD = "cloudflare.dns_record"
SPF = record("example.com", "TXT", '"v=spf1 include:_spf.example.net -all"', proxied=False)


def zone(name: str = "example.com", **posture: str) -> dict:
    return {"zone": name, "connection_ref": "example-dns", **({"posture": posture} if posture else {})}


def records(*found: dict, raises: tuple[Says, ...] = (), given=None, zones=None) -> Example:
    """A swept domain holding ``found``."""

    return Example(readings={ZONE: zones or (zone(),), RECORD: found}, given=given, raises=raises)


def caa(issuer: str, tag: str = "issue") -> dict:
    return record("example.com", "CAA", f'0 {tag} "{issuer}"', proxied=False)


def certificate():
    """A certificate covering example.com, which HQ renews."""

    def given() -> None:
        declare(
            "example-wildcard",
            "tls.certificate",
            {
                "certificate_name": "example-wildcard",
                "domains": ["example.com", "*.example.com"],
                "install_on": ["edge"],
            },
            enabled=True,
        )

    return given


def managing_the_domain() -> None:
    certificate()()
    declare("example-com", ZONE, {"zone": "example.com", "connection_ref": "example-dns"})


def redirecting() -> None:
    """example.com, whose every request the edge sends to example.net."""

    store(
        "cloudflare.redirect",
        {
            "connection_ref": "example-dns",
            "zone": "example.com",
            "source": "rule",
            "hostnames": ["example.com"],
            "target": "https://example.net",
            "target_host": "example.net",
            "status_code": 301,
            "enabled": True,
        },
    )


def includes(count: int) -> dict:
    senders = " ".join(f"include:_spf{number}.example.net" for number in range(count))
    return record("example.com", "TXT", f'"v=spf1 {senders} -all"', proxied=False)


def authored(read: dict) -> dict:
    """A record as HQ declares it: what was ``read``, less the connection that read it."""

    return {name: value for name, value in read.items() if name != "connection_ref"}


def dmarc(policy: str) -> dict:
    return record("_dmarc.example.com", "TXT", f'"v=DMARC1; p={policy}; rua=mailto:dmarc@example.com"', proxied=False)


def left_over(refusal: str, *, manages: bool = True, given: Callable[[], None] = lambda: None) -> Example:
    """A domain HQ holds with a challenge left over, its press refused with ``refusal``."""

    def held() -> None:
        connection("cloudflare_api", "example-dns", manages=manages)
        declare("example-com", ZONE, {"zone": "example.com"})
        given()

    return records(
        {
            **record("_acme-challenge.example.com", "TXT", '"example-token"', proxied=False),
            "connection_ref": "example-dns",
        },
        given=held,
        raises=(
            Raised(
                on("example.com", "1 left-over ACME challenge"),
                presses=("infrastructure.zone.challenges.delete",),
                reason=refusal,
            ),
        ),
    )


def a_declared_zone() -> None:
    declare("example-zone", ZONE, {"zone": "example.com"})


def registered(days: int, *, auto_renew: bool = False, raises: tuple[Says, ...] = ()) -> Example:
    """A declared zone whose registrar says it runs out in ``days``, a UTC day as a registrar writes it."""

    record = {
        "zone": "example.com",
        "connection_ref": "example-dns",
        "registration": {
            "expires_at": (AT + timedelta(days=days)).date().isoformat(),
            "auto_renew": auto_renew,
            "registrar": "Example Registrar",
        },
    }
    return Example(readings={ZONE: (record,)}, given=a_declared_zone, raises=raises)


EXAMPLES = (
    Examples(
        "acme-challenge-left-over",
        fires=(
            left_over(""),
            left_over(
                "HQ reads this domain through a connection that only observes, so it deletes nothing there.",
                manages=False,
            ),
            left_over(
                "A certificate is being issued, and these may be its challenges. Ask again once it ends.",
                given=renewing,
            ),
            records(
                SPF,
                record("_acme-challenge.example.com", "TXT", '"example-token"', proxied=False),
                record("_acme-challenge.www.example.com", "TXT", '"example-token"', proxied=False),
                raises=(
                    Raised(
                        on("example.com", "2 left-over ACME challenges"),
                        evidence=(
                            ("Record", Code("_acme-challenge.example.com")),
                            ("Record", Code("_acme-challenge.www.example.com")),
                        ),
                        steps=(
                            Do(
                                "Remove the left-over challenge records at the DNS provider.",
                                label="Remove challenge records",
                            ),
                        ),
                        # Managed, HQ deletes them itself.
                        beside=("Manage in HQ",),
                    ),
                ),
                given=lambda: connection("cloudflare_api", "example-dns", manages=True),
            ),
        ),
        quiet=(records(SPF),),
    ),
    Examples(
        "caa-refuses-renewal",
        fires=(
            records(
                caa("digicert.com"),
                given=certificate(),
                raises=(
                    Raised(
                        on("example.com", "CAA records refuse letsencrypt.org"),
                        gist="Permits digicert.com.",
                        steps=(
                            Do(
                                "Add this CAA record to example.com.",
                                value='0 issue "letsencrypt.org"',
                                label="Add CAA record",
                            ),
                        ),
                    ),
                ),
            ),
            # On a domain HQ manages, the record's form opens filled.
            records(
                caa("digicert.com"),
                given=managing_the_domain,
                raises=(
                    Raised(
                        on("example.com", "CAA records refuse letsencrypt.org"),
                        presses=("infrastructure.resource.create",),
                        steps=(),
                    ),
                ),
            ),
        ),
        quiet=(
            # iodef names where to report a violation, never who may issue.
            records(caa("letsencrypt.org"), caa("mailto:security@example.com", "iodef"), given=certificate()),
        ),
    ),
    Examples(
        "encryption-weaker-than-elsewhere",
        fires=(
            records(
                zones=(
                    zone(ssl="full", min_tls_version="1.0"),
                    zone("example.net", ssl="strict", min_tls_version="1.2"),
                ),
                # A site visitors reach, whose TLS settings guard them.
                given=lambda: visited("example.com"),
                raises=(
                    Raised(
                        on("example.com", "Accepts weaker TLS than example.net"),
                        evidence=(
                            ("Posture", "Full, TLS 1.0"),
                            ("Stronger on", "example.net (Full (strict), TLS 1.2)"),
                        ),
                        steps=(
                            Do(
                                "At Cloudflare, raise the domain's TLS settings to the strongest your other domains use.",
                                label="Raise TLS settings",
                            ),
                        ),
                    ),
                ),
            ),
        ),
        quiet=(
            records(
                zones=(
                    zone(ssl="strict", min_tls_version="1.2"),
                    zone("example.net", ssl="strict", min_tls_version="1.2"),
                )
            ),
            # A domain that only redirects serves no site for its settings to guard.
            records(
                record("example.com", "A", "192.0.2.1"),
                zones=(
                    zone(ssl="full", min_tls_version="1.0"),
                    zone("example.net", ssl="strict", min_tls_version="1.2"),
                ),
                given=redirecting,
            ),
        ),
    ),
    Examples(
        "spf-over-lookup-limit",
        fires=(
            records(
                includes(11),
                raises=(Raised(on("example.com", "SPF needs 11 DNS lookups"), evidence=(("Lookups", "11 of 10"),)),),
            ),
        ),
        quiet=(records(includes(10)),),
    ),
    Examples(
        "dmarc-not-enforcing",
        fires=(
            records(
                SPF,
                dmarc("none"),
                given=lambda: declare("example-dmarc", RECORD, authored(dmarc("none")), enabled=True),
                raises=(
                    Raised(
                        on("example.com"),
                        presses=("infrastructure.resource.update",),
                    ),
                ),
            ),
            # A record HQ does not manage is one its page cannot save.
            records(SPF, dmarc("None"), raises=(on("example.com"),)),
        ),
        quiet=(records(SPF, dmarc("reject")),),
    ),
    Examples(
        "registration-lapsing",
        fires=(
            registered(
                40,
                raises=(
                    Raised(on("example.com", "Expires in 40\xa0days and will not renew"), severity=Tone.ATTENTION),
                ),
            ),
            # Serious inside a month.
            registered(10, raises=(on("example.com", "Expires in 10\xa0days and will not renew"),)),
        ),
        quiet=(
            # Every domain expires every year: with auto-renew on that is a calendar.
            registered(40, auto_renew=True),
            registered(200),
        ),
    ),
)
