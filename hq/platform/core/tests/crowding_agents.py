"""Agents, devices and grants in each state the example estate's three never
stand in, planted on it for the crowded set (``crowding.crowd``)."""

from datetime import timedelta

from django.conf import settings

from hq.domains.control_plane.models import ManagedResource
from hq.domains.control_plane.provider_adapters.pocket_id import API_RECORD
from hq.platform.application import agent_access, agent_admission, agent_registry, denials
from hq.platform.application.agent_access import SET_AGENT_BLOCK
from hq.platform.application.agent_devices import BLOCK_AGENT_DEVICE
from hq.platform.application.capabilities import run_capability
from hq.platform.application.linked_accounts import sign_in_subject
from hq.platform.application.refusal_codes import Code
from hq.platform.application.security import (
    API_INTERFACE,
    MCP_INTERFACE,
    Capability,
    agent_grantable,
    device_principal,
    web_principal,
)
from hq.platform.application.tokens import Ungranted, granted, token_principal
from hq.platform.core.audit import stamped
from hq.platform.core.example_estate import agents, doors
from hq.platform.core.example_estate.names import LAPTOP_NAME, MACHINE, PHONE_NAME, now, tailnet_v4
from hq.platform.core.models import AgentDevice, AgentIdentity

# The owner's assistant whose last sign-in did not carry one permission HQ
# offers, as one a release added since would be; the server it calls from
# waits for approval, it calls too fast, and it holds every stream it may.
ASSISTANT = "example-assistant"
NOT_CARRIED = Capability.LOOK_UP_PUBLIC_RECORDS
RATE_LIMITED_TIMES = 14
# A reader the viewer signed in, its device blocked, whose token carries more than a viewer holds.
READER = "calendar-reader"
READER_CLAIMS = {"client_id": READER, "sub": agents.VIEWER_PERSON, "scope": "read write_calendar"}
# A machine's client, blocked.
RUNNER = "docs-runner"
# One granted and not called yet, one whose first call came from a server that
# waits for approval, and one that called and is granted nothing.
GRANTED, DEPLOYER, UNASKED = "example-reports", "example-deploy", "nightly-agent"
# The owner's phone app, granted since Pocket ID last took HQ's grants.
PHONE = "owner-phone"
PHONE_CLAIMS = {"client_id": PHONE, "sub": agents.PERSON, "scope": "own_device read"}
# A client the owner signed in through that HQ grants nothing, refused at admission.
UNGRANTED = "coding-agent"


def _machine(client: str, scope: str = "read") -> dict[str, str]:
    """The claims of a client calling as itself."""

    return {"client_id": client, "sub": f"client-{client}", "scope": scope}


def planted(owner) -> None:
    """Each of them, on the estate ``owner`` owns."""

    first_seen, joined = (now() - timedelta(days=days) for days in (agents.FIRST_SEEN, agents.JOINED))
    _assistant(first_seen)
    with agents.on_day(first_seen), agents.first_call(API_INTERFACE):
        agent_registry.observe(token_principal(_machine(RUNNER, "read sync_documentation"), API_INTERFACE))
    with agents.on_day(first_seen), agents.first_call(MCP_INTERFACE):
        agents.observe_from(token_principal(_machine(UNASKED), MCP_INTERFACE), MACHINE)
    with agents.on_day(joined), agents.first_call(MCP_INTERFACE):
        agents.observe_from(agents.signed_in(READER_CLAIMS, MCP_INTERFACE), PHONE_NAME)
        agents.observe_from(token_principal(_machine(DEPLOYER), MCP_INTERFACE), MACHINE)
    _blocked(owner)
    phone, person_key = granted(PHONE_CLAIMS), sign_in_subject(settings.OIDC_ISSUER, agents.PERSON)
    with agents.first_call(MCP_INTERFACE):
        agent_registry.observe(device_principal(PHONE, phone - {"own_device"}, phone, person_key=person_key))
    for client, granting in (
        (RUNNER, {"machine": ["read", "sync_documentation"]}),
        (GRANTED, {"machine": ["read"]}),
        (DEPLOYER, {"machine": ["read"]}),
        (READER, {"delegated": True}),
    ):
        agents.grant(owner, client, granting)
    agents.pocket_id_manager("registered")
    _given_in_pocket_id()
    agents.grant(owner, PHONE, {"delegated": True})
    with doors.mcp():
        try:
            token_principal({"client_id": UNGRANTED, "sub": agents.PERSON, "scope": "openid profile"}, MCP_INTERFACE)
        except Ungranted as refused:
            agent_registry.observe_ungranted(refused.principal)


def _assistant(first_seen) -> None:
    scope = " ".join(sorted(agent_grantable() - {NOT_CARRIED}))
    caller = agents.signed_in({"client_id": ASSISTANT, "sub": agents.PERSON, "scope": scope}, MCP_INTERFACE)
    with agents.on_day(first_seen), agents.first_call(MCP_INTERFACE):
        for device in (LAPTOP_NAME, MACHINE):
            agents.observe_from(caller, device)
    # A minute of refusals, written as the one row that counts them.
    counted = {"created_at": now() - timedelta(minutes=14), "metadata": {denials.COUNT: RATE_LIMITED_TIMES}}
    with stamped(lambda *_: counted), doors.mcp(), agent_registry.as_its_caller(caller):
        denials.record_denial(interface=MCP_INTERFACE, reason=Code.RATE_LIMITED, actor=ASSISTANT)
    # Stopped at its admission: the tailnet placed the address on no device.
    stopped = agent_admission.Stopped(caller, agent_access.unplaced(Code.DEVICE_UNKNOWN))
    with doors.mcp(), agent_registry.as_its_caller(caller):
        agent_admission.refused(stopped, source=tailnet_v4(None))
    agents.listen(caller, settings.SEVERINO_AGENT_STREAMS_AT_ONCE)


def _blocked(owner) -> None:
    """The runner blocked from its row, and the reader's one device from its own."""

    moment = now() - timedelta(days=1)
    with agents.on_day(moment), doors.page("agent_block"):
        answer = run_capability(
            SET_AGENT_BLOCK,
            {"blocked": True},
            principal=web_principal(owner),
            target=RUNNER,
            idempotency_key="example-block",
        )
    doors.done(answer)
    AgentIdentity.objects.filter(client_id=RUNNER).update(blocked_at=moment)
    with agents.on_day(moment):
        device = agents.decide_device(owner, READER, BLOCK_AGENT_DEVICE, "blocked")
    AgentDevice.objects.filter(pk=device.pk).update(blocked_at=moment)


def _given_in_pocket_id() -> None:
    """The runner holding a permission in Pocket ID that HQ never granted it."""

    record = ManagedResource.objects.get(key=API_RECORD)
    record.status["agents"] = [
        {**each, "holds": [*each["holds"], "write_calendar"]} if each["client"] == RUNNER else each
        for each in record.status["agents"]
    ]
    record.save(update_fields=["status"])
