"""The clients a person registers in Pocket ID by hand: an agent's that signs
in as itself, by the steps the Agents page gives, and HQ's two, as the
Connections page shows them: the manager, what the operator registers there
once by hand and whether Pocket ID took it, and the sign-in; and for each,
what holds its key and, where the host's signer cannot use it, the command on
the host that fixes it; then the Pocket ID card, what the last apply read
there, judged where the drift finding is (``findings.pocket_id``).

Every value is public: the client's id, what its assertions name, and the
public half of each key (docs/Security.md#pocket-id).
"""

import json
from dataclasses import dataclass

lazy from django.utils.text import get_text_list

from hq.domains.control_plane.models import ManagedResource, OperationRequest
from hq.domains.control_plane.provider_adapters.pocket_id import (
    MANAGER_ID,
    MANAGER_SCOPES,
    PocketIDAPIStatus,
    PocketIDClient,
)
from hq.platform.core import sign_in_key

from .action_links import Press
from .agent_devices import placement_socket
from .display_words import Code
from .findings.pocket_id import PocketIDReading, pocket_id_reading, pocket_id_roles, public_key_step
from .findings.steps import ByHand, Do, Step, Why
from .labels import dotted
from .moments import when
from .quoted import Quoted
from .resource_operations import ACTION_CAPABILITY
from .routes import reverse
from .tables import Cell, Fact
from .tone import Tone
from .ui import counted
lazy from .work_runs import run_url

# The manager client's section on Connections.
MANAGER_SECTION = "pocket-id"


@dataclass(frozen=True, slots=True)
class Registration:
    """The manager client as HQ last found it, and the steps that register it."""

    resource: ManagedResource
    registered: bool
    # Pocket ID took the key before and refuses it now.
    refused: bool
    manager: str
    key_id: str
    held_by: str
    unusable: str
    fix: tuple[ByHand, ...]
    steps: tuple[Do, ...]
    last: OperationRequest | None

    @property
    def facts(self) -> tuple[Fact, ...]:
        """The client, its key and what holds it."""

        return (
            Fact("Client", Code(self.manager)),
            Fact("Key", Code(self.key_id)),
            Fact("Held by", self.held_by),
        )

    @property
    def checked(self) -> tuple[Fact, ...]:
        """How the last check went; what it answered is its run's to say, and
        the press's beside it as it ends."""

        if (last := self.last) is None:
            return ()
        state = OperationRequest.State(last.state)
        # A check that ended before Pocket ID has the client is done with nothing found.
        waits = state == OperationRequest.State.SUCCEEDED and not self.registered
        said = "Not registered yet" if waits else str(state.label)
        return (Fact("Last check", said, when(last.updated_at), run_url(str(last.pk))),)


@dataclass(frozen=True, slots=True)
class SignIn:
    """HQ's sign-in client's key, as ``sign_in_key.standing`` answers it."""

    standing: sign_in_key.Standing
    fix: tuple[ByHand, ...]

    @property
    def facts(self) -> tuple[Fact, ...]:
        key = self.standing.key_id
        return (Fact("Held by", self.standing.held_by), Fact("Key", Code(key) if key else None))


def _fix(command: str) -> tuple[ByHand, ...]:
    """The command on the host that the signer named, as a step."""

    if not command:
        return ()
    why = Why.SUDO if command.startswith("sudo ") else Why.NOT_GRANTED
    return (ByHand("On the host HQ runs on, run this, then register any key it prints", command, why),)


def sign_in() -> SignIn:
    """The sign-in client's key: what holds it, and the command that makes it usable when it is not."""

    standing = sign_in_key.standing()
    return SignIn(standing, _fix(standing.command))


def _keyed_client(origin: str, *, name: str, client_id: str = "", then: str = "") -> tuple[Do, ...]:
    """The steps that register a client which proves itself with a key and no
    secret, by the id a person chooses where none is given, and what they do
    ``then`` in the screen the last leaves open. It is made Public first,
    since Pocket ID gives a client created Confidential a secret.

    Each in the words of Pocket ID v3.3.0's admin screens. A credential left
    with no Subject and no Audience takes the client's id and Pocket ID's own
    address (backend/internal/oidc/federated_client_auth.go), as an assertion names them.
    """

    return (
        Do(
            f"In Pocket ID, under Administration, Clients, add a client named {name}, of type Public, with "
            f"{'this' if client_id else 'a'} custom client ID. Then set its type to Confidential and save.",
            value=client_id,
            label="Client ID",
        ),
        Do(
            f"On its Credentials tab, open Advanced, press Add credential and give it this Issuer.{then}",
            value=origin,
            label="Issuer",
        ),
    )


# An agent's key pair, made on its own machine: the private half as PEM, which
# programs sign with, and the public half as the JWK with a key id that Pocket
# ID takes.
AGENT_KEY = (
    "step crypto keypair agent-public.pem agent-private.pem --kty EC --no-password --insecure && "
    "step crypto jwk create agent-public.jwk /dev/null --from-pem agent-public.pem"
)


def agent_steps() -> tuple[Step | Press, ...]:
    """What adds an agent that signs in as itself, in order; none until Pocket
    ID has taken HQ's manager client, which reads the agent's from there."""

    if (reading := pocket_id_reading()) is None or not reading.status.registered or reading.status.refused:
        return ()
    return (
        ByHand(
            "On the agent's machine, make its key with smallstep's step",
            AGENT_KEY,
            Why.OTHER_MACHINE,
        ),
        *_keyed_client(
            str((reading.resource.spec or {}).get("origin") or ""),
            name="for the agent",
            then=" Choose Public keys, paste agent-public.jwk, press Add public key, and save with Replay protection on.",
        ),
        Press(ACTION_CAPABILITY[OperationRequest.Action.RECONCILE], reading.resource.key),
        Do("Press Grant on its row in Agents.", label="Grant"),
        Do(
            "Give the agent agent-private.pem and the values in its row."
            + (" After its first call, approve its device." if placement_socket() else ""),
            label="Connect",
        ),
    )


def agent_values(client_id: str, mcp_address: str, holds: tuple[str, ...]) -> tuple[tuple[str, str], ...]:
    """What an agent that signs in as itself is set up with, each by its
    label: where it calls, and what its token request says (RFC 7523). Its
    authentication is set by hand, since Pocket ID's metadata lists no
    ``private_key_jwt``, and its scope too, since HQ's metadata offers every
    permission and Pocket ID refuses a request for one it does not hold."""

    if (reading := pocket_id_reading()) is None:
        return ()
    spec = reading.resource.spec or {}
    values = (
        ("Address", mcp_address),
        ("Token address", f"{spec.get('issuer')}/api/oidc/token"),
        ("Client ID", client_id),
        ("Assertion issuer", str(spec.get("origin") or "")),
        ("Authentication", "private_key_jwt"),
        ("Scope", " ".join(holds)),
    )
    return tuple((label, value) for label, value in values if value)


@dataclass(frozen=True, slots=True)
class PersonAgent:
    """An agent a person signs in: the Client ID Metadata Document that names
    it (docs/Security.md), and the command that adds HQ to it."""

    name: str
    document: str
    adds: str

    def steps(self, mcp_address: str, *, allowed: bool) -> tuple[Do | ByHand, ...]:
        """What adds HQ to it, in order; its document first where Pocket ID has yet to allow it."""

        allow = Do(
            "In Pocket ID, under Administration, Configuration, enable Client ID metadata documents in Features. "
            "Then add this to Allowed metadata document URLs in OIDC.",
            value=self.document,
            label="Allow document",
        )
        add = ByHand("On the agent's machine", self.adds.format(address=mcp_address), Why.OTHER_MACHINE)
        return (add,) if allowed else (allow, add)


PERSON_AGENTS = (
    PersonAgent(
        "Claude Code",
        "https://claude.ai/oauth/claude-code-client-metadata",
        "claude mcp add --transport http --scope user hq {address} && claude mcp login hq",
    ),
    # Its add signs in on its own.
    PersonAgent("Codex", "https://chatgpt.com/oauth/codex/client.json", "codex mcp add hq --url {address}"),
)


def allowed_documents() -> tuple[str, ...]:
    """The metadata documents Pocket ID lets an agent sign in by, as last read."""

    return () if (reading := pocket_id_reading()) is None else tuple(reading.status.allowlisted)


def _steps(manager: str, origin: str, public_key: str) -> tuple[Do, ...]:
    # Pocket ID's Features switches show or hide its screens' sections, never
    # what its API takes.
    return (
        Do(
            "In Pocket ID, under Administration, Configuration, Features, enable Federated client credentials and "
            "APIs.",
            label="Features",
        ),
        *_keyed_client(origin, name="Severino HQ manager", client_id=manager),
        public_key_step(public_key),
        Do(
            "On its Access tab, open Advanced, press Add API, choose Pocket ID, select these permissions As itself, and "
            "press Save access. Pocket ID asks for your passkey again.",
            value=" ".join(scope.api for scope in MANAGER_SCOPES),
            label="Permissions",
        ),
    )


def manager_url() -> str:
    """The manager client on Connections, or that page alone before there is one."""

    page = reverse("control_plane:connections")
    return f"{page}#{MANAGER_SECTION}" if pocket_id_reading() else page


def registration() -> Registration | None:
    """The manager client, or None before HQ declares its API in Pocket ID."""

    if (reading := pocket_id_reading()) is None:
        return None
    resource, status, spec = reading.resource, reading.status, reading.resource.spec or {}
    manager = str(spec.get("manager") or MANAGER_ID)
    refused = status.registered and status.refused
    origin = str(spec.get("origin") or "")
    return Registration(
        resource=resource,
        registered=status.registered,
        refused=refused,
        manager=manager,
        key_id=status.key_id,
        held_by=status.held_by,
        unusable=status.unusable,
        fix=_fix(status.key_command),
        steps=_steps(manager, origin, status.public_key)
        if status.public_key and (refused or not status.registered)
        else (),
        last=OperationRequest.objects.filter(resource=resource, action=OperationRequest.Action.RECONCILE)
        .order_by("-created_at")
        .first(),
    )


# Each setting HQ shows (``SETTINGS``), in the words of Pocket ID v3.0.0's
# Configuration screens (frontend/messages/en.json), and the values that
# weaken sign-in: an account anyone can make, a code by mail in place of a
# passkey, a passkey used without its fingerprint, face or PIN.
_SETTINGS: dict[str, tuple[str, dict[str, str], frozenset[str]]] = {
    "allowUserSignups": (
        "Who can sign up",
        {"disabled": "Only admins", "withToken": "People with a signup token", "open": "Anyone"},
        frozenset({"open"}),
    ),
    "emailLoginCodes": (
        "Login codes by email",
        {"disabled": "Off", "enabled": "On", "optIn": "Opt-in"},
        frozenset({"enabled", "optIn"}),
    ),
    "emailLoginCodesForAdmins": ("Login codes for admins", {"false": "Off", "true": "On"}, frozenset({"true"})),
    "webauthnUserVerification": (
        "User verification",
        {"required": "Required", "preferred": "Preferred"},
        frozenset({"preferred"}),
    ),
    "webauthnAttestation": (
        "Authenticator verification",
        {
            "none": "Not required",
            "verified": "Verified authenticators",
            "l1": "FIDO Certified Level 1+",
            "l2": "FIDO Certified Level 2+",
            "l3": "FIDO Certified Level 3+",
        },
        frozenset(),
    ),
    "webauthnAllowSyncedPasskeys": ("Synced passkeys", {"true": "Allowed", "false": "Not allowed"}, frozenset()),
}


def settings(status: PocketIDAPIStatus) -> tuple[Fact, ...]:
    """Each setting HQ read, in words, toned where it weakens sign-in."""

    shown = []
    for setting in status.settings:
        label, words, weak = _SETTINGS.get(setting.key, (setting.key, {}, frozenset()))
        said = Cell.toned(
            words.get(setting.value, Quoted(setting.value)), Tone.ATTENTION if setting.value in weak else ""
        )
        shown.append(Fact(label, said, "Set in its environment" if setting.environment else ()))
    return tuple(shown)


@dataclass(frozen=True, slots=True)
class Card:
    """What the Pocket ID card draws: what is left, by its owner, then the
    policy, each client and each setting, and the reading whole."""

    left: tuple[tuple[str, tuple[Do, ...]], ...]
    facts: tuple[Fact, ...]
    raw: str


def _signs_in(client: PocketIDClient) -> str:
    """Who may sign in through ``client``."""

    if not client.restricted:
        return "Any user"
    return f"Groups {get_text_list(list(client.groups), 'and')}" if client.groups else "No users"


def _client(client: PocketIDClient, called: str) -> Fact:
    """A client by its role or its name, its id beneath."""

    credential = bool(client.keys or client.addresses)
    return Fact(
        called or client.client,
        dotted(
            counted(len(client.keys), "key") if client.keys else None,
            counted(len(client.addresses), "key set", "key sets") if client.addresses else None,
            ("Replay protection on" if client.replay else "Replay protection off") if credential else None,
            counted(len(client.secrets), "secret") if client.secrets else "No secret",
            "Device code on" if client.device_code else "Device code off",
            _signs_in(client),
            f"Policy {client.policy.name}" if client.policy.name else None,
            "Own device" if client.own_device else None,
        ),
        Code(client.client) if called else (),
    )


def card(reading: PocketIDReading) -> Card | None:
    """The card, once an apply has read Pocket ID."""

    status = reading.status
    if not status.read:
        return None
    by_owner: dict[str, list[Do]] = {}
    for item in reading.left:
        by_owner.setdefault(item.owner, []).extend(item.steps)
    return Card(
        left=tuple((owner, tuple(steps)) for owner, steps in by_owner.items() if steps),
        facts=(
            Fact(
                "Default policy",
                Quoted(status.policy.name),
                f"Left out: {get_text_list(list(status.policy.missing), 'and')}"
                if status.policy.missing
                else "In access tokens",
            ),
            *(_client(client, role) for role, client in pocket_id_roles(status) if client.found),
            *(_client(client, status.names.get(client.client, "")) for client in status.agents),
            *settings(status),
        ),
        raw=json.dumps(
            status.model_dump(
                mode="json", include={"sign_in_client", "manager_client", "agents", "policy", "settings"}
            ),
            indent=2,
        ),
    )
