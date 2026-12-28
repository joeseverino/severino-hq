"""HQ's own security checks: those beyond what every HQ enforces (docs/Security-Checks.md).

With ``SEVERINO_POSTURE=advanced`` each unmet check is also a finding.
"""

from dataclasses import dataclass, replace
from typing import Any

from django.conf import settings
from django.utils.text import get_text_list

from hq.domains.control_plane.connection_kinds import CONNECTION_CREDENTIALS
from hq.domains.control_plane.provider_adapters.tailscale import TAILNET_POLICY_KIND
from hq.platform.core.network import admits_any
from hq.platform.core.oidc import sso_only
lazy from hq.domains.control_plane.observations.host import FIREWALL_KIND, TAILNET_LOCK_KIND
lazy from hq.domains.control_plane.providers import registry_label

from .action_links import ActionLink
from .checks import Check, Counted, Reading, Standing, tallied
from .findings.model import Level, opens
from .findings.standard import Measured, Per, Standard
from .findings.steps import Do, Yours
from .freshness import OUT_OF_DATE
from .reach import TAILNET
from .standards import Measurement, measure
from .tone import Tone
from .ui import counted, ended
from .url_query import with_query
lazy from . import cadence, page_reads, tailnet
lazy from .connections.catalog import connection_catalog
lazy from .connections.credential_findings import MISSING_PERMISSIONS, MISSING_PERMISSIONS_TITLE
lazy from .connections.credential_sight import standing as reading_standing
lazy from .connections.security import current, estate_readings, ingress_kinds, tailnet_policy_reading
lazy from .connections.setup import docs_url, setups
lazy from .facts import stored_snapshots
lazy from .github_estate import REPOSITORY_KIND
lazy from .hq_context.release_part import repository
lazy from .hq_self import hq_hostnames
lazy from .integration_validation import required_capability_names
lazy from .routes import reverse


def advanced() -> bool:
    return settings.SEVERINO_POSTURE == "advanced"


# What a check only a tailnet makes possible is about (``Check.tools``).
TAILNET_TOOLS = ("tailscale",)


def asked(tools: tuple[str, ...]) -> bool:
    """Whether a check about ``tools`` is one of this install: advanced
    security checks ask the whole standard of it, whatever it runs."""

    return advanced() or page_reads.here(tools)


def by_tailnet() -> bool:
    """Whether a tailnet is this install's private way in: it is asked of one
    and lets it in. Where the operator named another network instead, that is
    the way in, whatever HQ reads."""

    return asked(TAILNET_TOOLS) and admits_any(TAILNET)


def faulted(check: Check) -> bool:
    """Whether failing ``check`` is a fault: one of HQ's security checks, or one
    only a tailnet makes possible, is an open item until advanced security checks
    are enabled."""

    return advanced() or (check.tools != TAILNET_TOOLS and not any(check is held for held in STANDARD))


@dataclass(frozen=True, slots=True, kw_only=True)
class Inputs:
    """The proxy's and the host firewall's readings for HQ's name, and the connection families."""

    edge: Reading
    firewall: Reading
    groups: tuple[Any, ...]


def _observed(reading: Reading, kinds: tuple[str, ...]) -> Reading:
    """A provider's reading as judged, or where it could not be judged, why
    (``_not_read``), given what the reading held instead of an answer."""

    if reading.standing is Standing.UNAVAILABLE:
        return _not_read(kinds, held=reading.detail)
    return reading


def _not_read(kinds: tuple[str, ...], *, held: str = "") -> Reading:
    """A check HQ could not judge, and why, in words: no connection
    reads it (and which to add), no controller has run, the last read failed,
    no read has arrived yet, or ``held``, what the reading held instead of an
    answer."""

    if labels := page_reads.unconnected(kinds):
        return _offered(
            Reading.unavailable(note=f"No {labels} connection reads it", fix=f"connect {labels}", fix_url=_setup_url())
        )
    if not cadence.controller_standing().known:
        return _offered(
            Reading.unavailable("Not read yet", fix="run the controller", fix_url=reverse("control_plane:controller"))
        )
    stored = stored_snapshots()
    rows = [row for kind in kinds for row in stored.get(kind, ())]
    if failed := next((row for row in rows if reading_standing(row.kind, row).failed), None):
        said = failed.error or f"The last read of {registry_label(failed.kind)} failed"
        return Reading.unavailable(note=said.rstrip("."))
    if rows:
        labels = " and ".join(dict.fromkeys(registry_label(row.kind) for row in rows))
        return Reading.unavailable(note=held.rstrip(".") or f"The reading of {labels} has no data for this check")
    waited = " or ".join(dict.fromkeys(registry_label(kind) for kind in kinds)) or "it"
    return Reading.unavailable(note=f"Waiting on the first read of {waited}")


def _offered(reading: Reading) -> Reading:
    """``reading`` with the step a controller needs only where one can run."""

    return reading if cadence.controller_possible() else replace(reading, fix="", fix_url="")


def _setup_url() -> str:
    return reverse("control_plane:connections") + "#connection-setup-heading"


def _sign_in(_subject) -> Reading:
    if sso_only():
        return Reading.met(detail="No password sign-in is installed.")
    return Reading.unmet("Password sign-in installed", detail="Password sign-in is installed.")


# Of HQ's security checks, and measured on every request too (``request.standard``).
SIGN_IN = Check(
    "sign-in",
    "Sign-in is single sign-on only",
    _sign_in,
    "a guessed or reused password",
    Do("Turn password sign-in off in HQ's settings once single sign-on works.", label="Turn password sign-in off"),
    unmet="Password sign-in is installed",
    boundary="Human identity",
    mechanism="HQ's sign-in settings",
    # Changes to the request standard's kept request (``request.standard``),
    # the one standard of its two with examples, as for the two below.
    breaks=({"settings": {"AUTHENTICATION_BACKENDS": ["django.contrib.auth.backends.ModelBackend"]}},),
)


# The subject of HQ's security checks and of the request standard alike carries the
# proxy's and the firewall's readings, so each check below is stated once and
# reads them the same way on every page.
def _edge(subject) -> Reading:
    return _observed(subject.edge, tuple(ingress_kinds()))


def _firewall(subject) -> Reading:
    return _observed(subject.firewall, (FIREWALL_KIND,))


def _tailnet_policy(_inputs) -> Reading:
    return _observed(tailnet_policy_reading(), (TAILNET_POLICY_KIND,))


def _tailnet_lock(_inputs) -> Reading:
    lock = tailnet.policy().lock
    if lock is None or not current(TAILNET_LOCK_KIND):
        return _not_read((TAILNET_LOCK_KIND,), held=OUT_OF_DATE if lock else "")
    keys = len(lock.signers)
    return Reading.met(counted(keys, "signing key", "signing keys")) if lock.enabled else Reading.unmet("Off")


def _scope(inputs) -> Reading:
    """One judgment of every credential, from what the checks of its abilities
    found (``connection_catalog``): a permission missing, a write granted that
    nothing HQ does uses, or full account access where the service offers a
    scoped token (its setup lists permissions), is unmet; one HQ could not
    check is not read; a login whose service offers nothing narrower is met,
    as the best that service allows. Its connections page breaks the count down."""

    scoped = {setup.provider for setup in setups() if setup.permissions}
    pairs = tuple(
        (group, connection) for group in inputs.groups for connection in group.connections if connection.abilities
    )

    def having(*found: str) -> tuple:
        return tuple(pair for pair in pairs if any(state.evidence in found for state in pair[1].abilities))

    def named(said: str, found) -> Counted:
        return Counted(said, tuple(sorted({connection.instance.label for _group, connection in found})), "connection")

    missing = having("missing")
    broad = tuple(pair for pair in having("coarse") if pair[1].instance.kind in scoped)
    surplus = tuple(pair for pair in pairs if pair[1].instance.surplus_scopes)
    if missing or broad or surplus:
        found = (
            named("missing a permission", missing),
            named("with full account access", broad),
            named("with a write HQ does not use", surplus),
        )
        counts = tuple(each for each in found if each.names)
        # A permission missing, or a write HQ does not use, is the
        # credential's own finding to raise, so this check raises one only
        # for full account access a scoped token would narrow, and otherwise
        # points at that finding.
        stated = "" if broad else MISSING_PERMISSIONS
        unused = get_text_list([scope for _group, held in surplus for scope in held.instance.surplus_scopes], "and")
        return Reading.unmet(
            tallied(counts),
            read_capabilities=_gates_of(group for group, _connection in (*missing, *broad, *surplus)),
            note="A credential lacks a permission HQ needs."
            if missing
            else "A credential has full account access. Use a scoped token."
            if broad
            else ended(f"A credential has unused permissions: {unused}"),
            counts=counts,
            stated_by=stated,
            fix=MISSING_PERMISSIONS_TITLE if stated else "",
            fix_url=with_query(reverse("control_plane:findings"), {"rule": stated}) if stated else "",
        )
    if not pairs:
        return _offered(
            Reading.unavailable(
                "No connection reads or changes anything yet", fix="add a connection", fix_url=_setup_url()
            )
        )
    # Each connection counted once, by what its own row says of its
    # credential (``ConnectionView.authority``), so the parts add up to them.
    # What was not read comes first, then what passed.
    by: dict[str, list] = {}
    for pair in pairs:
        by.setdefault("keyless" if pair[1].keyless_use else pair[1].authority, []).append(pair)
    unread = named("not reported", by.get("unknown", ()))
    whole = named("with nothing narrower offered", by.get("whole_account", ()))
    passed = (named("checked", by.get("proven", ())), named("need no key", by.get("keyless", ())))
    counts = tuple(each for each in (unread, whole, *passed) if each.names)
    if unread.names:
        return Reading.unavailable(
            evidence=tallied(counts),
            detail="HQ cannot confirm these credentials are limited to what it needs.",
            counts=counts,
        )
    keyed = len(pairs) - len(by.get("keyless", ()))
    checked = (
        counted(keyed, "credential checked", "credentials checked")
        if keyed
        else counted(len(pairs), "connection needs no key", "connections need no key")
    )
    detail = (
        "These services offer nothing narrower than full account access."
        if whole.names
        else "Each service confirmed the permissions HQ needs."
    )
    return Reading.met(checked, detail=detail, counts=counts)


def _gates_of(groups) -> tuple[str, ...]:
    """The union of the read gates of the connection families named."""

    return tuple(dict.fromkeys(name for group in groups for name in required_capability_names(group.spec)))


def _approval(_inputs) -> Reading:
    found = repository(None)
    if found is None:
        return _not_read((REPOSITORY_KIND,))
    production = found.production_environment
    if production is None:
        return Reading.unmet("No production environment")
    reviewers = production.get("reviewers") or ()
    return Reading.met(f"Reviewers: {', '.join(reviewers)}") if reviewers else Reading.unmet("No reviewers")


# Of HQ's security checks, and drawn on a request's path too (``request.standard``),
# where only a reading of it exists.
EDGE = Check(
    "edge",
    "The proxy lets in tailnet addresses only",
    _edge,
    "the proxy exposing HQ beyond the tailnet",
    Do(
        "Have the proxy answer HQ's name to the two tailnet ranges and refuse every other address.",
        label="Admit the tailnet only",
    ),
    applies=lambda subject: subject.edge is not None and by_tailnet(),
    unmet="The proxy lets in more than the tailnet",
    tools=TAILNET_TOOLS,
    hop="ingress",
    boundary="Reverse proxy edge",
    mechanism="The proxy's address rule",
    breaks=({"edge": Reading.unmet("Any address")},),
)
FIREWALL = Check(
    "host-firewall",
    "The firewall requires the tailnet interface",
    _firewall,
    "a forged tailnet address arriving another way",
    Do(
        "Accept HQ's port only on the tailnet interface in the host firewall.",
        label="Accept HQ's port on the tailnet only",
    ),
    applies=lambda subject: subject.firewall is not None and by_tailnet(),
    unmet="The firewall accepts HQ's port by address alone",
    tools=TAILNET_TOOLS,
    hop="machine",
    boundary="Network",
    mechanism="The host firewall's rule for HQ's port",
    breaks=({"firewall": Reading.unmet("By address")},),
)
# Of HQ's security checks, and of the connections standard (``connections.security``).
SCOPE = Check(
    "scope",
    "Tokens hold the permissions HQ uses, and no more",
    _scope,
    "a stolen token reaching the whole account",
    Do("Give the connection a scoped token holding the permissions it lists.", label="Give it a scoped token"),
    unmet="A token lacks a permission or reaches further than it must",
    boundary="Credentials",
    mechanism="Each connection's permission check",
    # Changes to the connections standard's kept connection (``connections.security``).
    breaks=(
        {"evidence": ["coarse"]},
        {"evidence": ["verified", "missing"]},
        {"surplus": ["Zone Settings Write (zone)"]},
    ),
    # A login whose service offers nothing narrower is met.
    keeps=tuple(
        {"kind": provider, "evidence": ["coarse"]}
        for provider, held in CONNECTION_CREDENTIALS.items()
        if held == "coarse"
    ),
)

# ``why`` is what each stops, read after "Stops" in its sentence.
STANDARD: tuple[Check, ...] = (
    EDGE,
    FIREWALL,
    Check(
        "tailnet-policy",
        "The tailnet policy has no allow-all rule",
        _tailnet_policy,
        "any device on the tailnet opening HQ",
        Do("Replace the allow-all rule with grants that name who reaches HQ.", label="Replace the allow-all rule"),
        unmet="The tailnet policy lets every device reach every device",
        tools=TAILNET_TOOLS,
        boundary="Zero trust policy",
        mechanism="The tailnet policy",
    ),
    Check(
        "tailnet-lock",
        "Tailnet lock is on",
        _tailnet_lock,
        "a device added to your tailnet without your key",
        Do("Enable tailnet lock, with signing keys on devices you hold.", label="Enable tailnet lock"),
        unmet="Tailnet lock is off",
        tools=TAILNET_TOOLS,
        boundary="Device identity",
        mechanism="Tailnet lock, read by the host's own daemon",
    ),
    SIGN_IN,
    SCOPE,
    Check(
        "approval",
        "Deploys wait for your approval",
        _approval,
        "a merge reaching production before you see it",
        Do(
            "Add yourself as a required reviewer on the repository's production environment.",
            label="Add yourself as a reviewer",
        ),
        unmet="Deploys do not wait for approval",
        tools=("github_app",),
        boundary="Release",
        mechanism="The production environment's reviewers, read by the GitHub App",
    ),
)


def security_checks(inputs: Inputs) -> Measurement:
    """HQ against its security checks: under advanced security checks an unmet check is a
    fault; otherwise an open item, shown quietly."""

    return measure(inputs, STANDARD, enforced=advanced())


def estate_inputs(groups) -> Inputs:
    """The subject of HQ's security checks, read from the estate's shared readings."""

    edge, firewall = estate_readings(next(iter(hq_hostnames()), ""))
    return Inputs(edge=edge, firewall=firewall, groups=tuple(groups))


def estate_security_checks(groups) -> Measurement:
    """For callers that have not read the proxy's and firewall's readings for HQ."""

    return security_checks(estate_inputs(groups))


def guide() -> str:
    return docs_url("Security-Checks.md")


def _hq(estate) -> tuple[Measured, ...]:
    """HQ, under advanced security checks, measured from the connections its reader may read."""

    if estate.principal is None or not advanced():
        return ()
    return (Measured(measurement=estate_security_checks(connection_catalog(principal=estate.principal))),)


def _panel() -> ActionLink:
    """The connection page's list of HQ's security checks."""

    return opens("Open security checks", f"{reverse('connection')}#security-checks-heading")


SECURITY_CHECKS = Standard(
    name="security-check-unmet",
    title="A security check is not met",
    levels=(Level(Tone.ATTENTION, "advanced security checks are enabled and one is not met"),),
    checks=STANDARD,
    subjects=_hq,
    raises=Per.CHECK,
    remedy=Yours(Do("Meet the check, or turn advanced security checks off.", label="Meet the check")),
    primary=_panel,
)
RULES = (SECURITY_CHECKS.rule(read_through="connections"),)
