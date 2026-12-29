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
from typing import Annotated, Final, Literal, TypedDict

from django.db import transaction
from pydantic import Field
lazy from django.contrib.auth.models import User

from hq.domains.control_plane.desired_state import write_desired
from hq.domains.control_plane.models import ManagedResource, OperationRequest
from hq.domains.control_plane.observations.github import PROVIDER, WebhookRecord
from hq.domains.control_plane.provider_adapters.github_account import (
    ACCOUNT_KIND,
    CODE_SLOT,
    account_key,
)
lazy from hq.platform.core.models import LinkedAccount

from .answer_fields import CallMessage
from .asks import Standing
from .capabilities import Consented, consent
from .command_fields import Describe, RequiredText
from .connections.rows import offered_rows
from .effects import Effect
from .facts import last_held
from .integration_specs import CapabilitySpec
from .linked_accounts import forget, forgotten_since, github_account_of
from .record_errors import PolicyError, RecordConflict, Sentence, worded
from .resource_operations import OperationAsked, queue_reconcile
from .sealed_secrets import SEALS, set_secret
from .security import Capability, person_of
from .ui import ended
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
        Field(max_length=500, title="Redirect URI"),
        Describe(api="The redirect URI the authorization was asked with."),
    ]


@dataclass(frozen=True, slots=True)
class DisconnectCommand:
    pass


class AccountForgotten(TypedDict):
    """An account GitHub had already ended HQ's access to, forgotten in HQ with no work queued."""

    ok: Literal[True]
    message: CallMessage


def _asking(consented: Consented) -> tuple[User, LinkedAccount | None]:
    """The person who asks and the account they have, refused while work on it is under way."""

    person = person_of(consent(consented).principal)
    if person is None:
        raise PolicyError("Only a signed-in person has a GitHub account to connect.")
    if ManagedResource.objects.filter(key=account_key(person.pk)).exists():
        raise RecordConflict(IN_PROGRESS)
    return person, github_account_of(person.pk)


def _declared(consented: Consented, person: User, wants: str, code: str = "") -> OperationAsked:
    """Have the controller do what ``person`` ``wants`` with their own
    account, on a record that goes as it ends, and the code with it."""

    key = account_key(person.pk)
    resource = ManagedResource(key=key, kind=ACCOUNT_KIND)
    write_desired(resource, {"person": person.pk, "wants": wants})
    if code:
        set_secret(resource, CODE_SLOT, code, consent(consented).principal)
    return queue_reconcile(resource, consented=consented, reason="", once=f"{key}:{secrets.token_urlsafe(18)}")


@transaction.atomic
def connect(command: ConnectCommand, *, consented: Consented) -> OperationAsked:
    person, linked = _asking(consented)
    if linked is not None and linked.grant:
        raise RecordConflict("Your GitHub account is already connected.")
    sent = {"code": command.code, "code_verifier": command.verifier, "redirect_uri": command.redirect_uri}
    return _declared(consented, person, "connect", json.dumps(sent))


@transaction.atomic
def disconnect(_command: DisconnectCommand, *, consented: Consented) -> OperationAsked | AccountForgotten:
    person, linked = _asking(consented)
    if linked is None:
        raise RecordConflict("No GitHub account of yours is connected.")
    if linked.grant:
        return _declared(consented, person, "disconnect")
    # GitHub ended its grant, so nothing is left to end there.
    forget(linked)
    return {"ok": True, "message": ended(f"Disconnected @{linked.login}")}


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
    # What failed before they disconnected is over with it.
    if linked is None and newest and newest.completed_at and forgotten_since(person, newest.completed_at):
        newest = None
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
