"""An agent HQ has seen, with its devices, a refusal, a held change and an open
stream, and the agents of the last week (``lately``).

Each step runs the way a verified token's call does in production, so the
Agents page and the approvals queue read what HQ itself records.
"""

import base64
import hashlib
import json
from contextlib import contextmanager
from dataclasses import replace
from datetime import timedelta
from typing import Literal

from django.conf import settings
from django.contrib.auth import get_user_model
from django.db.models import F
from django.test import override_settings

from hq.domains.assets.models import Asset
from hq.domains.control_plane.models import CapabilityRule, ManagedResource
from hq.domains.control_plane.provider_adapters.pocket_id import API_RECORD, BUILT_IN_POLICY, MANAGER_ID, ROLE_CLAIMS
from hq.platform.application import (
    agent_access,
    agent_admission,
    agent_limits,
    agent_registry,
    denials,
    linked_accounts,
    roles,
    tailnet,
)
from hq.platform.application.agent_access import SET_AGENT_ACCESS, SET_AGENT_BLOCK, SET_AGENT_GRANT
from hq.platform.application.agent_devices import APPROVE_AGENT_DEVICE, BLOCK_AGENT_DEVICE
from hq.platform.application.agent_limits import Slot
from hq.platform.application.approvals import is_held
from hq.platform.application.capabilities import command_spec, run_capability
from hq.platform.application.capability_policy import SET_POLICY, set_rule
from hq.platform.application.conditions import DEGRADED, READY
from hq.platform.application.linked_accounts import sign_in_subject
from hq.platform.application.pocket_id_manager import PERSON_AGENTS
from hq.platform.application.refusal_codes import Code
from hq.platform.application.role_choices import Role
from hq.platform.application.security import (
    API_INTERFACE,
    MCP_INTERFACE,
    Capability,
    PolicyDenied,
    agent_grantable,
    agent_principal,
    agent_subject,
    device_principal,
    web_principal,
)
from hq.platform.application.tokens import Ungranted, granted as token_grant, token_principal
from hq.platform.core import bindings, sign_in_key
from hq.platform.core.attribution import from_the_shell, signing_in
from hq.platform.core.audit import stamped
from hq.platform.core.models import AgentDevice, AgentIdentity, LinkedAccount, PersonRole

from . import doors
from .infra import CERTIFICATE
from .names import HQ, LAPTOP_NAME, MACHINE, PHONE_NAME, TAILNET, now, tailnet_v4
from .network import POLICY, POLICY_KEY, ZONE_KEY
from .records import SERVER_ASSET
from .sweep import amend

AGENT = "ops-agent"
# The name whose rewrite was edited in AdGuard's own screen.
EDITED = "streaming.example.com"
# What its token carries: reading HQ, mirroring the documentation index, and
# keeping the infrastructure records.
CLAIMS = {"client_id": AGENT, "sub": f"client-{AGENT}", "scope": "read sync_documentation manage_infrastructure"}
# What the operator decided for it: it stops a container without asking first,
# a record it changes asks them first, and the tailnet policy is off.
RULES = (
    ("infrastructure.resource.stop", CapabilityRule.Rule.ALLOW),
    ("infrastructure.resource.update", CapabilityRule.Rule.APPROVE),
    ("tailnet.reach.allow", CapabilityRule.Rule.DENY),
)
# The name it asks to move: the photos library, answered on the tailnet like HQ.
REWRITE = "immich-dns"

# The owner's subject at the identity provider, which a token they signed in names.
PERSON = "example-owner-subject"
# A coding agent's Client ID Metadata Document, as Pocket ID's allowlist names
# it, and the name the document gives it.
DOCUMENT = "https://agent.example.com/oauth/client-metadata"
DOCUMENT_NAME = "Example Agent"
# An assistant the owner signed in, reading HQ over MCP for them: a client
# named by its metadata document, which Pocket ID admits with no grant of HQ's.
ASSISTANT = DOCUMENT
# The one permission HQ offers that its last sign-in did not carry, as one a
# release added since would be.
NOT_CARRIED = Capability.LOOK_UP_PUBLIC_RECORDS
# How many of its calls one minute refused for calling too fast.
RATE_LIMITED_TIMES = 14
# A tailnet address no device of the estate holds, which the assistant's token
# was once presented from: tailscaled placed that call on no device, so it was
# refused.
UNPLACED_AT = tailnet_v4(None)
# A reader a viewer signed in, whose token carries more than a viewer holds:
# the calendar writes are granted, and beyond its person's role. The viewer
# signed an assistant of their own in too, from their phone, asking for every
# permission as the owner's does.
VIEWER_USERNAME = "riley"
VIEWER_PERSON = "example-viewer-subject"
READER = "calendar-reader"
VIEWER_ASSISTANT = "phone-assistant"
READER_CLAIMS = {"client_id": READER, "sub": VIEWER_PERSON, "scope": "read write_calendar"}
# A build runner calling as itself, its subject the client.
RUNNER = "docs-runner"
RUNNER_CLAIMS = {"client_id": RUNNER, "sub": f"client-{RUNNER}", "scope": "read sync_documentation"}
# A machine agent calling as itself over MCP from the server, which first
# called before HQ declared its API and whose client HQ grants nothing since:
# its row offers the permissions to grant.
UNASKED = "nightly-agent"
UNASKED_CLAIMS = {"client_id": UNASKED, "sub": f"client-{UNASKED}", "scope": "read"}
# Machines' clients registered by the Agents page's steps: one granted nothing
# yet, one granted and not called yet, and one whose first call came from the
# server, which waits for approval.
REGISTERED = "example-backup"
GRANTED = "example-reports"
DEPLOYER = "example-deploy"
DEPLOYER_CLAIMS = {"client_id": DEPLOYER, "sub": f"client-{DEPLOYER}", "scope": "read"}
# The owner's phone, which Pocket ID grants own_device.
PHONE = "owner-phone"
PHONE_CLAIMS = {"client_id": PHONE, "sub": PERSON, "scope": "own_device read"}
# A coding agent the owner signed in through a client of its own that HQ
# grants nothing yet, so its token carried no permission and was refused.
UNGRANTED = "coding-agent"
UNGRANTED_CLAIMS = {"client_id": UNGRANTED, "sub": PERSON, "scope": "openid profile"}
# What Pocket ID lists each agent's client as.
CLIENT_NAMES = {
    AGENT: "Example ops",
    ASSISTANT: DOCUMENT_NAME,
    DEPLOYER: "Example deploy",
    GRANTED: "Example reports",
    PHONE: "Example phone",
    READER: "Example calendar",
    REGISTERED: "Example backup",
    RUNNER: "Example docs",
    UNASKED: "Example nightly",
    UNGRANTED: "Example coding",
    VIEWER_ASSISTANT: "Example assistant",
}
# What the agent's update stream watches.
WATCHED = "hq://projects/hq"
# How many days ago the assistant and the runner first called, and the phone did.
FIRST_SEEN = 40
PHONED = 30
# How many days ago the viewer first signed in, and their reader first called.
JOINED = 20


def seen(owner=None):
    for interface in (API_INTERFACE, MCP_INTERFACE):
        with _first_call(interface):
            _observe_from(token_principal(CLAIMS, interface), MACHINE)
    _decide(owner)
    if owner is not None:
        _approve(owner, AGENT)
    agent = _from(token_principal(CLAIMS, MCP_INTERFACE), MACHINE)
    with doors.mcp():
        reach = run_capability(
            "tailnet.reach.allow", {}, principal=agent, target=CERTIFICATE, idempotency_key="example-reach"
        ).answer
    _expect(reach, reach.get("error", {}).get("code") == PolicyDenied.code, "refused by the operator's rule")
    with doors.mcp():
        update = run_capability(
            "infrastructure.resource.update",
            _tailnet_only(),
            principal=agent,
            target=REWRITE,
            idempotency_key="example-update",
        ).answer
    _expect(update, is_held(update), "held for the operator")
    # Watching HQ's own project, which changed as it opened.
    _listen(token_principal(CLAIMS, MCP_INTERFACE), 1, watching=(WATCHED,))
    # Its last call, a few minutes ago, from the server.
    AgentIdentity.objects.filter(client_id=AGENT).update(last_seen=now() - timedelta(minutes=4))
    AgentDevice.objects.filter(identity__client_id=AGENT).update(last_seen=now() - timedelta(minutes=4))


def asks_to_edit_the_server_s_record(owner):
    """The agent, let to write assets for this one ask, renaming the server's
    record, clearing who it was bought from, marking none of it as business
    and sending the projects it has as they stand: held for the owner."""

    claims = {**CLAIMS, "scope": f"{CLAIMS['scope']} write_assets"}
    agent = _from(token_principal(claims, MCP_INTERFACE), MACHINE)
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
        ).answer
    _expect(update, is_held(update), "held for the operator")


def asks_to_keep_and_raise(owner):
    """A rewrite's answer edited in AdGuard's own screen and the domain left
    weaker than its neighbor, and the agent asking to keep the one as it
    answers now and to raise the other: each act sends no value, and each is
    held for the owner."""

    amend("adguard.rewrite", change={"answer": TAILNET}, domain=EDITED)
    rewrite = ManagedResource.objects.get(kind="adguard.rewrite", spec__domain=EDITED)
    rewrite.status = {**rewrite.status, "answer": TAILNET}
    rewrite.save(update_fields=["status"])
    agent = _from(token_principal(CLAIMS, MCP_INTERFACE), MACHINE)
    for capability, target in (
        ("infrastructure.resource.accept_observed", rewrite.key),
        ("infrastructure.zone.tls.update", ZONE_KEY),
    ):
        ruled(owner, capability, CapabilityRule.Rule.APPROVE)
        with doors.mcp():
            asked = run_capability(
                capability, {}, principal=agent, target=target, idempotency_key=f"example-{target}"
            ).answer
        _expect(asked, is_held(asked), "held for the operator")


def asks_to_open_the_policy():
    """The tailnet policy kept in HQ, its test that the server's SSH port is
    shut beside the owner's, and the agent asking to open that port to the
    admins and drop the test: held for the owner, as every change to the
    policy is."""

    kept = {**POLICY, "tests": [{**POLICY["tests"][0], "deny": ["tag:server:22"]}]}
    ManagedResource.objects.create(key=POLICY_KEY, kind="tailscale.policy", spec={"document": json.dumps(kept)})
    opened = {
        **POLICY,
        "grants": [*POLICY["grants"], {"src": ["group:admins"], "dst": ["tag:server"], "ip": ["22"]}],
    }
    agent = _from(token_principal(CLAIMS, MCP_INTERFACE), MACHINE)
    with doors.mcp():
        update = run_capability(
            "infrastructure.resource.update",
            {"key": POLICY_KEY, "kind": "tailscale.policy", "spec": {"document": json.dumps(opened)}},
            principal=agent,
            target=POLICY_KEY,
            idempotency_key="example-policy-update",
        ).answer
    _expect(update, is_held(update), "held for the operator")


def asks_to_remove_loopback_ports():
    """The agent asking for the amendment the loopback finding offers, held
    for the owner as every change to the policy is."""

    agent = _from(token_principal(CLAIMS, MCP_INTERFACE), MACHINE)
    with doors.mcp():
        asked = run_capability(
            "tailnet.policy.loopback_ports.remove",
            {},
            principal=agent,
            target=POLICY_KEY,
            idempotency_key="example-loopback-ports",
        ).answer
    _expect(asked, is_held(asked), "held for the operator")


def stop_held_by_the_pause(owner):
    """The agent stopping the streaming server, which its rule lets it do
    without asking, and the owner pausing every agent before the controller
    took it, so the stop waits and says why."""

    agent = _from(token_principal(CLAIMS, MCP_INTERFACE), MACHINE)
    with doors.mcp():
        stop = run_capability(
            "infrastructure.resource.stop",
            {"reason": ""},
            principal=agent,
            target="jellyfin-container",
            idempotency_key="example-agent-stop",
        ).answer
    _expect(stop, stop.get("ok") is True and not is_held(stop), "queued for the controller")
    with doors.page("agent_access"):
        paused = run_capability(
            SET_AGENT_ACCESS, {"paused": True}, principal=web_principal(owner), idempotency_key="example-pause"
        ).answer
    _expect(paused, paused.get("paused") is True, "paused")


def lately(owner=None):
    """The week behind the Agents page, after the months ``history.settle``
    dates: an over-rate assistant, an over-granted reader, a blocked runner,
    the owner's phone and HQ's API in Pocket ID.
    """

    # The server was approved for the agent the day it was first seen (``history.settle``).
    AgentDevice.objects.filter(identity__client_id=AGENT, approved_at__isnull=False).update(approved_at=F("first_seen"))
    # Each step's events are dated to the day it happened, as its record is.
    first_seen, blocked_at, phoned_at = (now() - timedelta(days=days) for days in (FIRST_SEEN, 1, PHONED))
    # The assistant acts for the owner, so their sign-in names them first; with no owner it is refused.
    if owner is not None:
        with _on(first_seen), doors.page(doors.SIGN_IN), signing_in(owner.get_username()):
            linked_accounts.bind_sign_in(owner, sign_in_subject(settings.OIDC_ISSUER, PERSON))
        LinkedAccount.objects.filter(user=owner, provider=LinkedAccount.Provider.SIGN_IN).update(updated_at=first_seen)
    if owner is not None:
        # From the owner's laptop, approved at its first call: its tailnet owner
        # is them. From the server, a tagged device, it waits for them.
        with _on(first_seen), _first_call(MCP_INTERFACE):
            _observe_from(signed_in(assistant_claims(), MCP_INTERFACE), LAPTOP_NAME)
            _observe_from(signed_in(assistant_claims(), MCP_INTERFACE), MACHINE)
        AgentDevice.objects.filter(identity__client_id=ASSISTANT).update(
            first_seen=first_seen, last_seen=now() - timedelta(minutes=12)
        )
        AgentDevice.objects.filter(identity__client_id=ASSISTANT, approved_at__isnull=False).update(
            approved_at=F("first_seen")
        )
    with _on(first_seen), _first_call(API_INTERFACE):
        agent_registry.observe(token_principal(RUNNER_CLAIMS, API_INTERFACE))
    with _on(first_seen), _first_call(MCP_INTERFACE):
        _observe_from(token_principal(UNASKED_CLAIMS, MCP_INTERFACE), MACHINE)
    if owner is not None:
        # Its server approved the day it was first seen, so it asks nobody for a device.
        with _on(first_seen):
            _approve(owner, UNASKED)
    last_called = now() - timedelta(days=FIRST_SEEN - 1)
    AgentDevice.objects.filter(identity__client_id=UNASKED).update(first_seen=first_seen, last_seen=last_called)
    AgentDevice.objects.filter(identity__client_id=UNASKED, approved_at__isnull=False).update(approved_at=first_seen)
    AgentIdentity.objects.filter(client_id__in=(ASSISTANT, RUNNER, UNASKED)).update(first_seen=first_seen)
    AgentIdentity.objects.filter(client_id=UNASKED).update(last_seen=last_called)
    if owner is not None:
        joined = now() - timedelta(days=JOINED)
        _viewer(joined)
        with _on(joined), _first_call(MCP_INTERFACE):
            _observe_from(signed_in(READER_CLAIMS, MCP_INTERFACE), PHONE_NAME)
            _observe_from(signed_in(assistant_claims(VIEWER_PERSON, VIEWER_ASSISTANT), MCP_INTERFACE), PHONE_NAME)
        AgentIdentity.objects.filter(person__username=VIEWER_USERNAME).update(first_seen=joined)
        AgentDevice.objects.filter(identity__client_id__in=(READER, VIEWER_ASSISTANT)).update(
            first_seen=joined, last_seen=now() - timedelta(hours=3)
        )
    AgentIdentity.objects.filter(client_id__in=(READER, VIEWER_ASSISTANT)).update(last_seen=now() - timedelta(hours=3))
    AgentIdentity.objects.filter(client_id=ASSISTANT).update(last_seen=now() - timedelta(minutes=12))
    AgentIdentity.objects.filter(client_id=RUNNER).update(last_seen=now() - timedelta(days=2))
    # Refused for its rate: a minute of refusals, written as the one row that counts them.
    counted = {"created_at": now() - timedelta(minutes=14), "metadata": {denials.COUNT: RATE_LIMITED_TIMES}}
    with stamped(lambda _obj, _action, _type: counted), doors.mcp():
        denials.record_denial(interface=MCP_INTERFACE, reason=Code.RATE_LIMITED, actor=ASSISTANT)
    if owner is not None:
        # Stopped at its admission: the tailnet placed it on no device.
        unplaced = agent_access.unplaced(Code.DEVICE_UNKNOWN)
        stopped = agent_admission.Stopped(signed_in(assistant_claims(), MCP_INTERFACE), unplaced)
        with _on(now() - timedelta(minutes=30)), doors.mcp():
            refused = agent_admission.refused(stopped, source=UNPLACED_AT)
        _expect(refused, refused is not None, "refused")
        _listen(signed_in(assistant_claims(), MCP_INTERFACE), settings.SEVERINO_AGENT_STREAMS_AT_ONCE)
    if owner is not None:
        # Pressed in the browser, whose form sends a retry key.
        with _on(blocked_at), doors.page("agent_block"):
            blocked = run_capability(
                SET_AGENT_BLOCK,
                {"blocked": True},
                principal=web_principal(owner),
                target=RUNNER,
                idempotency_key="example-block",
            ).answer
        _expect(blocked, blocked["ok"], "done")
    # Blocked the day after its last call.
    AgentIdentity.objects.filter(client_id=RUNNER).update(blocked_at=blocked_at)
    if owner is None:
        return
    _block(owner, READER, blocked_at)
    # The phone's first call, as the owner's own app.
    phone = token_grant(PHONE_CLAIMS)
    person_key = sign_in_subject(settings.OIDC_ISSUER, PERSON)
    with _on(phoned_at), _first_call(MCP_INTERFACE):
        agent_registry.observe(device_principal(PHONE, phone - {"own_device"}, phone, person_key=person_key))
    AgentIdentity.objects.filter(client_id=PHONE).update(first_seen=phoned_at, last_seen=phoned_at)
    # The runner and the agent read as themselves, and the viewer's agents
    # on their behalf.
    _grant(owner, RUNNER, {"machine": ["read", "sync_documentation"]})
    _grant(owner, AGENT, {"machine": sorted(token_grant(CLAIMS))})
    for client in (READER, VIEWER_ASSISTANT):
        _grant(owner, client, {"delegated": True})
    for client in (GRANTED, DEPLOYER):
        _grant(owner, client, {"machine": ["read"]})
    called = now() - timedelta(hours=5)
    with _on(called), _first_call(MCP_INTERFACE):
        _observe_from(token_principal(DEPLOYER_CLAIMS, MCP_INTERFACE), MACHINE)
    AgentIdentity.objects.filter(client_id=DEPLOYER).update(first_seen=called, last_seen=called)
    AgentDevice.objects.filter(identity__client_id=DEPLOYER).update(first_seen=called, last_seen=called)
    # HQ's API in Pocket ID, which the grants declared, registered and every
    # reading right, so the assistant reads by its document's name.
    pocket_id_manager("registered")
    # The phone granted since, which Pocket ID has not taken yet.
    _grant(owner, PHONE, {"delegated": True})
    # The coding agent refused at admission an hour ago: its client is granted nothing.
    refused_at = now() - timedelta(hours=1)
    with _on(refused_at), doors.mcp():
        try:
            token_principal(UNGRANTED_CLAIMS, MCP_INTERFACE)
        except Ungranted as refused:
            agent_registry.observe_ungranted(refused.principal)
    listed = AgentIdentity.objects.filter(client_id=UNGRANTED).update(first_seen=refused_at, last_seen=refused_at)
    _expect(UNGRANTED, listed, "listed")


def _grant(owner, client, grant):
    """The owner's grant of ``client`` on HQ's API, pressed on its row."""

    with signing_in_through_pocket_id(), doors.page("agent_grant", client_id=client):
        granted = run_capability(
            SET_AGENT_GRANT, grant, principal=web_principal(owner), target=client, idempotency_key=f"example-{client}"
        ).answer
    _expect(granted, granted.get("ok") is True, "granted")


def signing_in_through_pocket_id():
    """HQ signing in through the estate's Pocket ID, where it declares its API."""

    return override_settings(
        OIDC_ISSUER="https://id.example.com", SEVERINO_API_RESOURCE=f"https://{HQ}/api", SEVERINO_SITE_HOST=HQ
    )


def signed_in(claims, interface):
    """The agent ``claims`` name, held to the role HQ keeps for the person who
    signed it in: the estate has no identity provider whose groups its tokens
    could carry."""

    person_key = sign_in_subject(settings.OIDC_ISSUER, claims["sub"])
    return agent_principal(claims["client_id"], interface, token_grant(claims), person_key=person_key)


def assistant_claims(person=PERSON, client=ASSISTANT):
    """An assistant's token as ``person`` signed it in: every permission HQ
    offers an agent, as a sign-in asks for them all, but ``NOT_CARRIED``."""

    granted = sorted(agent_grantable() - {NOT_CARRIED})
    return {"client_id": client, "sub": person, "scope": " ".join(granted)}


def _listen(principal, streams, watching=()):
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
            _expect(held, isinstance(held, Slot), "opened")
            if isinstance(held, Slot):
                for resource in watching:
                    held.changed(resource)


def _from(principal, device_name):
    """``principal``'s call placed on the tailnet device ``device_name``, as its admission places one."""

    return replace(principal, device=_device(device_name).node_id)


def _observe_from(principal, device_name):
    device = _device(device_name)
    agent_registry.observe(replace(principal, device=device.node_id), device)


def _device(device_name):
    """The estate's device ``device_name``, as tailscaled would place a call from it: the reading's record of it."""

    device = tailnet.device_at(tailnet_v4(device_name))
    if device is None:
        raise LookupError(f"the estate's tailnet reading names no device {device_name}")
    return device


def _decide_device(owner, client_id, capability, field):
    """The owner's press of ``capability`` on the one device ``client_id`` has called from, in the browser."""

    device = AgentDevice.objects.get(identity__client_id=client_id)
    with doors.page("agent_device_approval" if capability == APPROVE_AGENT_DEVICE else "agent_device_block"):
        decided = run_capability(
            capability,
            {field: True},
            principal=web_principal(owner),
            target=str(device.pk),
            idempotency_key=f"example-{field}-{client_id}",
        ).answer
    _expect(decided, decided["ok"], "done")
    return device


def _approve(owner, client_id):
    _decide_device(owner, client_id, APPROVE_AGENT_DEVICE, "approved")


def _block(owner, client_id, moment):
    """Blocked at ``moment``, as its record and its event say."""

    with _on(moment):
        device = _decide_device(owner, client_id, BLOCK_AGENT_DEVICE, "blocked")
    AgentDevice.objects.filter(pk=device.pk).update(blocked_at=moment)


def example_viewer():
    """The person the estate holds in the viewer role, or ``LookupError`` for a set that holds none."""

    viewer = get_user_model().objects.filter(username=VIEWER_USERNAME).first()
    if viewer is None:
        raise LookupError("This data set holds no viewer.")
    return viewer


def _viewer(moment):
    """A person who holds the viewer role, signed in once at ``moment``, as the
    sign-in names them and their role."""

    viewer = get_user_model().objects.create_user(username=VIEWER_USERNAME, password=None)
    with _on(moment), doors.page(doors.SIGN_IN), signing_in(viewer.get_username()):
        roles.assign(viewer, Role.VIEWER)
        linked_accounts.bind_sign_in(viewer, sign_in_subject(settings.OIDC_ISSUER, VIEWER_PERSON))
    LinkedAccount.objects.filter(user=viewer, provider=LinkedAccount.Provider.SIGN_IN).update(updated_at=moment)
    PersonRole.objects.filter(user=viewer).update(resolved_at=moment)


def _on(moment):
    """Every event the block records, dated ``moment``."""

    return stamped(lambda *_: {"created_at": moment})


def _first_call(interface):
    """The door of an agent's first call through ``interface``: the machine
    API's list of what it may run, or the MCP server."""

    return doors.page("hq_api:capabilities") if interface == API_INTERFACE else doors.mcp()


def _decide(owner):
    """The owner's rules for the agent, set when it was first seen."""

    with _on(now() - timedelta(days=FIRST_SEEN)):
        for capability, rule in RULES:
            ruled(owner, capability, rule)


def ruled(owner, capability, rule):
    """The owner's rule for the agent on ``capability``, set as the Agents page sets it."""

    with _deciding(owner):
        set_rule(subject=AGENT, spec=command_spec(capability), rule=rule, user=owner)


@contextmanager
def _deciding(owner):
    """The owner's rules for an agent, set on the Agents page; the shell's with no owner."""

    if owner is None:
        with from_the_shell(SET_POLICY):
            yield
        return
    with doors.page("agent_policy"), bindings.audit_operation(operation=SET_POLICY, principal=web_principal(owner)):
        yield


def _expect(answer, met, meant):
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
        "pub": base64.urlsafe_b64encode(hashlib.shake_256(b"example").digest(1952)).decode().rstrip("="),
    },
    separators=(",", ":"),
)


# The manager key's command on the host when the TPM no longer loads it.
EXAMPLE_RENEW = "sudo /usr/local/lib/severino-hq/deploy/bin/hq-host sign --renew controller"


type PocketIDState = Literal["unregistered", "registered", "refused", "unusable", "unset", "drifted"]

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
    (registered), each never right (unset), or each read right before and
    wrong now (drifted)."""

    # The key HQ signs in with, made as ``manage.py sign_in_key`` makes it,
    # so the reading is judged against it as on a running HQ.
    sign_in = json.loads(sign_in_key.registration()["Public key"])["kid"]
    right, drifted = state == "registered", state == "drifted"

    def client(client_id: str, key: str, secret: dict) -> dict:
        return {
            "client": client_id,
            "found": True,
            "keys": [key] if right else sorted([key, EXAMPLE_OTHER_THUMBPRINT]),
            "replay": right,
            "secrets": [] if right else [secret],
            "device_code": not right,
            "held_keys": [] if state == "unset" else [key],
            "held_replay": state != "unset",
            "held_alone": state != "unset",
        }

    def agent(client_id: str) -> dict:
        """One of the estate's agents: a person's, or a machine's, which
        holds as itself what HQ grants it; the one HQ grants nothing was
        given a permission in Pocket ID, and signs in with a secret."""

        grant = grants.get(client_id) or {}
        itself = not grant.get("delegated")
        return {
            "client": client_id,
            "found": True,
            "device_code": not itself,
            "restricted": right,
            "groups": ["admins"] if right else [],
            "itself": itself,
            "keys": [EXAMPLE_OTHER_THUMBPRINT] if itself and client_id != UNASKED else [],
            "replay": itself and client_id != UNASKED,
            "secrets": [EXAMPLE_SECRET] if client_id == UNASKED else [],
            "holds": ["read"] if client_id == UNASKED else list(grant.get("machine") or ()),
        }

    missing = [] if right else list(ROLE_CLAIMS)
    return {
        "read": True,
        # Never set up, the sign-in client pins a key HQ no longer signs with.
        "sign_in_client": client(settings.OIDC_RP_CLIENT_ID or "severino-hq", sign_in, EXAMPLE_CARRIED_SECRET)
        | ({"keys": [EXAMPLE_OTHER_THUMBPRINT]} if state == "unset" else {}),
        "manager_client": client(MANAGER_ID, EXAMPLE_KEY_ID, EXAMPLE_SECRET),
        "policy": {"name": "Agents" if right else BUILT_IN_POLICY, "missing": missing, "held": state != "unset"},
        "agents": [agent(client_id) for client_id in sorted({*grants, REGISTERED, UNASKED})],
        "settings": [
            {"key": key, "value": "open" if drifted and key == "allowUserSignups" else value}
            for key, value in _POCKET_ID_SETTINGS
        ],
    }


def pocket_id_manager(state: PocketIDState) -> None:
    """HQ's API in Pocket ID as the controller last reported it: its key made
    and the manager client not registered yet, registered and applied with the
    host's TPM holding the key and every reading right, that key taken before
    and refused now, that key no longer loaded by the TPM, registered with
    nothing in Pocket ID set yet, or registered with each thing it held
    before changed."""

    record = ManagedResource.objects.get(key=API_RECORD)
    registered = state in {"registered", "unset", "drifted"}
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
            "reason": "Registered" if registered else state.capitalize(),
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
        "allowlisted": [DOCUMENT, PERSON_AGENTS[0].document] if registered else [],
        "names": CLIENT_NAMES if registered else {},
        "held_by": "TPM 2.0 STM" if state != "unusable" else "",
        "unusable": "the host's TPM signer refused: this host's TPM no longer loads HQ's controller key"
        if state == "unusable"
        else "",
        "key_command": EXAMPLE_RENEW if state == "unusable" else "",
        **(_pocket_id_reading(state, record.spec["grants"]) if registered else {}),
    }
    ManagedResource.objects.filter(pk=record.pk).update(
        last_observed_at=now(), observed_generation=record.generation, status=status, conditions=[condition]
    )
