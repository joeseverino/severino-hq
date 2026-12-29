"""A person's own GitHub account, connected to HQ through its GitHub App.

GitHub proves whose account it is, so its number and login are kept as the
person's ``LinkedAccount``, with the grant that lets HQ act there as them.

Security: the web never holds a token or the App's client secret. It seals the
code GitHub gave the person's browser to the controller, which alone makes the
grant, opens it and renews it, and hands each one back sealed (``linked_accounts.keep_grant``).
A grant takes the place only of the one it was made from, so an old one is
never kept over a newer. One account, by its number, is one person's.
"""

import json
import secrets
from dataclasses import dataclass
from datetime import datetime
from typing import Annotated, Final

from django.db import transaction
from pydantic import Field

from hq.domains.control_plane.desired_state import write_desired
from hq.domains.control_plane.models import ManagedResource, OperationRequest
from hq.domains.control_plane.observations.github import PROVIDER, WebhookRecord
from hq.domains.control_plane.provider_adapters.github_account import (
    ACCOUNT_KIND,
    CODE_SLOT,
    account_key,
)

from .asks import Standing
from .capabilities import Consented, consent
from .command_fields import Describe, RequiredText
from .connections.rows import offered_rows
from .effects import Effect
from .facts import last_held
from .integration_specs import CapabilitySpec
from .linked_accounts import github_account_of
from .record_errors import PolicyError, RecordConflict, Sentence, worded
from .resource_operations import OperationAsked, queue_reconcile
from .sealed_secrets import SEALS, set_secret
from .security import Capability, person_of
from .work_runs import standing

CONNECT = "github.account.connect"
DISCONNECT = "github.account.disconnect"

IN_PROGRESS: Final = "Your GitHub account is still being connected or disconnected."


@dataclass(frozen=True, slots=True)
class ConnectCommand:
    """What GitHub sent the person's browser back with, and what proves they asked."""

    code: Annotated[
        RequiredText,
        Field(max_length=200, title="Code", json_schema_extra={"writeOnly": True}),
        Describe(api="GitHub's code."),
    ]
    verifier: Annotated[
        RequiredText,
        Field(max_length=128, title="Verifier", json_schema_extra={"writeOnly": True}),
        Describe(api="The PKCE verifier the authorization was asked with."),
    ]
    redirect_uri: Annotated[
        RequiredText,
        Field(max_length=500, title="Callback URL"),
        Describe(api="The callback URL the authorization was asked with."),
    ]


@dataclass(frozen=True, slots=True)
class DisconnectCommand:
    pass


def _declared(consented: Consented, wants: str, code: str = "") -> OperationAsked:
    """Have the controller do what the person ``wants`` with their own
    account, on a record that goes as it ends, and the code with it."""

    principal = consent(consented).principal
    person = person_of(principal)
    if person is None:
        raise PolicyError("Only a signed-in person has a GitHub account to connect.")
    key = account_key(person.pk)
    if ManagedResource.objects.filter(key=key).exists():
        raise RecordConflict(IN_PROGRESS)
    holds = (linked := github_account_of(person.pk)) is not None and bool(linked.grant)
    if holds and wants == "connect":
        raise RecordConflict("Your GitHub account is already connected.")
    if not holds and wants == "disconnect":
        raise RecordConflict("No GitHub account of yours is connected.")
    resource = ManagedResource(key=key, kind=ACCOUNT_KIND)
    write_desired(resource, {"person": person.pk, "wants": wants})
    if code:
        set_secret(resource, CODE_SLOT, code, principal)
    return queue_reconcile(resource, consented=consented, reason="", once=f"{key}:{secrets.token_urlsafe(18)}")


@transaction.atomic
def connect(command: ConnectCommand, *, consented: Consented) -> OperationAsked:
    sent = {"code": command.code, "code_verifier": command.verifier, "redirect_uri": command.redirect_uri}
    return _declared(consented, "connect", json.dumps(sent))


@transaction.atomic
def disconnect(command: DisconnectCommand, *, consented: Consented) -> OperationAsked:
    del command
    return _declared(consented, "disconnect")


@dataclass(frozen=True, slots=True)
class Connected:
    """How one person's GitHub account stands with HQ, as their Connection page draws it."""

    # The login GitHub gave, and since when; "" for none.
    login: str
    since: datetime | None
    # Whether HQ holds a grant GitHub has not refused.
    holds: bool
    # How the last connecting or disconnecting they asked for stands.
    asked: Standing
    # What that is, while it is under way: "connect", "disconnect" or "".
    wants: str
    # The one setup step still to do before anyone can connect; "" for none.
    missing: str


def client_id() -> str:
    """What names the GitHub App a person authorizes, "" while none can be."""

    return next((record.client_id for _read, record in last_held(WebhookRecord)), "")


def missing_step() -> Sentence:
    """What HQ's GitHub App still lacks for a person to connect through it; "" for nothing."""

    apps = [row for row in offered_rows() if row.provider == PROVIDER]
    if not apps:
        return worded("HQ has no GitHub App.")
    if not any(row.manages for row in apps):
        return worded("HQ's GitHub App only reads.")
    return worded("") if client_id() else worded("HQ's GitHub App has no client secret.")


def connected(person: int) -> Connected:
    linked = github_account_of(person)
    # Each ask is queued under its person's key, so theirs are one range of the index.
    mine = f"{account_key(person)}:"
    last = OperationRequest.objects.filter(idempotency_key__gte=mine, idempotency_key__lt=f"{mine[:-1]};")
    newest = last.select_related("resource").order_by("-created_at").first()
    return Connected(
        login=linked.login if linked else "",
        since=linked.updated_at if linked else None,
        holds=bool(linked and linked.grant),
        asked=standing(newest) if newest else Standing(),
        wants=newest.resource.spec["wants"] if newest and newest.resource else "",
        missing=missing_step(),
    )


def capabilities() -> tuple[CapabilitySpec, ...]:
    return (
        CapabilitySpec(
            CONNECT,
            "Let HQ act on GitHub as you, through its GitHub App.",
            Effect.REMOTE_WRITE,
            Capability.CONNECT_ACCOUNT,
            ConnectCommand,
            connect,
            needs=(SEALS,),
            execution_notes=("Seal GitHub's code to the controller, which exchanges it once.",),
            label="Connect your GitHub account",
            verb="Connect",
            reached_from="connection",
            tools=(PROVIDER,),
        ),
        CapabilitySpec(
            DISCONNECT,
            "End HQ's access to your GitHub account, at GitHub and here.",
            Effect.REMOTE_WRITE,
            Capability.CONNECT_ACCOUNT,
            DisconnectCommand,
            disconnect,
            execution_notes=("Forget the account in HQ even where GitHub does not answer.",),
            label="Disconnect your GitHub account",
            verb="Disconnect",
            reached_from="connection",
            tools=(PROVIDER,),
        ),
    )
