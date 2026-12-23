from collections.abc import Callable
from dataclasses import replace
from datetime import timedelta

from django.utils import timezone

from hq.domains.control_plane.models import ManagedResource, OperationRequest, ProviderConnection
from hq.domains.control_plane.provider_adapters.pocket_id import API_KIND, API_RECORD, BUILT_IN_POLICY, ROLE_CLAIMS
from hq.platform.core.testing import connection, declare

from ....controller import schedule_automatic_operations
from ....findings.steps import ByHand, Do, Why
from ....refused_reports import note
from ....report_testing import certificate_served
from ...inventory_records import kind_read
from ...test_findings import observed
from .. import AT, NOW, Ago, Example, Examples, Raised, Says, ago, deploy_flow as delivery_findings, managed, on, stored
from ..certificate_renewal import NAMED, expiring

REWRITE, CONTAINER, MACHINE = "adguard.rewrite", "portainer.container", "machine"
DEGRADED = [{"type": "Degraded", "status": True, "reason": "Failed", "message": "The provider refused it."}]
RECONCILE, UPDATE = "infrastructure.resource.reconcile", "infrastructure.resource.update"
REFRESH = "infrastructure.controller.refresh"
KEEP_LIVE = "infrastructure.resource.accept_observed"
FORGET = "infrastructure.connection.remove"
# HQ deploys: a declaration of what HQ watches, whose production is its own report.
DELIVERY = "github.delivery"
DELIVERED = {
    "repository": "example/host",
    "workflow": ".github/workflows/compose.yml",
    "branch": "main",
    "production": "Every extension's latest admission, confirmed on GitHub",
}
UNCONFIRMED = "example.alpha: aaaaaaa is live, not yet confirmed on GitHub"
DRIFTED = [{"type": "Drifted", "status": True, "reason": "Drifted", "message": "It answers 10.0.0.99."}]
REPORTS_ITSELF = [{"type": "Degraded", "status": True, "reason": "Reported", "message": f"{UNCONFIRMED}."}]
# What a certificate's own read says: one its renewal explains, and one it does not.
EXPIRING = ("ExpiringSoon", "A certificate a site serves expires in 5 days.")
UNREACHABLE = ("ConsumerUnreachable", "Could not be read: shop.example.com")


def reconciled() -> None:
    """HQ's automatic work on what is declared, queued by its schedule and ended."""

    schedule_automatic_operations("example-controller")
    OperationRequest.objects.update(state=OperationRequest.State.FAILED, completed_at=timezone.now())


def held(key: str, kind: str = REWRITE, *, seen: Ago | None = NOW, spec=None, status=None, **row):
    """A record HQ declares (a rewrite unless ``kind`` says) through connections
    that manage, last seen ``seen`` ago or never, with ``row`` over it."""

    def make():
        managed(kind)
        resource = declare(key, kind, spec or {"domain": f"{key}.example.com", "answer": "10.0.0.10"})
        if seen is not None:
            observed(resource, AT - seen.age, status=status)
        if row:
            ManagedResource.objects.filter(pk=resource.pk).update(**row)

    return make


def box(name: str, seen: Ago = NOW, **spec):
    """A container on example-host."""

    host = {"connection_ref": "example-portainer", "host": "example-host", "name": name}
    return held(f"example-host-{name}", CONTAINER, seen=seen, spec={**host, **spec})


def estate(*rows: Callable[[], object], raises: tuple[Says, ...] = (), **readings) -> Example:
    return Example(readings=readings, given=lambda: [row() for row in rows], raises=raises)


def machine(
    *containers: Callable[[], object],
    listed: tuple[str, ...] = (),
    agent: bool = False,
    read: bool = True,
    raises: tuple[Says, ...] = (),
) -> Example:
    """example-host, read through its Portainer environment (its own socket,
    or an agent's; or a read of it that failed), its containers read now,
    listing those ``listed``."""

    on_host = {"connection_ref": "example-portainer", "host": "example-host"}
    environment = {
        **on_host,
        "id": 2,
        "name": "example-env",
        "local": not agent,
        "type": "agent" if agent else "docker",
    }
    return estate(
        held("example-host", MACHINE, seen=None, spec={"name": "example-host", "addresses": ["192.0.2.30"]}),
        *containers,
        raises=raises,
        **{
            CONTAINER: tuple({**on_host, "name": name} for name in listed),
            "portainer.environment": ({**environment, "status": "up"},)
            if read
            else stored(reachable=False, error="unreachable"),
        },
    )


def zone(key: str, seen: Ago | None = NOW):
    return held(key, "cloudflare.zone", seen=seen, spec={"zone": f"{key}.example"})


def dns(key: str, kind: str, priority: int | None):
    """A DNS record a read gave back whole but for the priority it declares."""

    said = {"zone": "example.com", "name": f"{key}.example.com", "record_type": kind, "content": "mx.example.com"}
    return held(key, "cloudflare.dns_record", spec={**said, "priority": priority}, status=said)


def offering(line: str | tuple[str, str], press: str = RECONCILE) -> tuple[Raised]:
    """One finding, said ``line`` (the same on every page, or away and on its subject's), offering ``press``."""

    said, here = (line, line) if isinstance(line, str) else line
    return (Raised((said, here), presses=(press,)),)


HEALTHY = estate(held("fine"), held("also-fine"))
STALE = ago(days=3)
WILDCARD = {"certificate_name": "example-wildcard", "domains": ["*.example.com"]}
# A certificate found as declared, on a reading older than its kind's cadence allows.
OUT_OF_DATE = estate(held("wildcard", "tls.certificate", seen=ago(days=14), spec=WILDCARD, status=certificate_served()))
# What the controller's write to a 1Password item said when it failed.
NOT_SAVED = "1Password write for example-vault: exit 1: [ERROR] invalid JSON provided"


def published(*facts: dict):
    """The certificate HQ installs, with where its last pass wrote its facts."""

    return held("wildcard", "tls.certificate", spec=WILDCARD, status=certificate_served(published_facts=list(facts)))


SKIPPED = on("skipped.example.com at 10.0.0.10", "Missing from HQ's last read")
EMPTY = on("example-host", "Portainer's example-env environment lists no containers")
# Portainer found by its image's label, escaped for the ssh line's double quotes.
READER = "docker restart \\$(docker ps -q --filter label=io.portainer.server=true)"


def emptied(command: str) -> tuple[Raised]:
    """The environment listing nothing, its step restarting its containers on example-host as root by ``command``."""

    run = ByHand("Restart containers", f"ssh example-host \"sudo sh -c '{command}'\"", Why.CHANNEL, "example-host")
    return (Raised(EMPTY, presses=(REFRESH,), steps=(run,)),)


POCKET_ID_KEY = "k3yHQs1gnsW1thN0wExampleThumbprint0123456789"
POCKET_ID_OTHER = "0ldK3yLeftRegisteredExampleThumbprint012345"


def pocket_id_read(
    *,
    held: bool,
    keys: tuple[str, ...] = (POCKET_ID_KEY,),
    replay: bool = True,
    missing=(),
    sign_in_secrets=(),
    raises=(),
) -> Example:
    """HQ's API declared, its last apply having read the manager client
    pinning ``keys`` with Replay protection as ``replay`` says, the sign-in
    client holding ``sign_in_secrets``, and the default policy leaving
    ``missing`` out of access tokens; ``held`` says whether an apply read each
    of them right before."""

    def given() -> None:
        declare(
            API_RECORD,
            API_KIND,
            {"issuer": "https://id.example.com", "resource": "https://hq.example.com/api", "permissions": {}},
            status={
                "registered": True,
                "key_id": POCKET_ID_KEY,
                "read": True,
                "manager_client": {
                    "client": "severino-hq-manager",
                    "found": True,
                    "keys": list(keys),
                    "replay": replay,
                    "held_keys": [POCKET_ID_KEY] if held else [],
                    "held_replay": held,
                    "held_alone": True,
                },
                "sign_in_client": {
                    "client": "example-sign-in",
                    "found": True,
                    "secrets": list(sign_in_secrets),
                    "held_alone": held,
                },
                "policy": {"name": BUILT_IN_POLICY, "missing": list(missing), "held": held},
            },
        )

    return Example(given=given, raises=raises)


def pocket_id_says(*lines: Says) -> tuple[Says, ...]:
    return lines


EXAMPLES = (
    Examples(
        "report-refused",
        fires=(
            Example(
                given=lambda: note("inventory", "example-controller", 422, "/adguard.rewrite/ok: not a boolean"),
                raises=(on("example-controller", "HQ refuses the controller's inventory report"),),
            ),
        ),
        quiet=(Example(),),
    ),
    Examples(
        "connections-lost",
        fires=(
            Example(
                given=lambda: ProviderConnection.objects.update(reachable=False, unreported_at=AT - timedelta(hours=1)),
                raises=(Raised(on("example-controller", "The controller reports no connections"), presses=(FORGET,)),),
            ),
            estate(
                lambda: connection("adguard", "example-adguard"),
                lambda: connection(
                    "cloudflare_api", "example-dns", reachable=False, unreported_at=AT - timedelta(hours=1)
                ),
                raises=offering(on("Cloudflare API", "The controller no longer reports it"), FORGET),
            ),
        ),
        quiet=(Example(), Example(given=lambda: connection("adguard", "example-adguard"))),
    ),
    Examples(
        "work-that-keeps-failing",
        fires=(
            Example(
                given=lambda: connection("ssh", "example-ssh", failing_steps=[{"step": "Deploy", "reason": "exit 1"}]),
                raises=(on("SSH", "Work through it keeps failing"),),
            ),
        ),
        quiet=(Example(given=lambda: connection("ssh", "example-ssh")),),
    ),
    Examples(
        "controller-sweep-stale",
        fires=(
            estate(
                lambda: connection("cloudflare_api", "example-dns"),
                lambda: connection("adguard", "example-adguard"),
                held("old", seen=STALE),
                zone("old-zone", seen=STALE),
                raises=offering(on("example-controller", "The controller stopped reading"), REFRESH),
            ),
        ),
        quiet=(
            estate(held("old", seen=STALE)),
            # Two controllers could each have read it, and which one stopped is not guessed.
            estate(
                lambda: connection("adguard", "example-adguard"),
                lambda: connection("adguard", "example-other", controller_id="other-controller"),
                held("old", seen=STALE),
                held("also-old", seen=STALE),
            ),
        ),
    ),
    Examples(
        "environment-read-empty",
        fires=(
            # Docker's socket mounted into Portainer, which is what restarting it reopens.
            machine(box("web", ago(hours=3)), box("db", ago(hours=3)), raises=emptied(READER)),
            # A declared socket proxy that Portainer reaches Docker through: the proxy first, then Portainer.
            machine(
                box("web", ago(hours=3)),
                box("socket-proxy", ago(hours=3), holds_docker_socket=True),
                raises=emptied(f"docker restart socket-proxy && {READER}"),
            ),
            # An agent environment, read through the agent on the machine.
            machine(
                box("web", ago(hours=3)),
                agent=True,
                raises=emptied(
                    "docker restart \\$(docker ps -q --filter label=io.portainer.agent=true)",
                ),
            ),
            # Unread, the environment is named by its machine.
            machine(
                box("web", ago(hours=3)),
                read=False,
                raises=offering(on("example-host", "Portainer lists no containers"), REFRESH),
            ),
        ),
        # The environment answered, so the one it no longer lists is a claim about that one.
        quiet=(machine(box("web", ago(hours=3)), box("db"), listed=("db",)),),
    ),
    Examples(
        "skipped-by-a-sweep",
        fires=(
            # Two skipped at different ages, said as one cause with each beneath it as it reads.
            estate(
                held("skipped", seen=ago(hours=6)),
                held("missed", seen=ago(hours=2)),
                held("swept"),
                raises=(
                    *offering(on("missed.example.com at 10.0.0.10", "Missing from HQ's last read")),
                    *offering(SKIPPED),
                ),
            ),
            # HQ cannot create a container again.
            machine(
                box("web", ago(hours=3)),
                box("db"),
                listed=("db",),
                raises=offering(on("web", "Missing from HQ's last read"), UPDATE),
            ),
            # Nor one that only says what HQ watches, so nothing is pressed.
            estate(
                held("delivery", DELIVERY, seen=ago(hours=6), spec=DELIVERED),
                lambda: kind_read(DELIVERY, AT),
                raises=(on("HQ deploys", "Missing from HQ's last read"),),
            ),
        ),
        quiet=(
            HEALTHY,
            # Every record of the kind missed is the kind's to say.
            estate(held("only", seen=STALE), held("also", seen=STALE)),
            # Nobody asked for one switched off to be true.
            estate(held("skipped", seen=ago(hours=6), enabled=False), held("swept")),
            machine(box("web", ago(hours=3), on_demand=True), box("db"), listed=("db",)),
        ),
    ),
    Examples(
        "kind-never-swept",
        fires=(
            # Said once about the kind, however many of its records went unread.
            estate(
                held("only", seen=STALE),
                held("also", seen=STALE),
                raises=offering("Internal DNS records have not been read for 3\xa0days", REFRESH),
            ),
            estate(
                held("never", seen=None, observed_generation=1),
                raises=offering("Internal DNS records have never been read", REFRESH),
            ),
            # Its first read failed, which holds no moment.
            Example(
                readings={REWRITE: stored(reachable=False, error="unreachable", observed_at=None)},
                given=held("unreached", seen=None),
                raises=(
                    Raised(
                        "Internal DNS records have never been read",
                        presses=(REFRESH,),
                        evidence=(("Last read", "never"), ("In HQ", "1"), ("Read every", "12\xa0hours")),
                    ),
                ),
            ),
        ),
        quiet=(
            HEALTHY,
            # A kind no sweep reads, and a kind read that HQ declares nothing of.
            estate(held("printer", MACHINE, seen=None, spec={"name": "printer"})),
            Example(readings={REWRITE: stored({"domain": "a.example.com", "answer": "10.0.0.10"}, age=STALE.age)}),
        ),
    ),
    Examples(
        "reporting-a-fault",
        fires=(
            estate(
                held("broken", generation=2, conditions=DEGRADED),
                raises=offering(on("broken.example.com at 10.0.0.10", "The provider refused it")),
            ),
            # Changed outside HQ, keeping the change is offered before writing over it.
            estate(
                held("moved", generation=2, conditions=DRIFTED),
                raises=(
                    Raised(
                        on("moved.example.com at 10.0.0.10", "It answers 10.0.0.99"),
                        presses=(KEEP_LIVE, RECONCILE),
                    ),
                ),
            ),
            # What it reports of itself, applied or not, which no config of HQ's differs from, once HQ's
            # own reconcile of it has ended.
            estate(
                held("delivery", DELIVERY, spec=DELIVERED, conditions=REPORTS_ITSELF),
                reconciled,
                raises=(
                    Raised(
                        (f"HQ deploys: {UNCONFIRMED}", UNCONFIRMED),
                        evidence=(("What", "HQ deploys"), ("Status", "Has a problem")),
                    ),
                ),
            ),
            # A fault its renewal does not explain, while the renewal waits for its window.
            replace(expiring(60, UNREACHABLE), raises=offering(on(NAMED, "Could not be read"))),
        ),
        # A deploy on its way, or waiting on a reviewer, is not one, nor is a change waiting to apply.
        # Nor is a fault a renewal explains while its own finding says it, nor a record's own report
        # while HQ's reconcile of it is due, queued or under way.
        quiet=(
            HEALTHY,
            delivery_findings.RUNNING,
            delivery_findings.WAITING,
            estate(held("pending", generation=2)),
            expiring(5, EXPIRING),
            estate(held("delivery", DELIVERY, spec=DELIVERED, conditions=REPORTS_ITSELF)),
        ),
    ),
    Examples(
        "reconciled-but-still-wrong",
        fires=(
            estate(
                held("broken", conditions=DEGRADED),
                raises=(on("broken.example.com at 10.0.0.10", "The provider refused it"),),
            ),
            # Applying again is known not to work, so the change is kept or the declaration edited.
            estate(
                held("moved", conditions=DRIFTED),
                raises=(
                    Raised(
                        on("moved.example.com at 10.0.0.10", "It answers 10.0.0.99"),
                        presses=(KEEP_LIVE, UPDATE),
                    ),
                ),
            ),
        ),
        # A reading out of date is one that could not be checked, never one that differs.
        quiet=(HEALTHY, estate(held("delivery", DELIVERY, spec=DELIVERED, conditions=REPORTS_ITSELF)), OUT_OF_DATE),
    ),
    Examples(
        "weakly-verified",
        fires=(
            estate(
                held("half", status={"domain": "half.example.com"}),
                raises=offering(on("half.example.com at 10.0.0.10", "HQ could not confirm 1 setting")),
            ),
            # Zero is a value. A public record is applied where public DNS changes are on.
            replace(
                estate(
                    dns("mail", "MX", 0), raises=offering(on("mail.example.com MX", "HQ could not confirm 1 setting"))
                ),
                settings={"SEVERINO_INFRASTRUCTURE_ENABLE_PUBLIC_DNS": True},
            ),
        ),
        # A field with no value asserts nothing, and one the provider declares it cannot read is a known gap.
        quiet=(HEALTHY, estate(dns("spf", "TXT", None)), machine(box("web", serves_ports=[8080]))),
    ),
    Examples(
        "fact-not-saved",
        fires=(
            estate(
                published({"target": "example-vault", "written": False, "detail": NOT_SAVED}),
                raises=(
                    Raised(
                        on("example-wildcard", "Not saved to example-vault"),
                        gist=f"{NOT_SAVED}.",
                        presses=(RECONCILE,),
                    ),
                ),
            ),
        ),
        # Written, or already current.
        quiet=(
            estate(published({"target": "example-vault", "written": True, "fields": ["Fingerprint"]})),
            estate(published({"target": "example-vault", "written": False, "fields": [], "material": "current"})),
        ),
    ),
    Examples(
        "never-observed",
        fires=(
            estate(
                held("missing", seen=None),
                held("seen"),
                raises=offering(on("missing.example.com at 10.0.0.10", "Never found")),
            ),
        ),
        quiet=(
            HEALTHY,
            # Without a sibling read, the gap is the kind's, said once.
            estate(zone("one", seen=None), zone("two", seen=None), held("seen")),
            # A kind no sweep reads is never found by one.
            estate(held("seen", MACHINE, spec={"name": "a"}), held("unseen", MACHINE, seen=None, spec={"name": "b"})),
        ),
    ),
    Examples(
        "resource-unchecked",
        fires=(
            estate(
                held("silent", conditions=[]),
                raises=offering(on("silent.example.com at 10.0.0.10", "Could not be checked")),
            ),
            replace(OUT_OF_DATE, raises=offering(on("example-wildcard", "Could not be checked"))),
        ),
        quiet=(HEALTHY,),
    ),
    Examples(
        "pocket-id-drifted",
        fires=(
            pocket_id_read(
                held=True,
                keys=(POCKET_ID_KEY, POCKET_ID_OTHER),
                replay=False,
                missing=ROLE_CLAIMS,
                raises=pocket_id_says(
                    "HQ's manager client: Pocket ID takes a key HQ does not sign with, where it took HQ's key alone "
                    "before",
                    "HQ's manager client: Replay protection is off, where it was on before",
                    "Pocket ID's default claim-mapping policy: Agents' access tokens lack the claims their role is "
                    "read from, which they carried before",
                ),
            ),
            # Pocket ID lists a secret it carried over from before it kept
            # each one's first characters by the day it was made alone.
            pocket_id_read(
                held=True,
                sign_in_secrets=({"prefix": "", "created": "2025-03-04T15:30:00Z"}, {"prefix": "7Fq2"}),
                raises=pocket_id_says(
                    Raised(
                        "HQ's sign-in client: Holds secrets HQ does not use, where it held none before",
                        steps=(
                            Do(
                                "On the client's Credentials tab, under Client secrets, delete the secret created on "
                                "this day.",
                                value="Mar\xa04,\xa02025",
                                label="Delete secret",
                            ),
                            Do(
                                "On the client's Credentials tab, under Client secrets, delete the secret that starts "
                                "with this.",
                                value="7Fq2",
                                label="Delete secret",
                            ),
                        ),
                    ),
                ),
            ),
        ),
        quiet=(
            # Never read right: a setup step, never a finding.
            pocket_id_read(held=False, keys=(POCKET_ID_KEY, POCKET_ID_OTHER), replay=False, missing=ROLE_CLAIMS),
            # Right now.
            pocket_id_read(held=True),
        ),
    ),
)
