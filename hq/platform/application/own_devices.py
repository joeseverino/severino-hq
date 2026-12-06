"""The clients a person registered in HQ as their own devices, the half of a
device's standing HQ keeps (docs/Security.md#agents)."""

import logging
import re
from dataclasses import dataclass
from typing import Annotated, Literal, TypedDict

from django.db import DatabaseError, transaction

from hq.platform.core.models import OwnDevice
lazy from hq.platform.core.audit import say_on_delete, say_on_save

from .command_fields import Describe
from .integration_specs import REGISTERED_CLIENT_ID
from .linked_accounts import SIGN_IN, linked_login
from .record_errors import PolicyError
from .security import Principal, person

logger = logging.getLogger("severino.agents")


SET_OWN_DEVICE = "agent.device.set"

# A client id the identity provider could have registered, as a token names it.
REGISTERED = re.compile(REGISTERED_CLIENT_ID)


def registered(client_id: str, person_key: str) -> bool:
    """Whether the person whose sign-in key is ``person_key`` registered ``client_id`` as theirs.

    The person is found by the subject bound at their sign-in, so a token
    another person signed in through the same client matches nothing. Fails
    closed: a registry that cannot be read leaves the token an agent's.
    """

    if not person_key or not REGISTERED.fullmatch(client_id):
        return False
    try:
        return OwnDevice.objects.filter(
            client_id=client_id,
            user__linked_accounts__provider=SIGN_IN,
            user__linked_accounts__login=person_key,
        ).exists()
    except DatabaseError:
        logger.warning(
            "Own devices unreadable; %s stands as an agent.", client_id, extra={"event": "agents.devices.unreadable"}
        )
        return False


def devices_of(user) -> list[OwnDevice]:
    return list(OwnDevice.objects.filter(user=user))


@dataclass(frozen=True, slots=True)
class OwnDeviceCommand:
    """Whether this client is one of the signed-in person's own devices."""

    registered: Annotated[bool, Describe(api="Whether the client is registered as your own device.")]


class OwnDeviceSet(TypedDict):
    """One client's place among your own devices, as the call left it."""

    ok: Literal[True]
    client_id: Annotated[str, Describe("The client the call added or removed, by its client id.")]
    registered: Annotated[bool, Describe("Whether the client is one of your own devices now.")]


def set_own_device(command: OwnDeviceCommand, *, principal: Principal, current_client_id: str) -> OwnDeviceSet:
    """Register a client as the signed-in person's device, or remove it. Set, not toggled.

    Only for the person doing it: nobody registers a device for someone else.
    """

    user = person(principal)
    client = current_client_id
    with transaction.atomic():
        held = OwnDevice.objects.select_for_update().filter(user=user, client_id=client).first()
        if (held is not None) == command.registered:
            return {"ok": True, "client_id": client, "registered": command.registered}
        if command.registered:
            if not linked_login(user, SIGN_IN):
                raise PolicyError("You have not signed in through Pocket ID, so no device's token can name you yet.")
            row = OwnDevice(user=user, client_id=client)
            say_on_save(row, f"{client} added to your own devices")
            row.save()
        else:
            say_on_delete(held, f"{client} removed from your own devices")
            held.delete()
    return {"ok": True, "client_id": client, "registered": command.registered}
