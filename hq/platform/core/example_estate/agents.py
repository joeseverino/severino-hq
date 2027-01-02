"""The estate's three agents: the ops agent, which signs in as itself, with its
one refusal, its held change and an open stream (``seen``), and the owner's
coding agent and the viewer's assistant, each signed in by its person
(``lately``).

Each step runs the way a verified token's call does in production, so the
Agents page and the approvals queue read what HQ itself records.
"""

import base64
import hashlib
import json
from contextlib import ExitStack, contextmanager
from dataclasses import replace
from datetime import timedelta
from typing import Literal

from django.conf import settings
from django.contrib.auth import get_user_model
from django.db.models import F
from django.test import override_settings

from hq.domains.assets.models import Asset
from hq.domains.control_plane.models import CapabilityRule, ManagedResource
from hq.domains.control_plane.observations.tailscale import EXIT_ROUTES
from hq.domains.control_plane.provider_adapters.pocket_id import (
    API_RECORD,
    BUILT_IN_POLICY,
    CALLBACKS_UNPERMITTED,
    MANAGER_ID,
    ROLE_CLAIMS,
)
from hq.platform.application import (
    agent_admission,
    agent_limits,
    agent_registry,
    linked_accounts,
    roles,
    tailnet,
)
from hq.platform.application.agent_access import SET_AGENT_ACCESS, SET_AGENT_GRANT
from hq.platform.application.agent_devices import APPROVE_AGENT_DEVICE
from hq.platform.application.agent_limits import Slot
from hq.platform.application.approvals import is_held
from hq.platform.application.capabilities import command_spec, run_capability
from hq.platform.application.capability_policy import SET_POLICY, set_rule
from hq.platform.application.conditions import DEGRADED, READY
from hq.platform.application.derivation_testing import frozen
from hq.platform.application.inventory import confirm_observed
from hq.platform.application.linked_accounts import sign_in_subject
from hq.platform.application.pocket_id_manager import PERSON_AGENTS
from hq.platform.application.record_errors import Refused
from hq.platform.application.role_choices import Role
from hq.platform.application.security import (
    API_INTERFACE,
    MCP_INTERFACE,
    PolicyDenied,
    agent_grantable,
    agent_principal,
    agent_subject,
    web_principal,
)
from hq.platform.application.tailnet_routes import APPROVE_ROUTES
from hq.platform.application.tokens import granted as token_grant, token_principal
from hq.platform.core import bindings, sign_in_key
from hq.platform.core.attribution import from_the_shell, signing_in
from hq.platform.core.audit import stamped
from hq.platform.core.models import AgentDevice, AgentIdentity, LinkedAccount

from . import doors
from .infra import CERTIFICATE
from .names import (
    HQ,
    LAN_SUBNET,
    LAPTOP_NAME,
    MACHINE,
    SIGN_IN,
    TAILNET,
    VIEWER,
    VIEWER_PHONE_NAME,
    VIEWER_USERNAME,
    now,
    tailnet_v4,
)
from .network import POLICY, POLICY_KEY, ZONE_KEY
from .records import SERVER_ASSET
from .sweep import amend

AGENT = "ops-agent"
# The name whose rewrite was edited in AdGuard's own screen.
EDITED = "streaming.example.com"
# What its token carries: reading HQ, mirroring the documentation index, and
# keeping the infrastructure records.
CLAIMS = {"client_id": AGENT, "sub": f"client-{AGENT}", "scope": "read sync_documentation manage_infrastructure"}
# What the operator decided for it: it takes on a record HQ only read without
# asking first, a record it changes asks them first, and the tailnet policy is off.
RULES = (
    ("infrastructure.resource.adopt", CapabilityRule.Rule.ALLOW),
    ("infrastructure.resource.update", CapabilityRule.Rule.APPROVE),
    ("tailnet.reach.allow", CapabilityRule.Rule.DENY),
)
# The name it asks to move: the photos library, answered on the tailnet like HQ.
REWRITE = "immich-dns"

# The owner's subject at the identity provider, which a token they signed in names.
PERSON = "example-owner-subject"
# The owner's coding agent, reading HQ over MCP from their laptop: a client
# named by its Client ID Metadata Document, which Pocket ID's allowlist admits
# with no grant of HQ's.
ASSISTANT = "https://agent.example.com/oauth/client-metadata"
# A person who holds the viewer role, and the assistant they signed in from the phone.
VIEWER_PERSON = "example-viewer-subject"
VIEWER_ASSISTANT = "phone-assistant"
# What Pocket ID lists each agent's client as.
CLIENT_NAMES = {AGENT: "Ops agent", ASSISTANT: "Coding agent", VIEWER_ASSISTANT: "Phone assistant"}
# What the agent's update stream watches.
WATCHED = "hq://projects/hq"
# How many days ago the coding agent first called, and the viewer first signed in.
FIRST_SEEN = 40
JOINED = 20


def seen(owner=None):
    for interface in (API_INTERFACE, MCP_INTERFACE):
        with first_call(interface):
            observe_from(token_principal(CLAIMS, interface), MACHINE)
    _decide(owner)
    if owner is not None:
        approve(owner, AGENT)
    agent = placed(token_principal(CLAIMS, MCP_INTERFACE), MACHINE)
    with doors.mcp():
        reach = run_capability(
            "tailnet.reach.allow", {}, principal=agent, target=CERTIFICATE, idempotency_key="example-reach"
        )
    expect(reach, isinstance(reach, Refused) and reach.code == PolicyDenied.code, "refused by the operator's rule")
    with doors.mcp():
        update = run_capability(
            "infrastructure.resource.update",
            _tailnet_only(),
            principal=agent,
            target=REWRITE,
            idempotency_key="example-update",
        )
    doors.held(update)
    # Watching HQ's own project, which changed as it opened.
    listen(token_principal(CLAIMS, MCP_INTERFACE), 1, watching=(WATCHED,))


def asks_to_edit_the_server_s_record(owner):
    """The agent, let to write assets for this one ask, renaming the server's
    record, clearing who it was bought from, marking none of it as business
    and sending the projects it has as they stand: held for the owner."""

    claims = {**CLAIMS, "scope": f"{CLAIMS['scope']} write_assets"}
    agent = placed(token_principal(claims, MCP_INTERFACE), MACHINE)
    with doors.mcp():
        agent_registry.observe(agent, _device(MACHINE))
    ruled(owner, "asset.update", CapabilityRule.Rule.APPROVE)
    projects = Asset.objects.get(slug=SERVER_ASSET).related_projects
    with doors.mcp():
        update = run_capability(
            "asset.update",
            {
                "item_name": "Rack server",
                "vendor": "",
                "business_use_percentage": 0,
                "related_projects": sorted(projects.values_list("slug", flat=True)),
            },
            principal=agent,
            target=SERVER_ASSET,
            idempotency_key="example-asset-update",
        )
    doors.held(update)


def asks_to_approve_routes(owner):
    """The server offering a second subnet and itself as an exit node since
    its LAN was approved, and the agent asking to approve what it offers,
    held for the owner with each route named."""

    offered = [LAN_SUBNET, "198.51.100.0/24", *sorted(EXIT_ROUTES)]
    amend("tailscale.device", change={"advertised_routes": offered}, name=MACHINE)
    agent = placed(token_principal(CLAIMS, MCP_INTERFACE), MACHINE)
    ruled(owner, APPROVE_ROUTES, CapabilityRule.Rule.APPROVE)
    with doors.mcp():
        asked = run_capability(
            APPROVE_ROUTES, {}, principal=agent, target=f"{MACHINE}-device", idempotency_key="example-routes"
        )
    doors.held(asked)


def asks_to_keep_and_raise(owner):
    """A rewrite's answer edited in AdGuard's own screen and the domain left
    weaker than its neighbor, and the agent asking to keep the one as it
    answers now and to raise the other: each act sends no value, and each is
    held for the owner."""

    read = amend("adguard.rewrite", change={"answer": TAILNET}, domain=EDITED)
    with doors.controller("inventory"):
        confirm_observed({"adguard.rewrite": {"ok": True, "records": read}})
    rewrite = ManagedResource.objects.get(kind="adguard.rewrite", spec__domain=EDITED)
    agent = placed(token_principal(CLAIMS, MCP_INTERFACE), MACHINE)
    for capability, target in (
        ("infrastructure.resource.accept_observed", rewrite.key),
        ("infrastructure.zone.tls.update", ZONE_KEY),
    ):
        ruled(owner, capability, CapabilityRule.Rule.APPROVE)
        with doors.mcp():
            asked = run_capability(capability, {}, principal=agent, target=target, idempotency_key=f"example-{target}")
        doors.held(asked)


def asks_to_open_the_policy():
    """The tailnet policy kept in HQ, its test that the server's SSH port is
    shut beside the owner's, and the agent asking to open that port to the
    admins and drop the test: held for the owner, as every change to the
    policy is."""

    owners, *tests = POLICY["tests"]
    kept = {**POLICY, "tests": [{**owners, "deny": ["tag:server:22"]}, *tests]}
    ManagedResource.objects.create(key=POLICY_KEY, kind="tailscale.policy", spec={"document": json.dumps(kept)})
    opened = {
        **POLICY,
        "grants": [*POLICY["grants"], {"src": ["group:admins"], "dst": ["tag:server"], "ip": ["22"]}],
    }
    agent = placed(token_principal(CLAIMS, MCP_INTERFACE), MACHINE)
    with doors.mcp():
        update = run_capability(
            "infrastructure.resource.update",
            {"key": POLICY_KEY, "kind": "tailscale.policy", "spec": {"document": json.dumps(opened)}},
            principal=agent,
            target=POLICY_KEY,
            idempotency_key="example-policy-update",
        )
    doors.held(update)


def asks_to_remove_loopback_ports():
    """The agent asking for the amendment the loopback finding offers, held
    for the owner as every change to the policy is."""

    agent = placed(token_principal(CLAIMS, MCP_INTERFACE), MACHINE)
    with doors.mcp():
        asked = run_capability(
            "tailnet.policy.loopback_ports.remove",
            {},
            principal=agent,
            target=POLICY_KEY,
            idempotency_key="example-loopback-ports",
        )
    doors.held(asked)


def stop_held_by_the_pause(owner):
    """The agent stopping the streaming server, which a rule lets it do
    without asking, and the owner pausing every agent before the controller
    took it, so the stop waits and says why."""

    ruled(owner, "infrastructure.resource.stop", CapabilityRule.Rule.ALLOW)
    agent = placed(token_principal(CLAIMS, MCP_INTERFACE), MACHINE)
    with doors.mcp():
        stop = run_capability(
            "infrastructure.resource.stop",
            {"reason": ""},
            principal=agent,
            target="jellyfin-container",
            idempotency_key="example-agent-stop",
        )
    expect(stop, not is_held(doors.done(stop)), "queued for the controller")
    with doors.page("agent_access"):
        paused = run_capability(
            SET_AGENT_ACCESS, {"paused": True}, principal=web_principal(owner), idempotency_key="example-pause"
        )
    expect(paused, doors.done(paused).get("paused") is True, "paused")


def lately(owner=None):
    """Each person's own agent, signed in and still calling, and HQ's API in
    Pocket ID, after the months ``history.settle`` dates."""

    # The server was approved for the agent the day it was first seen (``history.settle``).
    AgentDevice.objects.filter(identity__client_id=AGENT, approved_at__isnull=False).update(approved_at=F("first_seen"))
    # With no owner there is nobody a person's agent acts for.
    if owner is None:
        return
    # Each step's events are dated to the day it happened, as its record is.
    signed_in_at, joined = (now() - timedelta(days=days) for days in (FIRST_SEEN, JOINED))
    # An assistant acts for its person, so their sign-in names them first.
    with on_day(signed_in_at), doors.page(doors.SIGN_IN), signing_in(owner.get_username()):
        linked_accounts.bind_sign_in(owner, sign_in_subject(settings.OIDC_ISSUER, PERSON))
    LinkedAccount.objects.filter(user=owner, provider=LinkedAccount.Provider.SIGN_IN).update(updated_at=signed_in_at)
    _viewer(joined)
    # From the owner's laptop, approved at its first call: its tailnet owner is them.
    _calling(assistant_claims(), LAPTOP_NAME, signed_in_at, timedelta(minutes=12))
    # From the viewer's own phone, theirs on the tailnet.
    viewing = assistant_claims(VIEWER_PERSON, VIEWER_ASSISTANT, agent_grantable() & roles.grants(Role.VIEWER))
    _calling(viewing, VIEWER_PHONE_NAME, joined, timedelta(hours=3))
    coding = signed_in(assistant_claims(), MCP_INTERFACE)
    listen(coding, 1)
    earlier = now() - timedelta(minutes=30)
    with on_day(earlier), doors.mcp(), agent_registry.as_its_caller(coding), ExitStack() as running:
        # One call more than it may have running.
        for _ in range(settings.SEVERINO_AGENT_CALLS_AT_ONCE + 1):
            running.enter_context(agent_admission.at_once(coding))
    # The agent reads as itself, and the viewer's assistant on their behalf.
    with on_day(signed_in_at):
        grant(owner, AGENT, {"machine": sorted(token_grant(CLAIMS))})
    with on_day(joined):
        grant(owner, VIEWER_ASSISTANT, {"delegated": True})
    # HQ's API in Pocket ID, which the grants declared, registered and every
    # reading right, so the coding agent reads by its document's name.
    pocket_id_manager("registered")


def _calling(claims, device_name, first, last):
    """A person's agent, called first at ``first`` and ``last`` ago, from the one device ``device_name``."""

    with on_day(first), first_call(MCP_INTERFACE):
        observe_from(signed_in(claims, MCP_INTERFACE), device_name)
    client, seen_at = claims["client_id"], {"first_seen": first, "last_seen": now() - last}
    AgentIdentity.objects.filter(client_id=client).update(**seen_at)
    AgentDevice.objects.filter(identity__client_id=client).update(**seen_at)
    AgentDevice.objects.filter(identity__client_id=client, approved_at__isnull=False).update(approved_at=first)


def grant(owner, client, granting):
    """The owner's grant of ``client`` on HQ's API, pressed on its row."""

    with signing_in_through_pocket_id(), doors.page("agent_grant", client_id=client):
        granted = run_capability(
            SET_AGENT_GRANT,
            granting,
            principal=web_principal(owner),
            target=client,
            idempotency_key=f"example-{client}",
        )
    doors.done(granted)


def signing_in_through_pocket_id():
    """HQ signing in through the estate's Pocket ID, where it declares its API."""

    return override_settings(
        OIDC_ISSUER=f"https://{SIGN_IN}", SEVERINO_API_RESOURCE=f"https://{HQ}/api", SEVERINO_SITE_HOST=HQ
    )


def signed_in(claims, interface):
    """The agent ``claims`` name, held to the role HQ keeps for the person who
    signed it in: the estate has no identity provider whose groups its tokens
    could carry."""

    person_key = sign_in_subject(settings.OIDC_ISSUER, claims["sub"])
    return agent_principal(claims["client_id"], interface, token_grant(claims), person_key=person_key)


def assistant_claims(person=PERSON, client=ASSISTANT, asked=None):
    """An assistant's token as ``person`` signed it in: every permission HQ
    offers an agent, as a sign-in asks for them all, or the ones it ``asked``."""

    granted = sorted(asked or agent_grantable())
    return {"client_id": client, "sub": person, "scope": " ".join(granted)}


def listen(principal, streams, watching=()):
    """``principal`` holding ``streams`` update streams open, each opened as
    the MCP door opens one, watching the resources ``watching`` names, each
    changed as it opened.

    A stream lives in the serving process's memory, so these last as long as
    the process that builds the estate, and a rebuild opens only those it
    lacks.
    """

    with doors.mcp():
        for _ in range(streams - agent_limits.limits().listening(agent_subject(principal))):
            held = agent_admission.stream_opened(principal, watching=watching)
            expect(held, isinstance(held, Slot), "opened")
            if isinstance(held, Slot):
                for resource in watching:
                    held.changed(resource)


def placed(principal, device_name):
    """``principal``'s call placed on the tailnet device ``device_name``, as its admission places one."""

    return replace(principal, device=_device(device_name).node_id)


def observe_from(principal, device_name):
    agent_registry.observe(placed(principal, device_name), _device(device_name))


def _device(device_name):
    """The estate's device ``device_name``, as tailscaled would place a call from it: the reading's record of it."""

    device = tailnet.device_at(tailnet_v4(device_name))
    if device is None:
        raise LookupError(f"the estate's tailnet reading names no device {device_name}")
    return device


def decide_device(owner, client_id, capability, field):
    """The owner's press of ``capability`` on the one device ``client_id`` has called from, in the browser."""

    device = AgentDevice.objects.get(identity__client_id=client_id)
    with doors.page("agent_device_approval" if capability == APPROVE_AGENT_DEVICE else "agent_device_block"):
        decided = run_capability(
            capability,
            {field: True},
            principal=web_principal(owner),
            target=str(device.pk),
            idempotency_key=f"example-{field}-{client_id}",
        )
    doors.done(decided)
    return device


def approve(owner, client_id):
    decide_device(owner, client_id, APPROVE_AGENT_DEVICE, "approved")


def example_viewer():
    """The person the estate holds in the viewer role, or ``LookupError`` for a set that holds none."""

    viewer = get_user_model().objects.filter(username=VIEWER_USERNAME).first()
    if viewer is None:
        raise LookupError("This data set holds no viewer.")
    return viewer


def _viewer(moment):
    """A person who holds the viewer role, signed in once at ``moment``, as the
    sign-in names them and their role."""

    with frozen(moment - timedelta(seconds=1)):
        viewer = get_user_model().objects.create_user(username=VIEWER_USERNAME, email=VIEWER, password=None)
    with on_day(moment), doors.page(doors.SIGN_IN), signing_in(viewer.get_username()):
        roles.assign(viewer, Role.VIEWER, at=moment)
        linked_accounts.bind_sign_in(viewer, sign_in_subject(settings.OIDC_ISSUER, VIEWER_PERSON))
    LinkedAccount.objects.filter(user=viewer, provider=LinkedAccount.Provider.SIGN_IN).update(updated_at=moment)


def on_day(moment):
    """Every event the block records, dated ``moment``."""

    return stamped(lambda *_: {"created_at": moment})


def first_call(interface):
    """The door of an agent's first call through ``interface``: the machine
    API's list of what it may run, or the MCP server."""

    return doors.page("hq_api:capabilities") if interface == API_INTERFACE else doors.mcp()


def _decide(owner):
    """The owner's rules for the agent, set when it was first seen."""

    with on_day(now() - timedelta(days=FIRST_SEEN)):
        for capability, rule in RULES:
            ruled(owner, capability, rule)


def ruled(owner, capability, rule):
    """The owner's rule for the agent on ``capability``, set as the Agents page sets it."""

    with _deciding(owner):
        set_rule(subject=AGENT, spec=command_spec(capability), rule=rule)


@contextmanager
def _deciding(owner):
    """The owner's rules for an agent, set on the Agents page; the shell's with no owner."""

    if owner is None:
        with from_the_shell(SET_POLICY):
            yield
        return
    with doors.page("agent_policy"), bindings.audit_operation(operation=SET_POLICY, principal=web_principal(owner)):
        yield


def expect(answer, met, meant):
    """Stop the estate where a step it builds on answered other than it was ``meant``."""

    if not met:
        raise RuntimeError(f"the estate's step was meant to be {meant}, and was answered {answer}")


def _tailnet_only():
    """The rewrite as declared, answering with the server's tailnet address."""

    record = ManagedResource.objects.get(key=REWRITE)
    return {"key": record.key, "kind": record.kind, "spec": {**record.spec, "answer": TAILNET}}


# The public half of an example ML-DSA-65 key, as long as a real one (FIPS 204's
# 1952 bytes), so the page draws what an operator copies.
EXAMPLE_KEY_ID = "rQ1pV1ZcI1y9u0Xb3dQx0b3p2h3c4tQx7f6l8m9n0oA"
EXAMPLE_PUBLIC_KEY = json.dumps(
    {
        "use": "sig",
        "kty": "AKP",
        "kid": EXAMPLE_KEY_ID,
        "alg": "ML-DSA-65",
        "pub": base64.urlsafe_b64encode(hashlib.shake_256(b"example").digest(1952), padded=False).decode(),
    },
    separators=(",", ":"),
)


# The manager key's command on the host when the TPM no longer loads it.
EXAMPLE_RENEW = "sudo /usr/local/lib/severino-hq/deploy/bin/hq-host sign --renew controller"


type PocketIDState = Literal["unregistered", "registered", "refused", "unusable", "unset"]

# Pocket ID's settings as a new install has them (backend/internal/appconfig
# at v3.0.0), as its API gives each.
_POCKET_ID_SETTINGS = (
    ("allowUserSignups", "disabled"),
    ("emailLoginCodes", "disabled"),
    ("emailLoginCodesForAdmins", "false"),
    ("webauthnUserVerification", "required"),
    ("webauthnAttestation", "none"),
    ("webauthnAllowSyncedPasskeys", "true"),
)
# A key HQ does not sign with, as a thumbprint; a secret as Pocket ID lists
# it, its first four characters (model.ClientSecretPrefixLength at v3.0.0);
# and one it carried over from before it kept them, with none.
EXAMPLE_OTHER_THUMBPRINT = "x0Y1z2A3b4C5d6E7f8G9h0I1j2K3l4M5n6O7p8Q9r0S"
EXAMPLE_SECRET = {"prefix": "7Fq2", "created": "2026-02-11T16:04:52.118Z"}
EXAMPLE_CARRIED_SECRET = {"prefix": "", "created": "2025-03-04T09:30:00Z"}


def _pocket_id_reading(state: PocketIDState, grants: dict) -> dict:
    """What an apply read of Pocket ID: every client and policy right
    (registered), or each never right (unset)."""

    # The key HQ signs in with, made as ``manage.py sign_in_key`` makes it,
    # so the reading is judged against it as on a running HQ.
    sign_in = json.loads(sign_in_key.registration()["Public key"])["kid"]
    right = state == "registered"

    def client(client_id: str, key: str, secret: dict) -> dict:
        return {
            "client": client_id,
            "found": True,
            "keys": [key] if right else sorted([key, EXAMPLE_OTHER_THUMBPRINT]),
            "replay": right,
            "secrets": [] if right else [secret],
            "device_code": not right,
            "held_keys": [key] if right else [],
            "held_replay": right,
            "held_alone": right,
        }

    def agent(client_id: str) -> dict:
        """One of the agents HQ grants: a person's, or a machine's, which
        holds as itself what HQ grants it."""

        granted = grants[client_id]
        itself = not granted.get("delegated")
        return {
            "client": client_id,
            "found": True,
            "device_code": not itself,
            "restricted": right,
            "groups": ["family"] if right and not itself else [],
            "itself": itself,
            "keys": [EXAMPLE_OTHER_THUMBPRINT] if itself else [],
            "replay": itself,
            "secrets": [EXAMPLE_SECRET] if itself else [],
            "holds": list(granted.get("machine") or ()),
        }

    missing = [] if right else list(ROLE_CLAIMS)
    return {
        "read": True,
        # Never set up, the sign-in client pins a key HQ no longer signs with.
        "sign_in_client": client(settings.OIDC_RP_CLIENT_ID or "severino-hq", sign_in, EXAMPLE_CARRIED_SECRET)
        | ({"keys": [EXAMPLE_OTHER_THUMBPRINT]} if state == "unset" else {}),
        "manager_client": client(MANAGER_ID, EXAMPLE_KEY_ID, EXAMPLE_SECRET),
        "policy": {"name": "Agents" if right else BUILT_IN_POLICY, "missing": missing, "held": right},
        "agents": [agent(client_id) for client_id in sorted(grants)],
        "settings": [
            {"key": key, "value": "open" if key == "allowUserSignups" and not right else value}
            for key, value in _POCKET_ID_SETTINGS
        ],
    }


def pocket_id_manager(state: PocketIDState) -> None:
    """HQ's API in Pocket ID as the controller last reported it: its key made
    and the manager client not registered yet, registered and applied with the
    host's TPM holding the key and every reading right, that key taken before
    and refused now, that key no longer loaded by the TPM, or registered
    with nothing in Pocket ID set yet."""

    record = ManagedResource.objects.get(key=API_RECORD)
    registered = state in {"registered", "unset"}
    said = {
        "refused": "Pocket ID took HQ's manager key before and refuses it now. Register it again with the values on "
        "the Connections page.",
        "unusable": "HQ's manager key cannot be used: the host's TPM signer refused: this host's TPM no longer "
        "loads HQ's controller key.",
    }
    condition = (
        {"type": DEGRADED, "status": True, "reason": state.capitalize(), "message": said[state]}
        if state in said
        else {
            "type": READY,
            "status": True,
            "reason": {"registered": "Registered", "unset": CALLBACKS_UNPERMITTED}.get(state, state.capitalize()),
            "message": "" if registered else "HQ's manager client is not registered in Pocket ID yet.",
        }
    )
    accepted = sorted([*record.spec["permissions"], "own_device"]) if registered else []
    status = {
        "accepted": accepted,
        "granted": sorted(record.spec["grants"]) if registered else [],
        "key_id": EXAMPLE_KEY_ID if state != "unusable" else "",
        "public_key": EXAMPLE_PUBLIC_KEY if state != "unusable" else "",
        "registered": state not in {"unregistered", "unusable"},
        "refused": state == "refused",
        "documents": registered,
        "allowlisted": [ASSISTANT, PERSON_AGENTS[0].document] if registered else [],
        "names": CLIENT_NAMES if registered else {},
        "held_by": "TPM 2.0 STM" if state != "unusable" else "",
        "unusable": "the host's TPM signer refused: this server's TPM can no longer load HQ's controller key"
        if state == "unusable"
        else "",
        "key_command": EXAMPLE_RENEW if state == "unusable" else "",
        # The API signed with Pocket ID's default key, and never switched.
        **dict.fromkeys(("signing", "signed_before", "signing_since"), ""),
        **(_pocket_id_reading(state, record.spec["grants"]) if registered else {}),
    }
    ManagedResource.objects.filter(pk=record.pk).update(
        last_observed_at=now(),
        observed_generation=record.generation,
        status=status,
        conditions=[condition],
        callbacks={"example-sites": ["https://dash.example.com/oauth2/callback"]},
    )
