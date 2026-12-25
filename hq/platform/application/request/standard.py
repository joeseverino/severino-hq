"""The request standard: each independent control a request passed, read from what enforces it.

Its subject is ``RequestFacts``, what HQ read about one request. Its checks are
declared once in ``REQUEST_STANDARD``, outermost first, each with the hop of
the path it is decided at, and measured as every standard is (``standards``).
"""

from collections.abc import Mapping
from dataclasses import KW_ONLY, dataclass, field
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

from django.conf import settings
from django.utils import timezone
from django.utils.csp import CSP

from hq.domains.control_plane.names import is_hostname
from hq.domains.control_plane.provider_adapters.cloudflare import DNS_RECORD
from hq.domains.control_plane.provider_adapters.npm import DEFINITION as NPM_HOST, FORWARDING_HEADERS
from hq.domains.control_plane.provider_adapters.tailscale import TAILNET_KIND
from hq.platform.application.labels import capfirst, dotted
from hq.platform.core.network import IGNORED, JUDGED, PROXY, split_host_port, trusted_as_proxy_by
lazy from hq.domains.control_plane.providers import operator_label

from .. import tailnet
from ..checks import Break, Check, Examples, Reading, Standing
from ..doors import approved_words
from ..freshness import OUT_OF_DATE, PAGE_VISIT, freshness
from ..moments import Span, expiry_words, moment
from ..posture import EDGE, FIREWALL, SIGN_IN, TAILNET_TOOLS
from ..standards import Measurement, measure
from ..ui import counted, ended
from .channel import (
    ELSEWHERE_CHANNEL,
    LOOPBACK_CHANNEL,
    NETWORK_CHANNEL,
    OPAQUE_CHANNEL,
    TAILNET_CHANNEL,
    UNTRUSTED_FORWARDER,
    Channel,
    Forwarding,
    encryption,
)
from .identity import SSO_LINK, Identity
from .kept import HQ_HOST, KEPT, LAPTOP, PERSON, STRANGER, via_proxy

# A request whose Host is an address names nothing public DNS could answer for.
ADDRESS_HOST = "This request used an address."


def owned_by(device: tailnet.Device) -> str:
    """Whose a tailnet device is, as the tailnet reports it."""

    return f"owned by {device.user}" if device.user else "no reported owner"


@dataclass(frozen=True, slots=True)
class ServingDeviceResolution:
    """The node serving HQ and how strongly that placement was established."""

    device: tailnet.Device | None
    _: KW_ONLY
    verified: bool
    basis: str


@dataclass(frozen=True, slots=True, kw_only=True)
class RequestFacts:
    """What HQ read about one request, once: the subject its standard measures
    and the connection page describes."""

    request: Any
    address: str
    channel: Channel
    identity: Identity
    host: str = ""
    secure: bool = False
    # What public DNS answers for the name in ``host``, from the zones HQ reads.
    public_answers: tuple[str, ...] = ()
    # Whether HQ read every record of the domain it is in, so no answer there means none.
    name_read: bool = True
    # Who handed it to HQ, and which of them HQ trusts: decided once, read here.
    forwarding: Forwarding = field(default_factory=Forwarding)
    # The tailnet as swept, read once for every question asked of it.
    known: dict[str, tailnet.Device] = field(default_factory=dict)
    device: tailnet.Device | None = None
    forwarder: tailnet.Device | None = None
    # A device correlated from a forwarded address that HQ shows as evidence
    # but never uses for admission until the forwarding peer is a declared
    # proxy, so display knowledge never quietly becomes authorization.
    reported_device: tailnet.Device | None = None
    reported_address: str = ""
    serving: ServingDeviceResolution = ServingDeviceResolution(None, verified=False, basis="not found")
    observer: tailnet.Device | None = None
    # The caller device's tailnet presence, as the machine page reads it.
    presence: Any = None
    # The last tailnet lock reading; empty when nothing read it.
    lock: dict[str, Any] = field(default_factory=dict)
    # What HQ was told about its machines.
    # The machine catalog's name for each device here, by its key (``Device.key``).
    names: Mapping[str, str] = field(default_factory=dict)
    # The proxy's reading for HQ's name, and the host firewall's for its port
    # (``connections.security``); None where nothing asked for them.
    edge: Reading | None = None
    firewall: Reading | None = None
    # The kind of the proxy record that carries HQ's name, "" where HQ read none.
    proxy: str = ""
    # Whether the install has a tailnet a request could come by instead.
    tailnet_here: bool = True

    @property
    def peer(self) -> str:
        """The socket peer, which is the forwarding proxy when one forwarded it."""

        return self.forwarding.peer

    @property
    def forwarded(self) -> bool:
        return self.forwarding.forwarded

    def named(self, device: tailnet.Device | None) -> str:
        """A device as the machine catalog names it, else as the tailnet labels
        it, so one computer reads as one name across the page."""

        if device is None:
            return ""
        return self.names.get(device.key) or device.label

    @property
    def untrusted_forwarding(self) -> bool:
        return self.forwarding.untrusted

    @property
    def serves(self) -> tailnet.Device | None:
        """HQ's node, only where it was placed: a fallback observer is
        provenance, never HQ's policy target or endpoint."""

        return self.serving.device if self.serving.verified else None

    @property
    def tailnet_observed_at(self) -> datetime | None:
        """When the device/path evidence was last swept from Tailscale."""

        if self.presence is not None:
            return self.presence.observed_at
        return self.observer.observed_at if self.observer is not None else None

    @property
    def tailnet_current(self) -> bool:
        """Whether the tailnet reading is recent enough that opening the panel
        would not ask for it again. Only then is a value read from it said as
        it is now; otherwise as it was when last read, which is no fault."""

        observed = self.tailnet_observed_at
        return not freshness(PAGE_VISIT, observed).due

    @property
    def tailnet_lapsed(self) -> bool:
        """Whether the tailnet was last read too long ago to judge by."""

        return freshness(TAILNET_KIND, self.tailnet_observed_at).stale


def measure_request(facts: RequestFacts) -> Measurement:
    """``facts`` against the request standard."""

    return measure(facts, REQUEST_STANDARD)


# ----- The checks -----------------------------------------------------------------


_TAILNET_LAPSED = Reading.unavailable(OUT_OF_DATE, detail="HQ last read the tailnet too long ago to say.")


def _name(facts: RequestFacts) -> Reading:
    """Whether the name in the address bar is one the internet can resolve."""

    host, _port = split_host_port(facts.host)
    if not is_hostname(host):
        return Reading.unavailable(evidence=host, detail=ADDRESS_HOST)
    if facts.public_answers:
        return Reading.unmet(
            f"{host} resolves to {', '.join(facts.public_answers)}", detail="A public DNS record exists for this name."
        )
    if not facts.name_read:
        return Reading.unavailable(evidence=host, detail="HQ has not read the public DNS of this name's domain.")
    return Reading.met(host, detail="No public DNS record exists for this name in any domain HQ reads.")


def _channel(facts: RequestFacts) -> Reading:
    return Reading.judged(facts.channel.id == "tailnet", evidence=facts.address, note=facts.channel.detail)


def _proxied(facts: RequestFacts) -> bool:
    """A forwarded request through a tailnet proxy, whose two tailnet hops
    the policy governs apart."""

    return facts.forwarded and facts.forwarder is not None


def _policy(facts: RequestFacts) -> Reading:
    """Being on the tailnet is not being allowed to reach everything on it.
    Answered by Tailscale during the sweep rather than worked out here: a
    second implementation of an access policy is believed exactly as much as
    the real one and wrong where nobody looks.

    A reverse proxy on HQ's own host forwards from loopback, which the tailnet
    never sees, so the one hop it governs is the caller's device to HQ's node
    on the port they dialed."""

    port = _scheme_port(facts) if facts.forwarded else _port_of(facts)
    return _may_reach(facts, facts.device, facts.serves, port)


def _edge_policy(facts: RequestFacts) -> Reading:
    return _may_reach(facts, facts.device, facts.forwarder, _scheme_port(facts))


def _service_policy(facts: RequestFacts) -> Reading:
    return _may_reach(facts, facts.forwarder, facts.serves, _server_port(facts))


def _may_reach(facts: RequestFacts, source: tailnet.Device | None, target: tailnet.Device | None, port: int) -> Reading:
    if source is None or target is None:
        missing = "your device" if source is None else "HQ's machine"
        return Reading.unavailable(
            note=f"{capfirst(missing)} not found",
            evidence=f"port {port}",
            detail=f"{capfirst(missing)} is not on the tailnet HQ read.",
        )
    if facts.tailnet_lapsed:
        return _TAILNET_LAPSED
    known = facts.known
    verdict = tailnet.may_reach(source.key, target.key, port, known)
    owners = tailnet.alias_owners(known)
    if not verdict.known:
        said = f"{facts.named(source)} to {facts.named(target)} on {port}"
        return Reading.unavailable(evidence=said, detail=verdict.detail)
    # The grant itself: the rule is what an operator would go and change.
    rules = tuple(
        f"{', '.join(tailnet.as_devices(rule.who or ['?'], owners))} to "
        f"{'; '.join(tailnet.by_device(rule.to or ['?'], owners))}"
        for rule in verdict.rules
    )
    evidence = ", ".join(tailnet.as_devices(verdict.via, owners)) or f"port {port}"
    return Reading.judged(verdict.allowed, evidence=evidence, note=verdict.detail, rules=rules)


def _scheme_port(facts: RequestFacts) -> int:
    return 443 if facts.secure else 80


def _port_of(facts: RequestFacts) -> int:
    _host, port = split_host_port(facts.host)
    return int(port) if port.isdigit() else _scheme_port(facts)


def _server_port(facts: RequestFacts) -> int:
    """The port the forwarding peer actually reached on HQ."""

    value = str(facts.request.META.get("SERVER_PORT", "") or "")
    return int(value) if value.isdigit() else _port_of(facts)


def _device(facts: RequestFacts) -> Reading:
    """Being in the inventory means the tailnet has seen this machine, not
    that it will carry traffic for it: a device pending approval is admitted
    to nothing, and under tailnet lock an unsigned node is filtered out by
    every peer while reporting itself healthy."""

    device = facts.device
    if device is None and not facts.known:
        return Reading.unavailable(detail="HQ has not read the tailnet.")
    if device is None and not facts.tailnet_current:
        # A device that joined or changed address since an old reading is
        # missing from it, which is no disagreement.
        return Reading.unavailable(detail="The last tailnet read has no device at this address.")
    if device is None:
        return Reading.unmet(detail="No device on the tailnet has this address.")
    if facts.tailnet_lapsed:
        return _TAILNET_LAPSED
    named = facts.named(device)
    if device.authorized is None:
        return Reading.unavailable(evidence=named, detail=f"HQ has not read whether {named} has been approved.")
    if not device.authorized:
        return Reading.unmet(named, note=f"{named} is on the tailnet but has not been approved.")
    expiry = (
        ended(f" Its node key {_expiry_phrase(device.key_expires)}")
        if device.key_expires
        else " Its node key does not expire."
    )
    return Reading.met(
        named, detail=f"{facts.named(device)} is on the tailnet, {owned_by(device)}, and approved.{expiry}"
    )


def _locked(facts: RequestFacts) -> bool:
    """A device with a lock reading, or one the tailnet calls unsigned: with no
    device, the check above already said no node answers; with neither, lock
    is not known to be off."""

    return facts.device is not None and (bool(facts.lock) or bool(facts.device.lock_error))


def _lock(facts: RequestFacts) -> Reading:
    """Whether this node's key was signed, or merely handed out: every check
    above trusts that the coordination server distributed the right key, and
    tailnet lock alone removes that trust."""

    device = facts.device
    lock = facts.lock
    # The device sweep's own word that lock filters this node, which holds
    # with no lock reading, or against an older one that read lock off.
    if device is not None and device.lock_error:
        return Reading.unmet(
            "Unsigned",
            note=f"{facts.named(device)} has no valid tailnet lock signature, so other devices ignore it. {device.lock_error}",
        )
    if not lock.get("enabled"):
        return Reading.unavailable("Lock off", detail="Tailnet lock is off, so node keys are not signed.")
    if facts.tailnet_lapsed:
        return _TAILNET_LAPSED
    return Reading.met(
        dotted("Signed", counted(len(lock.get("signers") or ()), "signing key", "signing keys")),
        detail=f"Tailnet lock is on and {facts.named(device)}'s node key has a valid signature.",
    )


# What an agent's token call is told of its device, by its standing
# (``agent_devices.DeviceStanding``): a token has no session to compare, so the
# person's approval of the device for that agent is the link between them and
# its tailnet owner.
_AGENT_DEVICE = {
    "approved": (Standing.MET, "{approver} approved {agent} on this device."),
    "awaiting": (Standing.UNMET, "{agent} is not approved on this device yet. Approve it on HQ's Agents page."),
    "blocked": (Standing.UNMET, "{agent} is blocked on this device. Allow it again on HQ's Agents page."),
    "unplaceable": (Standing.UNMET, "The tailnet could not place {agent}'s call on a device, so it was refused."),
    "unplaced": (Standing.UNAVAILABLE, "This deployment has no tailnet, so {agent}'s own rules apply."),
}


def _is_agent(facts: RequestFacts) -> bool:
    return bool(facts.identity.agent)


def _is_person(facts: RequestFacts) -> bool:
    return not facts.identity.agent


def _agent_device(facts: RequestFacts) -> Reading:
    """Whether a person approved the device an agent's call came from for it."""

    identity = facts.identity
    standing, detail = _AGENT_DEVICE[identity.device_standing]
    evidence = dotted(
        capfirst(identity.device_standing),
        f"device owner {identity.tailnet_user}" if identity.tailnet_user else "",
        approved_words(identity.approved_by),
    )
    said = detail.format(agent=identity.agent, approver=identity.approved_by or "An operator")
    if standing is Standing.UNAVAILABLE:
        return Reading.unavailable(evidence=evidence, detail=said)
    return Reading.judged(standing is Standing.MET, evidence=evidence, note=said)


def _owner(facts: RequestFacts) -> Reading:
    """The independently observed device owner beside the signed-in person."""

    identity = facts.identity
    if not identity.tailnet_user:
        return Reading.unavailable("No device owner reported", detail="The tailnet reports no owner for this device.")
    session_principal = identity.email or identity.username or "unnamed session"
    paired = f"{identity.tailnet_user} ↔ {session_principal}"
    if not identity.corroborated and not identity.conflicted:
        return Reading.unavailable(
            evidence=paired, detail="Single sign-on did not link this device's tailnet owner to your HQ account."
        )
    if identity.agreement_basis == SSO_LINK:
        return Reading.met(
            dotted(
                f"Device owner {identity.tailnet_user}",
                f"single sign-on {identity.provider_principal}",
                f"signed in as {session_principal}",
            ),
            detail="You signed in with your Tailscale account, and Tailscale says that account owns this device.",
        )
    if identity.corroborated:
        return Reading.met(paired, detail="The tailnet account that owns this device is the account signed in to HQ.")
    return Reading.unmet(
        paired,
        detail="A different tailnet account owns this device. Check who owns the device and who is signed in.",
    )


def _forwarding(facts: RequestFacts) -> bool:
    return facts.forwarded


def _forwarder(facts: RequestFacts) -> Reading:
    device = facts.forwarder
    if not facts.forwarding.trusted:
        return Reading.unmet(facts.peer, detail=UNTRUSTED_FORWARDER)
    trusted = f"in {trusted_as_proxy_by(facts.peer)}, a network on HQ's list of trusted proxies"
    if device is None:
        return Reading.met(facts.peer, detail=ended(f"This address is {trusted}"))
    return Reading.met(facts.named(device), detail=ended(f"{facts.named(device)} holds this address, {trusted}"))


def _proxy_headers_apply(facts: RequestFacts) -> bool:
    """Whether the proxy the headers are read of may have forwarded this: HQ
    reads HQ's name on it, or on no proxy at all."""

    return facts.forwarding.trusted and facts.proxy in {"", NPM_HOST.kind}


def _proxy_headers(facts: RequestFacts) -> Reading:
    """A proxy's redundant forwarding headers, cross-checked without granting
    them authority: the ones its kind declares as ``forwarding_headers``."""

    client_header, scheme_header = FORWARDING_HEADERS
    proxy = operator_label(NPM_HOST.kind)

    def header(name: str) -> str:
        return str(facts.request.META.get(f"HTTP_{name.upper().replace('-', '_')}", "") or "").strip()

    real = header(client_header)
    scheme = header(scheme_header).lower()
    if not real or not scheme:
        return Reading.unavailable(
            "Headers incomplete", detail=ended(f"The proxy did not send both {client_header} and {scheme_header}")
        )
    real_host = split_host_port(real)[0]
    expected_scheme = "https" if facts.secure else "http"
    agrees = real_host == facts.address and scheme == expected_scheme
    return Reading.judged(
        agrees,
        evidence=dotted(f"{client_header}={real_host or 'missing'}", f"{scheme_header}={scheme or 'missing'}"),
        note=(
            f"{proxy}'s {client_header} and {scheme_header} headers match the address and scheme HQ used."
            if agrees
            else f"{proxy}'s {client_header} or {scheme_header} header differs "
            "from the address or scheme HQ used. Check the proxy's forwarding settings."
        ),
    )


def _observer(facts: RequestFacts) -> Reading:
    """Whether observer-relative link data is evidence about HQ."""

    observer, serving = facts.observer, facts.serving
    if observer is None:
        return Reading.unavailable(detail="The tailnet reading does not say which machine measured this link.")
    if not serving.verified:
        return Reading.unavailable(
            "HQ's machine not found",
            evidence=facts.named(observer),
            detail="HQ could not find its own tailnet machine.",
        )
    if serving.device and observer.key == serving.device.key:
        return Reading.met(
            facts.named(observer),
            detail="The machine that measured this link is the machine HQ runs on.",
        )
    return Reading.unmet(
        dotted(f"Measured by {facts.named(observer)}", f"HQ runs on {facts.named(serving.device)}"),
        detail="A different machine measured this link.",
    )


def _expiry_phrase(stamp: str) -> str:
    """When a node key runs out, in the tense that fits."""

    parsed = moment(stamp)
    return "has an expiry HQ could not read" if parsed is None else expiry_words(parsed)


def _gate(facts: RequestFacts) -> Reading:
    """Whether HQ refuses everything else before it authenticates anything,
    and this request's own address is in a private range it lets in."""

    enforced = settings.SEVERINO_ENFORCE_TRUSTED_NETWORK
    return Reading.judged(
        enforced and facts.channel.private,
        evidence="Enforced" if enforced else "Not enforced",
        detail=(
            "HQ refuses any address outside its private ranges before sign-in."
            if enforced
            else "HQ is not checking which address a request comes from."
        ),
    )


def _session(_facts: RequestFacts) -> Reading:
    """Whether the cookie carrying this session can leave where it was set."""

    secure = bool(settings.SESSION_COOKIE_SECURE)
    http_only = bool(settings.SESSION_COOKIE_HTTPONLY)
    same_site = str(settings.SESSION_COOKIE_SAMESITE or "")
    name = settings.SESSION_COOKIE_NAME
    # The `__Host-` prefix is the only one of these the browser enforces
    # against somebody else: a promise no sibling host can have written it.
    holds = secure and http_only and bool(same_site) and name.startswith("__Host-")
    return Reading.judged(
        holds,
        evidence=dotted(
            f"Secure={'on' if secure else 'off'}",
            f"HttpOnly={'on' if http_only else 'off'}",
            f"SameSite={same_site or 'unset'}",
            name or "unnamed",
        ),
        detail=(
            "HTTPS only, hidden from scripts, never sent from another site, and set only by this host."
            if holds
            else "The session cookie is missing a protection. Check Secure, HttpOnly, SameSite and the __Host- prefix."
        ),
    )


def _browser(_facts: RequestFacts) -> Reading:
    """What HQ tells the browser it is allowed to do with this page: the one
    boundary HQ cannot check from the inside, since it is enforced in someone
    else's browser, so the policy is stated here and violations reported back."""

    policy = dict(settings.SECURE_CSP or {})
    trusted_types = "'script'" in (policy.get("require-trusted-types-for") or ())
    scripts = tuple(policy.get("script-src") or ())
    # The nonce alone decides: 'strict-dynamic' makes a CSP3 browser ignore
    # 'self' and host sources, and nothing may allow inline script.
    nonce_only = CSP.NONCE in scripts and CSP.STRICT_DYNAMIC in scripts and CSP.UNSAFE_INLINE not in scripts
    framed = tuple(policy.get("frame-ancestors") or ()) == (CSP.NONE,)
    reports = bool(policy.get("report-uri") or policy.get("report-to"))
    holds = trusted_types and nonce_only and framed
    return Reading.judged(
        holds,
        evidence=dotted(
            "Trusted Types" if trusted_types else "no Trusted Types",
            "nonce and strict-dynamic" if nonce_only else "scripts by origin",
            "no framing" if framed else "framing allowed",
            "reported" if reports else "unreported",
        ),
        detail=(
            "Only scripts HQ tagged with a one-time code run. The page cannot be framed, and Trusted Types is on."
            if holds
            else "The content security policy is missing a rule that stops scripts HQ did not send."
        ),
    )


def _canonical(_facts: RequestFacts) -> Reading:
    """Whether plain HTTP is a way in, and whether the browser is told it
    isn't: HQ binds a plain port behind a proxy that terminates TLS, so only
    refusing plain HTTP and sending HSTS make "HTTPS" a fact about HQ."""

    redirected = bool(settings.SECURE_SSL_REDIRECT)
    hsts = int(settings.SECURE_HSTS_SECONDS or 0)
    subdomains = bool(settings.SECURE_HSTS_INCLUDE_SUBDOMAINS)
    holds = redirected and hsts > 0
    return Reading.judged(
        holds,
        evidence=dotted(
            "plain HTTP redirected" if redirected else "plain HTTP served",
            f"HSTS {Span(timedelta(seconds=hsts))}" if hsts else "HSTS not sent",
            "subdomains included" if hsts and subdomains else "",
        ),
        detail=(
            "HQ redirects plain HTTP to HTTPS and tells the browser to use HTTPS only for this name."
            if holds
            else "HQ serves plain HTTP on its port."
            if not redirected
            else "HQ redirects plain HTTP and sends no HSTS header."
        ),
    )


def _transport(facts: RequestFacts) -> Reading:
    tls = facts.secure
    over_tailnet = facts.channel.id == "tailnet"
    if over_tailnet and tls:
        detail = "WireGuard encrypts the link, and TLS encrypts the request inside it."
    elif over_tailnet:
        detail = "WireGuard encrypts this request. There is no TLS inside it."
    elif tls:
        detail = f"TLS encrypts this request.{' The caller is not on the tailnet.' if facts.tailnet_here else ''}"
    else:
        detail = "This request reached HQ without TLS."
    return Reading.judged(tls or over_tailnet, evidence=encryption(facts.channel, tls), note=detail)


GATE = Check(
    "gate",
    "Other networks are refused",
    _gate,
    "HQ answering the internet",
    None,
    unmet="Other networks are not refused",
    hop="hq",
    boundary="Application edge",
    mechanism="HQ's trusted-network setting",
    breaks=({"settings": {"SEVERINO_ENFORCE_TRUSTED_NETWORK": False}},),
)
TRANSPORT = Check(
    "transport",
    "The connection is encrypted",
    _transport,
    "",
    None,
    unmet="The connection is not encrypted",
    hop="network",
    boundary="Transport",
    mechanism="WireGuard and TLS",
    # Only a request off the tailnet can arrive unencrypted.
    breaks=(Break({"channel": "network", "secure": False}, also=("channel",)),),
    # WireGuard alone encrypts a plain request on the tailnet.
    keeps=({"secure": False},),
)
FORWARDER = Check(
    "forwarder",
    "HQ trusts the proxy that forwarded this",
    _forwarder,
    "",
    None,
    applies=_forwarding,
    unmet="An untrusted proxy forwarded this",
    hop="ingress",
    boundary="Forwarding identity",
    mechanism="HQ's list of trusted proxies",
    # The caller's own X-Forwarded-For, from a peer HQ does not trust.
    breaks=({"hops": (("192.0.2.1", IGNORED), (LAPTOP, JUDGED))},),
    keeps=(via_proxy(),),
)

# Read again by the proxy's hop, whose check the headers settle.
PROXY_HEADERS = Check(
    "proxy-evidence",
    "The proxy's headers agree",
    _proxy_headers,
    "",
    None,
    applies=_proxy_headers_apply,
    unmet="The proxy's headers disagree",
    tools=NPM_HOST.connection_providers,
    hop="ingress",
    boundary="Forwarding evidence",
    mechanism="The proxy's forwarding headers",
    breaks=(via_proxy(real_ip=STRANGER), via_proxy(scheme="http")),
    keeps=(via_proxy(),),
)

# Each check as a request meets it rather than by importance, so reading down
# is reading the path in: no single one is the reason HQ is not on the
# internet. A check of every HQ (its hop is HQ's own) says what it stops, which
# docs/Posture.md lists; one only the connection panel draws says no ``why``.
REQUEST_STANDARD: tuple[Check, ...] = (
    Check(
        "name",
        "The name is not in public DNS",
        _name,
        "",
        None,
        unmet="The name is in public DNS",
        tools=DNS_RECORD.connection_providers,
        hop="dns",
        boundary="Exposure",
        mechanism="Public DNS records",
        breaks=({"public_answers": ("203.0.113.7",)},),
    ),
    EDGE,
    Check(
        "channel",
        "The address is on the tailnet",
        _channel,
        "",
        None,
        unmet="The address is not on the tailnet",
        tools=TAILNET_TOOLS,
        hop="network",
        boundary="Network",
        mechanism="The tailnet address range",
        breaks=(
            {"channel": "network"},
            # A chain of proxies alone names no caller, so the gate let in the
            # proxy's private address, not the caller's.
            Break({"channel": "opaque"}, also=("gate",)),
        ),
    ),
    # Against the address claim above, because that is what it qualifies:
    # whether the packet had to arrive on the tailnet to be let in.
    FIREWALL,
    Check(
        "policy",
        "The tailnet policy allows this device",
        _policy,
        "",
        None,
        applies=lambda facts: not _proxied(facts),
        unmet="The tailnet policy does not allow this device",
        tools=TAILNET_TOOLS,
        hop="network",
        boundary="Zero trust policy",
        mechanism="The tailnet policy",
        breaks=({"devices": {"hq-host": {"reach": {443: ("tag:admin",)}}}},),
        # A proxy beside HQ forwards from loopback, which the tailnet never
        # sees: the hop the policy governs is still the caller's to HQ's node.
        keeps=({"hops": ((LAPTOP, JUDGED), ("127.0.0.1", PROXY))},),
    ),
    Check(
        "edge-policy",
        "The tailnet policy allows you to reach the proxy",
        _edge_policy,
        "",
        None,
        applies=_proxied,
        unmet="The tailnet policy does not allow you to reach the proxy",
        tools=TAILNET_TOOLS,
        hop="network",
        boundary="Zero trust policy",
        mechanism="The tailnet policy",
        breaks=(via_proxy(proxy_reach=("tag:admin",)),),
        keeps=(via_proxy(),),
    ),
    Check(
        "service-policy",
        "The tailnet policy allows the proxy to reach HQ",
        _service_policy,
        "",
        None,
        applies=_proxied,
        unmet="The tailnet policy does not allow the proxy to reach HQ",
        tools=TAILNET_TOOLS,
        hop="ingress",
        boundary="Zero trust policy",
        mechanism="The tailnet policy",
        breaks=(via_proxy(hq_reach=("tag:admin",)),),
        keeps=(via_proxy(),),
    ),
    Check(
        "device",
        "The tailnet knows this device",
        _device,
        "",
        None,
        unmet="The tailnet does not admit this device",
        tools=TAILNET_TOOLS,
        hop="device",
        boundary="Device identity",
        mechanism="The tailnet device list",
        breaks=(
            # Listed, and admitted to nothing until approved.
            {"devices": {"a-laptop": {"authorized": False}}},
            # A current reading with no device at the address.
            {"caller": "", "identity": {"tailnet_user": ""}},
        ),
    ),
    # Under the device claim, because it is what that claim rests on.
    Check(
        "tailnet-lock",
        "Node key signed by tailnet lock",
        _lock,
        "",
        None,
        applies=_locked,
        unmet="The node key is not signed by tailnet lock",
        tools=TAILNET_TOOLS,
        hop="device",
        boundary="Device identity",
        mechanism="Tailnet lock signature",
        breaks=(
            # Under lock an unsigned node is ignored by every peer.
            {"devices": {"a-laptop": {"lock_error": "No signature chains to a trusted key."}}},
            # The device sweep's word stands against a lock reading of off.
            {
                "devices": {"a-laptop": {"lock_error": "No signature chains to a trusted key."}},
                "lock": {"enabled": False},
            },
        ),
    ),
    Check(
        "identity-agreement",
        "You own this device",
        _owner,
        "",
        None,
        applies=_is_person,
        unmet="A different tailnet account owns this device",
        tools=TAILNET_TOOLS,
        hop="device",
        boundary="Identity correlation",
        mechanism="The session and the tailnet device owner",
        breaks=({"identity": {"username": "different", "email": "different@example.test"}},),
        # Two namespaces, joined by the account single sign-on linked.
        keeps=(
            {
                "identity": {
                    "username": "operator",
                    "email": "operator@example.test",
                    "tailnet_user": "operator@passkey",
                    "provider_principal": "operator@passkey",
                }
            },
        ),
    ),
    Check(
        "identity-agreement",
        "This device is approved for the agent",
        _agent_device,
        "",
        None,
        applies=_is_agent,
        unmet="This device is not approved for the agent",
        tools=TAILNET_TOOLS,
        hop="device",
        boundary="Identity correlation",
        mechanism="Device approval on the Agents page",
        breaks=tuple(
            {"identity": {"agent": "example-agent", "device_standing": standing}}
            for standing in ("awaiting", "blocked", "unplaceable")
        ),
        keeps=(
            {
                "identity": {
                    "agent": "example-agent",
                    "device_standing": "approved",
                    "approved_by": "example-operator",
                }
            },
        ),
    ),
    FORWARDER,
    PROXY_HEADERS,
    Check(
        "tailnet-observer",
        "HQ's own machine measured this link",
        _observer,
        "",
        None,
        unmet="Another machine measured this link",
        tools=TAILNET_TOOLS,
        hop="network",
        boundary="Transport attestation",
        mechanism="Tailscale on the machine that read the tailnet",
        breaks=({"observer": "a-laptop"},),
    ),
    GATE,
    SIGN_IN,
    Check(
        "session",
        "Session cookie is locked to this site",
        _session,
        "a cookie stolen or set by another host",
        None,
        unmet="The session cookie is missing a protection",
        hop="hq",
        boundary="Session",
        mechanism="HQ's cookie settings",
        breaks=(
            {"settings": {"SESSION_COOKIE_SECURE": False}},
            {"settings": {"SESSION_COOKIE_NAME": "sessionid"}},
        ),
    ),
    TRANSPORT,
    Check(
        "canonical",
        "HTTPS only",
        _canonical,
        "a downgrade to plain HTTP",
        None,
        unmet="Plain HTTP is a way in",
        hop="hq",
        boundary="Transport",
        mechanism="HTTPS redirect and HSTS",
        breaks=({"settings": {"SECURE_SSL_REDIRECT": False}}, {"settings": {"SECURE_HSTS_SECONDS": 0}}),
    ),
    Check(
        "browser",
        "Scripts only from HQ",
        _browser,
        "injected script",
        None,
        unmet="The content security policy is missing a rule",
        hop="hq",
        boundary="Browser boundary",
        mechanism="Content Security Policy",
        breaks=(
            {"settings": {"SECURE_CSP": {"script-src": [CSP.SELF, CSP.NONCE]}}},
            {"settings": {"SECURE_CSP": {"script-src": [CSP.NONCE, CSP.STRICT_DYNAMIC, CSP.UNSAFE_INLINE]}}},
            {"settings": {"SECURE_CSP": {"frame-ancestors": [CSP.SELF]}}},
            {"settings": {"SECURE_CSP": {"require-trusted-types-for": []}}},
        ),
    ),
)


_CHANNELS = {
    channel.id: channel
    for channel in (TAILNET_CHANNEL, NETWORK_CHANNEL, LOOPBACK_CHANNEL, OPAQUE_CHANNEL, ELSEWHERE_CHANNEL)
}


def _example(record: Mapping[str, Any]) -> RequestFacts:
    """The facts of the request ``record`` says: its devices by name, each
    read just now unless it says when, and which of them called, forwarded,
    serves HQ and measured the link."""

    known = {
        name: tailnet.Device.model_validate(
            {
                "name": name,
                "observed_at": timezone.now(),
                "authorized": True,
                **fields,
                "reach": [{"port": port, "who": who} for port, who in fields.get("reach", {}).items()],
            }
        )
        for name, fields in record["devices"].items()
    }
    return RequestFacts(
        request=SimpleNamespace(META=dict(record["meta"])),
        public_answers=tuple(record.get("public_answers", ())),
        name_read=record.get("name_read", True),
        address=record["address"],
        channel=_CHANNELS[record["channel"]],
        identity=Identity(**record["identity"]),
        host=record["host"],
        secure=record["secure"],
        forwarding=Forwarding(record["address"], tuple(record["hops"])),
        known=known,
        device=known.get(record["caller"]),
        forwarder=known.get(record["forwarder"]),
        serving=ServingDeviceResolution(
            known.get(record["serves"]), verified=record["placed"], basis="its own address"
        ),
        observer=known.get(record["observer"]),
        lock=dict(record["lock"]),
        edge=record["edge"],
        firewall=record["firewall"],
    )


_LONG_AGO = datetime(2000, 1, 1, tzinfo=UTC)

EXAMPLES = Examples(
    checks=REQUEST_STANDARD,
    subject=_example,
    kept=KEPT,
    unread=(
        # A fresh install has read no tailnet: no device is missing from one.
        {
            **KEPT,
            "devices": {},
            "caller": "",
            "serves": "",
            "placed": False,
            "observer": "",
            "lock": {},
            "identity": {**PERSON, "tailnet_user": ""},
        },
        # Who owns the device and who signed in, in two namespaces nothing linked.
        {**KEPT, "identity": {**PERSON, "tailnet_user": "operator@passkey"}},
        # An agent's call where no tailnet places it.
        {**KEPT, "identity": {**PERSON, "agent": "example-agent", "device_standing": "unplaced"}},
        # A port the sweep asked the policy nothing about, by address.
        {**KEPT, "host": f"{HQ_HOST}:8443"},
        # Lock off: no node key is signed.
        {**KEPT, "lock": {"enabled": False}},
        # HQ's own machine not placed, so the observer is no evidence about it.
        {**KEPT, "placed": False},
        # A name in no domain HQ reads, on a tailnet it read too long ago.
        {
            **KEPT,
            "name_read": False,
            "devices": {name: {**fields, "observed_at": _LONG_AGO} for name, fields in KEPT["devices"].items()},
        },
        # An old reading from before this device joined.
        {
            **KEPT,
            "devices": {name: {**fields, "observed_at": _LONG_AGO} for name, fields in KEPT["devices"].items()},
            "caller": "",
            "lock": {},
            "identity": {**PERSON, "tailnet_user": ""},
        },
    ),
)
