"""Application-level principals and capability enforcement."""

from collections.abc import Iterable
from dataclasses import KW_ONLY, dataclass, field, replace
from enum import StrEnum
from typing import TYPE_CHECKING, Self
from urllib.parse import urlsplit

from django.utils.http import url_has_allowed_host_and_scheme
lazy from django.contrib.auth import get_user_model
lazy from django.contrib.auth.base_user import AbstractBaseUser
lazy from django.contrib.auth.models import AnonymousUser, User
lazy from django.http import HttpRequest, QueryDict
lazy from django.views.generic.edit import FormMixin

from .record_errors import HostRefusal, RecordNotFound
from .refusal_codes import Code
from .titled import Titled
lazy from . import roles
lazy from .agent_registry import identity_of
lazy from .asks import AskMixin
lazy from .domains import host_records
lazy from .doors import is_hq
lazy from .linked_accounts import signed_in_as
lazy from .plugins import composition, declared_records, plugin_capabilities
lazy from .record_errors import Refused
lazy from .records.declaration import Records
lazy from .routes import routed_to
lazy from .url_query import with_query

if TYPE_CHECKING:
    from .roles import Resolution


class Capability(StrEnum):
    READ = "read"
    # The audit trail is a security log. Free-text search over it is granted
    # apart from baseline reads, so a viewer and an agent granted only READ
    # never hold it implicitly.
    READ_AUDIT_LOG = "read_audit_log"
    # An outbound read, granted apart from baseline READ for the same reason:
    # it spends a third party's rate limit and discloses what HQ is asking
    # about, so an agent holds it only where its grant names it.
    LOOK_UP_PUBLIC_RECORDS = "look_up_public_records"
    # A record domain's write_<resource> and delete_<resource> are not listed
    # here: they derive from its ``Records`` declaration.
    # The operator's own calendar: appointments, visits, plans. Personal, so
    # an agent reads and writes it only where its grant names it.
    READ_CALENDAR = "read_calendar"
    WRITE_CALENDAR = "write_calendar"
    MANAGE_CONTACTS = "manage_contacts"
    SYNC_DOCUMENTATION = "sync_documentation"
    # Reads a sensitive or restricted doc whole: its record, its paths and
    # notes, and the links other records keep to it. Held only by a person
    # (``HELD_ONLY_AT``), so no agent's token reads past the AI-export rule
    # (``application.sensitivity``) whatever its grant says, and a person reads
    # in HQ what HQ holds.
    READ_SENSITIVE_DOCUMENTATION = "read_sensitive_documentation"
    PRUNE_DOCUMENTATION = "prune_documentation"
    DELETE_CALENDAR = "delete_calendar"
    MANAGE_INFRASTRUCTURE = "manage_infrastructure"
    REQUEST_CERTIFICATE_RENEWAL = "request_certificate_renewal"
    # Hands HQ a receipt's file. Held only at the operator's own interfaces
    # (``HELD_ONLY_AT``): a file arrives through a person, never a token.
    UPLOAD_RECEIPT = "upload_receipt"
    # Makes a scanned commit the playbooks HQ runs, or sets it aside. Held at
    # the operator's own interfaces: an agent may refresh, and a person decides
    # what of the repository HQ runs.
    ADOPT_PLAYBOOKS = "adopt_playbooks"
    # A person's own decisions, held only in the browser (``HELD_ONLY_AT``): no
    # credential approves what a credential asked for, or pauses or grants agents.
    DECIDE_APPROVALS = "decide_approvals"
    GOVERN_AGENTS = "govern_agents"
    # A person's own view (their theme and calendar choices), pins and
    # dismissed notifications. Held by a principal with a person behind it
    # (``NEEDS_A_PERSON``): a machine's token is nobody's, so it has none of
    # them to keep. A viewer holds ``SET_PREFERENCES``, since what it changes
    # reaches no one else's pages.
    SET_PREFERENCES = "set_preferences"
    PIN_FAVORITES = "pin_favorites"
    DISMISS_NOTIFICATIONS = "dismiss_notifications"
    # The dashboard everyone's pages share: its weather point, panel names and
    # machine tiles. An operator's, and decided by a person (``NEEDS_A_PERSON``).
    ARRANGE_DASHBOARD = "arrange_dashboard"
    # Which of HQ's optional sections are on, for everyone. An operator's, and
    # decided by a person (``NEEDS_A_PERSON``).
    ARRANGE_SECTIONS = "arrange_sections"
    # Ends a person's sessions when the identity provider signs them out. Held
    # only by HQ itself (``HELD_ONLY_AT``): the provider's signed logout token
    # is its credential, so no person or token signs anyone out through it.
    END_SESSIONS = "end_sessions"
    # Shows stand-in values in place of real ones in one browser. Held only by
    # a person (``HELD_ONLY_AT``): the mode lives in a browser's session, so
    # no agent is offered it.
    SHOW_DEMO = "show_demo"
    # Connects its person's own account elsewhere, or ends that. Held only by
    # a person (``HELD_ONLY_AT``), so no agent lends itself a person's name.
    CONNECT_ACCOUNT = "connect_account"


# Every interface a principal or a record names, declared once here, so a
# comparison or a record elsewhere reads the constant and a misspelling fails
# to import rather than to match.
#
# A person signed in to the web interface.
WEB_INTERFACE = "web"
# The host's own shell: the operator's management commands.
CLI_INTERFACE = "cli"
# Who acts at the shell: whoever holds the host's account.
CLI_ACTOR = "local-operator"
# The agent doors: the MCP server and the machine API.
MCP_INTERFACE = "mcp"
API_INTERFACE = "api"
# The URL namespace the machine API's routes resolve under, which tells a
# request through that door from one through the web.
API_NAMESPACE = "hq_api"
# What the MCP mount names each request, until a tool binds an operation of its own.
MCP_OPERATION = Titled("mcp", "An agent connected over MCP")
# Work HQ runs from its job queue, attributed to whoever started it.
JOB_INTERFACE = "job"
# The controller, reporting what it saw or applied on its own schedule.
CONTROLLER_INTERFACE = "controller"

# The interface of a person's own device (a phone app, a Shortcut), on
# whichever surface it called: a token whose client an administrator marked as
# one in the identity provider, the one record of which clients are. It stands
# as that person, with their browser's authority bounded by the token's grant;
# what keeps it safe is that every act names the device's client and revoking
# that client ends it alone
# (docs/Security.md#agents).
DEVICE_INTERFACE = "device"

# The interfaces where a request is a person's. The web surface is behind an
# identity provider and a passkey, so a click there is somebody, and a device is
# that person's own, so it holds whatever the browser holds. Any other token
# call is a credential, and a credential is whatever currently holds it.
#
# An allowlist rather than a list of the machine interfaces, so an interface
# added later is treated as a credential until somebody decides otherwise. The
# other order fails open: a new adapter would inherit a person's standing by
# not having been thought about.
INTERACTIVE_INTERFACES = frozenset({WEB_INTERFACE, DEVICE_INTERFACE})


# Operators: a person, or the host's own shell.
OPERATOR_INTERFACES = INTERACTIVE_INTERFACES | {CLI_INTERFACE}

# HQ reading its own records, on nobody's behalf (``internal_principal``).
INTERNAL_INTERFACE = "internal"

# The interfaces an agent's token reaches HQ through. Every principal there is
# an agent: held to its token's grant (``agent_grant``), stopped by the
# Agents pause, and what it asked for is an agent's request. A token proves which client presented it
# and, for a delegated grant, which person allowed that client, but nothing in
# it says the client is that person's own device rather than an agent they
# authorized, so only the identity provider's device scope, on a client the
# person registered in HQ, earns a token a person's standing, as
# ``DEVICE_INTERFACE``.
AGENT_SURFACES = frozenset({MCP_INTERFACE, API_INTERFACE})

# Capabilities held only at these interfaces, whatever a grant says: the two
# that would let an agent lift its own limits, HQ's own back-channel logout,
# the upload, whose bytes this keeps out of a hold, the audit log and an
# answer, adopting playbooks, which decides what code HQ runs, and reading
# a sensitive doc, which the AI-export rule keeps from agents. An agent's
# token that names one is refused it in ``Principal.require``, the first
# thing the capability runner asks, so nothing it sends is held for
# approval, stored or logged.
HELD_ONLY_AT: dict[str, frozenset[str]] = {
    Capability.UPLOAD_RECEIPT: OPERATOR_INTERFACES,
    Capability.ADOPT_PLAYBOOKS: OPERATOR_INTERFACES,
    Capability.DECIDE_APPROVALS: INTERACTIVE_INTERFACES,
    Capability.GOVERN_AGENTS: INTERACTIVE_INTERFACES,
    Capability.END_SESSIONS: frozenset({INTERNAL_INTERFACE}),
    Capability.SHOW_DEMO: INTERACTIVE_INTERFACES,
    Capability.CONNECT_ACCOUNT: INTERACTIVE_INTERFACES,
    Capability.READ_SENSITIVE_DOCUMENTATION: INTERACTIVE_INTERFACES,
}

# Capabilities that keep something of a person's, held only by a principal with
# a person behind it (``has_a_person``) on whatever interface it calls. An agent
# a person signed in may be granted them and acts on that person's own; a
# machine's token, the host's shell and HQ itself are nobody's, so
# ``Principal.require`` refuses them one whatever their grant says, and the
# catalog lists it to them as not permitted.
NEEDS_A_PERSON: frozenset[str] = frozenset(
    {
        Capability.SET_PREFERENCES,
        Capability.PIN_FAVORITES,
        Capability.DISMISS_NOTIFICATIONS,
        Capability.ARRANGE_DASHBOARD,
        Capability.ARRANGE_SECTIONS,
    }
)


def is_interactive(principal: Principal) -> bool:
    """Whether this act is a person's, rather than a credential's."""

    return principal.interface in INTERACTIVE_INTERFACES


def has_a_person(principal: Principal) -> bool:
    """Whether a person stands behind ``principal``: a web session's or a device's, or a token's a person signed in.

    The person (``person_of``) is a web session's actor, and otherwise the
    sign-in a token carried (``Principal.person_key``), which a device always
    has and an agent has when a person signed it in.
    """

    return is_interactive(principal) or bool(principal.person_key)


class AuthorizationError(HostRefusal, PermissionError):
    """Refused for want of a capability. Its message is written for the caller."""

    code = Code.FORBIDDEN

    @classmethod
    def naming(cls, said: str) -> Self:
        """The refusal whose words name the caller or the permission, which HQ's own ``Sentence`` holds none of."""

        return cls(Refused(said, code=cls.code))


class InsufficientScope(AuthorizationError):
    """Refused because ``principal``'s token did not carry ``scope``, a permission
    its person holds and a token could: a new one gets it through. HQ declares
    what a client is granted, so what to do about it starts on the Agents page.

    RFC 6750's ``insufficient_scope``, on both doors. A refusal a new sign-in
    cannot fix (the person's role, ``HELD_ONLY_AT``, HQ's own rules) stays a
    plain ``AuthorizationError`` or a ``PolicyDenied``.
    """

    code = Code.INSUFFICIENT_SCOPE

    scope: str

    @classmethod
    def of(cls, principal: Principal, scope: str) -> Self:
        # A machine's own grant is chosen permission by permission. A person's
        # agent or device is granted every one, and its sign-in asks for them.
        if not has_a_person(principal):
            fix = f"Grant it {scope!r} on HQ's Agents page, then get it a new token."
        else:
            again = "sign in on it again." if principal.interface == DEVICE_INTERFACE else "sign it in again."
            fix = f"Check that it is granted on HQ's Agents page, then {again}"
        refusal = cls.naming(
            f"{principal.interface} principal {principal.actor!r} lacks {scope!r}: its token does not carry it. {fix}"
        )
        refusal.scope = scope
        return refusal


class PasskeyNeeded(AuthorizationError):
    """Refused until its person uses their passkey for this one act (``CapabilitySpec.passkey``)."""

    code = Code.INSUFFICIENT_USER_AUTHENTICATION


class PolicyDenied(AuthorizationError):
    """Refused by operator policy rather than a missing grant."""

    code = Code.DENIED_BY_POLICY


def _permissions(declared: Iterable[Records], *kinds: str) -> frozenset[str]:
    return frozenset(getattr(records, kind) for records in declared for kind in kinds)


def host_capabilities() -> frozenset[Capability | str]:
    """Everything the host can grant now: its own capabilities and every record domain's.

    A principal meant to hold every grant, extensions' included, takes
    ``operator_capabilities()``.
    """

    off = {name for each in composition().off for name in each.permissions}
    return (frozenset(Capability) - off) | _permissions(host_records(), "write", "delete")


def declared_capabilities() -> frozenset[Capability | str]:
    """Everything the host could grant, with every section on: names no
    extension may take, whatever is off."""

    return frozenset(Capability) | _permissions(declared_records(), "write", "delete")


@dataclass(frozen=True, slots=True)
class Principal:
    actor: str
    interface: str
    capabilities: frozenset[Capability | str]
    _: KW_ONLY
    # The person who agreed to this act, where one had to. Empty for everything
    # else, which is almost everything: an operator clicking a button is their
    # own consent. It is carried on the principal rather than passed alongside
    # it so a replayed request keeps naming whoever asked for it, and the
    # record of who allowed it travels with the act instead of being looked up
    # afterwards from two rows that nothing joins.
    approved_by: str = ""
    # The identity provider's grant before any deployment cap; empty for
    # principals HQ constructs itself.
    granted: frozenset[str] = frozenset()
    # The sign-in key (``linked_accounts.sign_in_subject``) of the person a
    # token was signed in by, on a grant a person allowed; empty for a
    # machine's own token and for principals HQ constructs itself. It names
    # the person (``person_of``) whose own settings, pins and dismissals the
    # token acts on, a device's or an agent's alike.
    person_key: str = ""
    # What the token lacks that a new sign-in could add: each permission a
    # token could carry (``agent_grantable``) that this principal's person
    # holds and its grant left out. Empty for principals HQ constructs itself.
    grantable: frozenset[str] = frozenset()
    # The tailnet device a token's call came from, by Tailscale's stable id,
    # as its admission placed it (``agent_devices.place``); empty where HQ
    # could not place the call and for principals HQ constructs itself.
    device: str = ""
    # The held change (``ApprovalRequest``) whose decision ``approved_by``
    # took, by its id, where the consent was one; its entry says the rest.
    approval: str = ""
    # The person's role as their token's claims resolved it, which HQ keeps
    # when it is newer than its own (``agent_registry.observe``); None for
    # principals no person's token made.
    resolution: Resolution | None = None
    # When admission would refuse its token, as a POSIX time; None for a
    # principal no token made. The same caller, whichever token it holds.
    admitted_until: float | None = field(default=None, compare=False)
    # When its person used their passkey for this one act, as a POSIX time.
    # Only a browser's press proves one (``passkey.proof``), so every other
    # door leaves it None and a command that asks for it refuses.
    passkey_at: float | None = field(default=None, compare=False)

    @property
    def held(self) -> frozenset[Capability | str]:
        """Each capability it holds at its door, as ``require`` answers for one:
        its grant, less what only another door or a person holds."""

        elsewhere = frozenset(name for name in HELD_ONLY_AT if not could_hold(self.interface, (name,)))
        nobodys = frozenset() if has_a_person(self) else NEEDS_A_PERSON
        return self.capabilities - self.grantable - elsewhere - nobodys

    def permits(self, *capabilities: Capability | str) -> bool:
        """Whether this principal holds every capability named.

        The question `require` answers by raising. Both exist because callers
        divide cleanly in two: a handler enforcing authority wants the
        exception, and a surface deciding whether to draw a control wants a
        boolean, and a surface that has to catch an exception to render a
        menu ends up catching it in more places than it should.
        """

        try:
            self.require(*capabilities)
        except AuthorizationError:
            return False
        return True

    def require(self, *capabilities: Capability | str) -> None:
        """Raise on the first of ``capabilities`` this principal does not hold."""

        for capability in capabilities:
            self._require_one(capability)

    def _require_one(self, capability: Capability | str) -> None:
        name = capability.value if isinstance(capability, Capability) else capability
        # Asked first, since no grant or new sign-in gives a machine a person.
        if name in NEEDS_A_PERSON and not has_a_person(self):
            raise AuthorizationError.naming(
                f"{name!r} needs a signed-in account, and the {self.interface} principal {self.actor!r} "
                "is a machine token with none. Sign the agent in through your account."
            )
        # A Capability is a StrEnum, equal to and hashed as its value, so the
        # held set answers for a name as it stands.
        if name in self.grantable:
            raise InsufficientScope.of(self, name)
        if name not in self.capabilities:
            raise AuthorizationError.naming(f"{self.interface} principal {self.actor!r} lacks {name!r}.")
        if not could_hold(self.interface, (name,)):
            where = " or ".join(sorted(HELD_ONLY_AT[name]))
            raise AuthorizationError.naming(
                f"{name!r} is held only through {where}, never by a {self.interface} principal."
            )


def could_ever_hold(principal: Principal, capabilities: Iterable[Capability | str]) -> bool:
    """Whether ``principal``, granted anything, could hold every one of ``capabilities``.

    ``could_hold`` for its interface, and ``NEEDS_A_PERSON`` for whether a
    person stands behind it: what ``Principal.require`` refuses whatever the
    grant, so a catalog that lists only what its asker could run asks it.
    """

    needed = frozenset(str(capability) for capability in capabilities)
    return could_hold(principal.interface, needed) and (has_a_person(principal) or NEEDS_A_PERSON.isdisjoint(needed))


def could_hold(interface: str, capabilities: Iterable[Capability | str]) -> bool:
    """Whether a principal on ``interface`` could ever hold every one of ``capabilities``.

    The one reading of ``HELD_ONLY_AT``: a refusal at run time, a catalog that
    lists only what its asker could run, and the agent policy page that offers
    a rule only where an agent could use it all ask it.
    """

    for capability in capabilities:
        interfaces = HELD_ONLY_AT.get(capability)
        if interfaces is not None and interface not in interfaces:
            return False
    return True


class Requires:
    """A spec that names the capabilities it needs, and the one way to ask whether a principal may use it.

    Every registry's spec (a capability, a resource, a connection) inherits
    this, so ``authorize`` and ``permitted_to`` are the only questions asked of
    one: a refusal and a ``permitted`` flag cannot disagree.
    """

    __slots__ = ()
    required_capability: Capability | str | tuple[Capability | str, ...]

    @property
    def required_capabilities(self) -> tuple[Capability | str, ...]:
        if isinstance(self.required_capability, tuple):
            return self.required_capability
        return (self.required_capability,)

    def authorize(self, principal: Principal) -> None:
        """Raise unless ``principal`` holds every capability this spec requires."""

        principal.require(*self.required_capabilities)

    def permitted_to(self, principal: Principal) -> bool:
        """Whether ``principal`` may use this spec: ``authorize`` as a boolean."""

        return principal.permits(*self.required_capabilities)


def operator_capabilities() -> frozenset[Capability | str]:
    """Everything an operator holds: the host's grants and every installed extension's.

    The most any principal is granted, since an extension's MCP grants are a
    subset of its operator's (``plugins.MANIFEST_CHECKS``).
    """

    return host_capabilities() | plugin_capabilities("operator")


def web_principal(user: AbstractBaseUser | AnonymousUser) -> Principal:
    """A signed-in person in the browser, holding their role's capabilities and nothing without one."""

    if not user.is_authenticated:
        raise AuthorizationError("An authenticated web operator is required.")
    return Principal(user.get_username(), WEB_INTERFACE, roles.grants(roles.role_of(user)))


def person_of(principal: Principal) -> User | None:
    """The signed-in person a principal stands for (``has_a_person``); None for one that is nobody's."""

    if not has_a_person(principal):
        return None
    if principal.interface == WEB_INTERFACE:
        users = get_user_model()
        return users._default_manager.filter(**{users.USERNAME_FIELD: principal.actor}).first()
    # A token's actor is its client, so its person is whoever signed in as the
    # token's subject.
    return signed_in_as(principal.person_key)


def decides_as(principal: Principal) -> str:
    """The person whose decision ``principal``'s is, by the name ``consenter``
    finds them by: never a device's own, which is its client's and may be
    another person's username."""

    if principal.interface == WEB_INTERFACE:
        return principal.actor
    found = person_of(principal)
    return found.get_username() if found is not None else ""


def consenter(acting: Principal) -> Principal:
    """The person whose decision ``acting`` runs by: who approved it, which
    is done only at a person's own interfaces, else whoever asked."""

    return Principal(acting.approved_by, WEB_INTERFACE, acting.capabilities) if acting.approval else acting


def held_now(principal: Principal) -> Principal:
    """``principal`` holding what its person's role grants now, or for an
    agent no person signed in, its approver's: a step HQ takes later in its
    name is refused once that grant is gone. Nothing for one that is nobody's."""

    found = person_of(principal)
    if found is None and principal.approved_by:
        users = get_user_model()
        found = users._default_manager.filter(**{users.USERNAME_FIELD: principal.approved_by}).first()
    role = roles.role_of(found) if found is not None else ""
    return replace(principal, capabilities=roles.grants(role) if role else frozenset())


def asker_now(principal: Principal) -> Principal:
    """``principal`` holding what it could ask with now, for work it asked for
    itself: HQ and the host's shell what they always do, an agent nobody
    approved its newest token's grant within its person's role, and anyone
    else what ``held_now`` says, which is nothing for one that is nobody's."""

    if principal.approved_by:
        return held_now(principal)
    if is_agent(principal.interface):
        granted = identity_of(agent_subject(principal)).values_list("granted", flat=True).first() or ()
        held = roles.grants(roles.held_by(principal.person_key)) if principal.person_key else None
        return replace(principal, capabilities=agent_grant(granted, held))
    # A person is that person whatever they are named, and the shell is its door, never its name.
    own = principal.interface == CLI_INTERFACE or is_hq(principal.actor, principal.interface)
    if own and not principal.person_key:
        return replace(principal, capabilities=operator_capabilities())
    return held_now(principal)


def person(principal: Principal) -> User:
    """The signed-in person a principal is, for a use case that keeps something of theirs."""

    if not has_a_person(principal):
        raise AuthorizationError.naming(
            f"This needs a signed-in account, and a {principal.interface} principal is a machine token with none."
        )
    found = person_of(principal)
    if found is None:
        raise RecordNotFound("No HQ account matches this sign-in.")
    return found


def internal_principal(purpose: str) -> Principal:
    """HQ reading its own records, never on a caller's behalf."""

    return Principal(purpose, INTERNAL_INTERFACE, operator_capabilities())


def cli_principal() -> Principal:
    return Principal(CLI_ACTOR, CLI_INTERFACE, operator_capabilities())


def is_agent(interface: str) -> bool:
    """Whether a principal at ``interface``, or a request made there, is an agent's."""

    return interface in AGENT_SURFACES


# Between a client id and the sign-in key of its person in a subject. The key
# is a hex digest, so the subject is read apart from its last separator; a
# machine's client id holding one is told apart by its row
# (``agent_registry.identity_of``).
_SUBJECT_SEPARATOR = "@"


def agent_subject(principal: Principal) -> str:
    """The unit HQ answers for: one client as one person, or a machine's client alone.

    What a rule, a block, a retry key, a rate and a held ask are kept against,
    so one person's consent, answers and allowance are never another's who
    signed the same client in.
    """

    return subject_of(principal.actor, principal.person_key)


def subject_of(client_id: str, person_key: str) -> str:
    """The subject of ``client_id`` as the person ``person_key`` names, or of the client alone."""

    return client_id if not person_key else f"{client_id}{_SUBJECT_SEPARATOR}{person_key}"


def subject_parts(subject: str) -> tuple[str, str]:
    """A subject back to its client id and its person's sign-in key ("" for a machine's)."""

    client_id, separator, key = subject.rpartition(_SUBJECT_SEPARATOR)
    return (client_id, key) if separator else (subject, "")


def agent_principal(
    actor: str,
    interface: str,
    granted: frozenset[str],
    *,
    person_key: str = "",
    resolution: Resolution | None = None,
) -> Principal:
    """An agent holding its identity provider's grant, within that person's role
    for a token a person signed in, as ``resolution`` or HQ resolved it last.

    The one way a token becomes a principal, on every surface a token reaches,
    so the cap belongs to the agent rather than to the door it called through.
    """

    if not is_agent(interface):
        raise ValueError(f"{interface!r} is not an interface an agent reaches HQ through.")
    held = _held_by_person(person_key, resolution) if person_key else None
    capabilities = agent_grant(granted, held)
    return Principal(
        actor,
        interface,
        capabilities,
        granted=granted,
        person_key=person_key,
        grantable=_within(agent_grantable(), held) - capabilities,
        resolution=resolution,
    )


def agent_grantable() -> frozenset[str]:
    """Every permission an agent's token could carry and hold: what HQ and its
    extensions grant, less what ``HELD_ONLY_AT`` keeps from the agent doors.

    The one filter for what a token is held to (``agent_grant``), what a sign-in
    asks for (``scopes_supported``) and what a refusal tells a person to grant.
    """

    return frozenset(
        str(capability)
        for capability in operator_capabilities()
        if all(could_hold(surface, (capability,)) for surface in AGENT_SURFACES)
    )


def agent_grant(granted: Iterable[str], held: frozenset[Capability | str] | None = None) -> frozenset[str]:
    """What of an agent's ``granted`` is in force: what HQ grants that an agent's
    interface could hold, and within ``held``, what its person holds, for a
    token a person signed in.

    The one rule, for the principal a token becomes and the Agents page that shows it.
    """

    return _within(frozenset(granted) & agent_grantable(), held)


def _within(names: frozenset[str], held: frozenset[Capability | str] | None) -> frozenset[str]:
    """``names`` within what a person holds, or all of them for a token no person signed in."""

    return names if held is None else names & {str(capability) for capability in held}


def _held_by_person(person_key: str, resolution: Resolution | None) -> frozenset[Capability | str]:
    """What the person a token was signed in by holds, refusing the token when that is nobody with a role."""

    role = roles.held_by(person_key, resolution)
    if not role:
        raise AuthorizationError(
            "The account that signed this token in has no role in HQ: it is in no group HQ gives a role, "
            "or has never signed in to HQ. Sign in to HQ once with it, as a member of such a group."
        )
    return roles.grants(role)


def device_principal(
    actor: str,
    capabilities: frozenset[str],
    granted: frozenset[str],
    *,
    person_key: str,
    resolution: Resolution | None = None,
) -> Principal:
    """A person's own device, holding the capabilities its token carries within its person's role.

    ``actor`` is the device's client, so the audit log names the device and
    revoking that one client in the identity provider ends it. ``capabilities`` is the token's grant without the scope that
    marked it a device, so the standing widens nothing; ``granted`` is the
    whole grant, for the Agents page.
    """

    role = _held_by_person(person_key, resolution)
    held = capabilities & role
    return Principal(
        actor,
        DEVICE_INTERFACE,
        held,
        granted=granted,
        person_key=person_key,
        grantable=_within(agent_grantable(), role) - held,
        resolution=resolution,
    )


def mcp_principal() -> Principal:
    """An agent holding everything a token could grant it, for a caller exercising agent behavior.

    It is not an identity anyone authenticates as.
    """

    return Principal("mcp-service-account", MCP_INTERFACE, agent_grant(operator_capabilities()))


def safe_next(request: HttpRequest, *, fallback: str = "", scope: str = "", given: str | None = None) -> str:
    """A caller-supplied destination, but only if it points back at us.

    The one check every "go back where I came from" passes, adapters and
    plugins alike, so none redirects wherever a query string says. ``scope``
    narrows it to a path prefix; ``fallback`` is what an absent or rejected
    destination becomes, so a caller redirects on the result unconditionally.
    ``given`` is a destination the request carried other than as its own
    ``next``, such as the one on the address of the page a press was made on.
    """

    if given is None:
        given = (request.POST.get("next", "") if request.method == "POST" else "") or request.GET.get("next", "")
    candidate = given.strip()
    if (
        candidate
        and (not scope or candidate.startswith(scope))
        and url_has_allowed_host_and_scheme(
            candidate,
            allowed_hosts={request.get_host()},
            require_https=request.is_secure(),
        )
    ):
        return candidate
    return fallback


def opened_from(request: HttpRequest, home: str = "", *, gone: Iterable[str] = ()) -> str:
    """The page a form was opened from, which its Cancel and its save go back
    to, or "" for one opened from nowhere, which goes to its ``home``.

    It is the ``next`` the form posts or its address carries, else, as it
    opens, the page whose link opened it (the Referer, which HQ sends itself).
    A form page is left by its form, so one is never gone back to for its link
    alone: the page it was itself opened from is, and two forms that link to
    each other never lead round. A form whose home is the page it stands on (a
    dialog drawn there) goes back to that page. ``gone`` are the pages the save
    took away (a deleted record's), which nothing goes back to.
    """

    # A page's own address may be one ``reverse_lazy`` has yet to work out.
    home = str(home)
    here, at_home = request.path, urlsplit(home).path == request.path
    if back := safe_next(request):
        pass
    elif request.method == "POST":
        return ""
    elif at_home:
        back = safe_next(request, given=request.get_full_path())
    else:
        back = _local(request, safe_next(request, given=request.headers.get("Referer", "")))
        if _is_form(urlsplit(back).path):
            back = _next_of(request, back)
    while urlsplit(back).path == here and not at_home:
        back = _next_of(request, back)
    path = urlsplit(back).path
    if any(f"{path.rstrip('/')}/".startswith(f"{urlsplit(page).path.rstrip('/')}/") for page in gone if page):
        return ""
    # A Referer names no part of its page, which a home on that page does.
    part = urlsplit(home).fragment if path == urlsplit(home).path else ""
    return with_query(back, fragment=part) if part and not urlsplit(back).fragment else back


def as_opened(request: HttpRequest, address: str = "") -> str:
    """``address``, this page's own unless given, as a form page links to it:
    a form's says where this one was opened from, which a new request no
    longer does, so a press comes back to the form as it stands and a form
    opened from it goes back to the same page. Any other is as it was."""

    address = address or request.get_full_path()
    parts = urlsplit(address)
    if not (_is_form(request.path) and _is_form(parts.path)) or "next" in QueryDict(parts.query):
        return address
    back = opened_from(request)
    return with_query(address, {"next": back}) if back and urlsplit(back).path != parts.path else address


def _local(request: HttpRequest, address: str) -> str:
    """``address``, one of HQ's own, without the host it names."""

    return safe_next(request, given=urlsplit(address)._replace(scheme="", netloc="").geturl())


def _next_of(request: HttpRequest, address: str) -> str:
    return safe_next(request, given=QueryDict(urlsplit(address).query).get("next", ""))


def _is_form(path: str) -> bool:
    """Whether ``path`` is a page its form's Cancel or save leaves, rather
    than one whose form shows that page again (its ``success_url_name``)."""

    found = routed_to(path)
    view = getattr(found.view, "view_class", None) if found is not None else None
    if found is None or view is None or not issubclass(view, (FormMixin, AskMixin)):
        return False
    return getattr(view, "success_url_name", "") != found.route
