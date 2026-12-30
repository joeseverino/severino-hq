"""Portainer: the containers HQ watches, as declared.

The controller (controller/providers) reads and acts on them; what is declared
about them is here.
"""

from typing import Annotated, Any, TypedDict

from pydantic import Field, field_validator

from hq.platform.application.command_fields import RequiredText, checked
from hq.platform.application.containers.standard import CHECK_IDS, STANDARD
from hq.platform.application.describe import Describe
from hq.platform.application.json_schemas import MESSAGE, choices
from hq.platform.application.records.fields import OneOf

from ..connection_shapes import API_TOKEN, ConnectionRef
from ..observations import portainer as readings
from ..provider_spec import (
    SAVED_ONLY,
    ConnectionKind,
    ControllerVerification,
    ProviderModel,
    ProviderSpec,
    ReadoutRow,
    applies,
    key_from,
)
from ..works_with import WorksWith

# A check of the container standard, by id, chosen by what a container that fails it does.
type HardeningCheck = Annotated[
    str, OneOf(sorted(CHECK_IDS)), Field(json_schema_extra=choices(sorted((c.id, str(c.unmet)) for c in STANDARD)))
]
type AcceptedReason = Annotated[str, Field(title="Reason", pattern=r"\S")]


class PortainerContainerSpec(ProviderModel):
    """One container HQ is responsible for keeping up, not for defining.

    Identity and nothing else: its definition lives in whatever compose file
    created it, which HQ does not see, so declaring one says "this is mine to
    watch and to cycle", and reconciliation is locked with nothing to converge.
    """

    connection_ref: Annotated[ConnectionRef, Describe(api="The Portainer that manages this machine.")] = Field(
        title="Portainer",
    )
    host: Annotated[RequiredText, Describe(api="The machine the container runs on.")] = Field(
        max_length=160,
        title="Runs on",
    )
    name: Annotated[RequiredText, Describe(api="The container name, as Docker reports it.")] = Field(
        max_length=200,
        title="Container",
    )
    by_design: Annotated[
        dict[HardeningCheck, AcceptedReason],
        Describe(api="Each check its job requires it to fail, by its id, and why, such as It binds port 53."),
    ] = Field(default_factory=dict, title="Accepted failures")

    @field_validator("by_design")
    @classmethod
    @checked
    def _reasons_trimmed(cls, value: dict[str, str]) -> dict[str, str]:
        return {check: reason.strip() for check, reason in value.items()}


@MESSAGE
class StopInput(TypedDict):
    """What a claimed stop of a container is told of it."""

    carries_docker: bool
    """Whether HQ reaches Docker on its machine through it, so nothing answers once it has stopped."""


# What carries HQ's calls to Docker takes the answer down with it.
_READ_BACK = ControllerVerification(timeout_seconds=60, interval_seconds=5)


class PortainerContainerStatus(ProviderModel):
    """A container as an action left it, and each container it then answered as."""

    host: str
    container: str
    state: str
    containers: list[readings.ContainerRecord]


def _container_readout(spec: dict[str, Any], status: dict[str, Any]) -> tuple[ReadoutRow, ...]:
    # No "Runs on" row: the card carries the machine as a link, and printing it
    # here as text would say it twice in the same box.
    #
    # No "State" row either: what a container is doing comes from the sweep and
    # is on the card above, with its uptime.
    return (ReadoutRow("Container", spec.get("name", ""), status.get("name", ""), ("name",)),)


def _container_from_record(record: readings.ContainerRecord) -> dict[str, Any]:
    return {
        "connection_ref": record.connection_ref,
        "host": record.host,
        "name": record.name,
    }


def _container_adopts(record: readings.ContainerRecord) -> bool:
    """A container a compose project created is declared in its compose file.
    One started by hand is declared nowhere, so it waits for a person."""

    return bool(record.stack)


def _container_identity(spec: dict[str, Any]) -> tuple[str, ...]:
    return (spec.get("host", ""), spec.get("name", ""))


def _container_key_hint(spec: dict[str, Any]) -> str:
    return key_from(f"{spec.get('host', '')}-{spec.get('name', '')}")


CONTAINER = ProviderSpec(
    readings.CONTAINER_KIND,
    "A container HQ watches.",
    PortainerContainerSpec,
    record=readings.ContainerRecord,
    actions={
        "reconcile": SAVED_ONLY,
        # Any container, even one Portainer did not create: these are
        # Docker's verbs, not Portainer's.
        "restart": applies(verification=_READ_BACK),
        "start": applies(),
        "stop": applies(verification=_READ_BACK),
    },
    reports=dict.fromkeys(("restart", "start", "stop"), PortainerContainerStatus),
    label="Container",
    connection_providers=("portainer",),
    # No facet, no hostnames and no seed, so it is never offered as a way
    # to publish a name. A container answers wherever its ports are pointed
    # and the declaration does not say where that is; inventing a hostname
    # from a container name would put a service on the board that no name
    # reaches. It is adopted from what a sweep found, which is the only
    # place its identity is known.
    readout=_container_readout,
    _from_record=_container_from_record,
    adopts=_container_adopts,
    listed_whole=lambda spec: spec.get("host", ""),
    identity=_container_identity,
    key_hint=_container_key_hint,
    advanced_fields=("by_design",),
    # Mark as intended, beside each check it fails (``containers.hardening``).
    pressed_fields=("by_design",),
    # An operator's word, which no sweep can confirm.
    unobservable_fields=("by_design",),
    declaration_only=True,
    choices="hq.platform.application.provider_choices:container",
)


DEFINITIONS = (CONTAINER,)
OBSERVATIONS = readings.OBSERVATIONS

# The connection this provider's credential arrives through, beside its kinds:
# admitting the module admits both.
CONNECTIONS = {
    "portainer": ConnectionKind(
        "Portainer",
        "coarse",
        API_TOKEN,
        create="A Portainer administrator's access token, under My account, Access tokens.",
        create_url="https://docs.portainer.io/api/access",
        gives="Every container on your machines, with its image, stack, volumes and networks.",
    )
}

WORKS_WITH = {
    "portainer": WorksWith(
        reads={
            "containers": ("portainer.container", "portainer.runtime", "portainer.compose_project"),
            "images": ("portainer.image",),
            "networks": ("portainer.network",),
            "volumes": ("portainer.volume",),
            "load": ("machine.telemetry", "portainer.environment"),
        },
        changes={
            "start, stop, restart": ("portainer.container",),
        },
    ),
}
