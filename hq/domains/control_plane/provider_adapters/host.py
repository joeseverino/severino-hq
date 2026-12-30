"""HQ's own systemd units on the machine its controller runs on, as declared.

The declared set is the set the release installed: a sweep takes on each unit
the host.unit reading finds that the repository ships, and forgets one the
reading no longer lists, so nobody adopts or removes one by hand. The
controller acts on them through root's unit socket on its own machine
(controller/host/unit), which checks the name against the installed set
itself; nothing here starts or enables a unit unasked.
"""

from typing import Annotated, Any, Literal

from pydantic import Field

from hq.platform.application.describe import Describe
lazy from hq.platform.application.unit_flow import changed_by_done

from ..inbound_spec import InboundSpec
from ..observations import host as readings
from ..observations.github import DEPENDENCY_RUN_KIND
from ..observations.host import SystemdName, UnitName
from ..provider_spec import SAVED_ONLY, ProviderModel, ProviderSpec, ReadoutRow, applies, key_from
from ..works_with import WorksWith
from .pocket_id import API_KIND


class HostUnitSpec(ProviderModel):
    """One unit HQ's release installs, by name, asked only not to have
    failed, since its unit file is the release's and HQ does not edit it."""

    unit: Annotated[UnitName, Describe(api="The unit's name, as systemd knows it.")] = Field(title="Unit")
    failure: Annotated[
        Literal[""],
        Describe(api="The failed state systemd reports for the unit, with its result. A declaration leaves it empty."),
    ] = Field(
        default="",
        title="Failure",
    )


class HostUnitAsked(ProviderModel):
    """The unit systemd was asked to act on."""

    unit: str


def _unit_from_record(record: readings.HostUnitRecord) -> dict[str, Any] | None:
    """The unit as declared; None for a service of the machine's own, read only
    while it fails or restarts, so its coming and going is no change."""

    if record.foreign:
        return None
    return {"unit": record.unit, "failure": _failure(record)}


def _failure(record: readings.HostUnitRecord) -> str:
    """The unit's own account of its failure: systemd holds a unit of any
    type that failed as ActiveState failed, and says why in its Result."""

    if record.active != "failed":
        return ""
    return f"Failed: {record.result}" if record.result else "Failed"


def _said(fields: dict[str, Any]) -> str:
    return SystemdName(fields.get("unit", "")).said


def _unit_identity(spec: dict[str, Any]) -> tuple[str, ...]:
    return (spec.get("unit", ""),)


UNIT = ProviderSpec(
    readings.UNIT_KIND,
    "A systemd unit HQ's release installs on HQ's machine, which HQ can start, restart, enable or clear.",
    HostUnitSpec,
    actions={
        # Nothing converges and nothing runs unasked: a deploy stops some of
        # these on purpose while it replaces the release.
        "reconcile": SAVED_ONLY,
        "start": applies(),
        "restart": applies(),
        "reset-failed": applies(),
        "enable": applies(),
    },
    reports=dict.fromkeys(("start", "restart", "reset-failed", "enable"), HostUnitAsked),
    label="HQ unit",
    # Said as a person reads it; the name systemd files it under is the spec's.
    readout=lambda spec, status: (ReadoutRow("Unit", _said(spec), _said(status), ("unit",)),),
    name=_said,
    _from_record=_unit_from_record,
    # A failed unit is its own report, which nobody changed and no apply mends.
    reported_fields=("failure",),
    controller_machine=True,
    listed_whole=lambda spec: "",
    identity=_unit_identity,
    key_hint=lambda spec: key_from(spec.get("unit", "")),
    # Every read declares the units the release installed.
    sourced=lambda _resource: True,
    declaration_only=True,
)

DEFINITIONS = (UNIT,)
# The readings module's declarations, which admitting this adapter admits.
OBSERVATIONS = readings.OBSERVATIONS
# What happened to a container, by the action Docker names it with.
_CONTAINER_EVENTS = {
    f"{readings.DOCKER_CONTAINER}.{action}": words
    for action, words in {
        "start": "Container started",
        "die": "Container stopped",
        "oom": "Container ran out of memory",
        "destroy": "Container removed",
    }.items()
}
INBOUND = {
    readings.PROVIDER: InboundSpec(
        {
            **{f"{readings.UNIT_JOB}.{result}": (readings.UNIT_KIND,) for result in readings.JOB_ENDS},
            **{
                f"{readings.DEPENDENCY_RUN}.{result}": (DEPENDENCY_RUN_KIND, readings.UNIT_KIND)
                for result in readings.JOB_ENDS
            },
            **{f"{readings.OWN_RUN}.{result}": (readings.UNIT_KIND,) for result in readings.WENT_WRONG},
            # The key each shows, read again: the sign-in key by the web, the
            # manager's by the reconcile that reports it; and the units too
            # where the probe went wrong, as a unit job's end reads them.
            f"{readings.SIGN_IN_KEY}.done": (readings.SIGN_IN_KEY_KIND,),
            f"{readings.MANAGER_KEY}.done": (API_KIND,),
            **{
                f"{readings.SIGN_IN_KEY}.{result}": (readings.SIGN_IN_KEY_KIND, readings.UNIT_KIND)
                for result in readings.WENT_WRONG
            },
            **{f"{readings.MANAGER_KEY}.{result}": (API_KIND, readings.UNIT_KIND) for result in readings.WENT_WRONG},
            readings.MACHINE_STARTED: (readings.REBOOT_KIND, readings.UNIT_KIND),
            **dict.fromkeys((readings.DOCKER_CONTAINER, *_CONTAINER_EVENTS), readings.CONTAINER_CHANGED),
        },
        named={
            **{f"{readings.UNIT_JOB}.{result}": readings.ended("Unit job", result) for result in readings.JOB_ENDS},
            **{
                f"{readings.DEPENDENCY_RUN}.{result}": readings.ended("Dependency run", result)
                for result in readings.JOB_ENDS
            },
            **{f"{readings.OWN_RUN}.{result}": readings.ended("HQ run", result) for result in readings.WENT_WRONG},
            **{
                f"{readings.SIGN_IN_KEY}.{result}": readings.ended("Sign-in key probe", result)
                for result in readings.JOB_ENDS
            },
            **{
                f"{readings.MANAGER_KEY}.{result}": readings.ended("Manager key probe", result)
                for result in readings.JOB_ENDS
            },
            readings.MACHINE_STARTED: "Machine started",
            # Its health is said with Docker's own word after it.
            readings.DOCKER_CONTAINER: "Container",
            **_CONTAINER_EVENTS,
        },
        # A unit's event names it as systemd does; a container's name holds
        # no escape, so it reads the same.
        worded=lambda subject: SystemdName(subject).said,
        settled={
            f"{readings.UNIT_JOB}.done": lambda unit: not changed_by_done(unit),
            **{f"{readings.OWN_RUN}.{result}": lambda _unit: True for result in readings.WENT_WRONG},
        },
    )
}
SHARED = readings.SHARED

WORKS_WITH = {
    "host": WorksWith(
        name="HQ's own machine",
        reads={
            "firewall": ("host.firewall",),
            "disk": ("host.filesystem",),
            "restarts due": ("host.reboot",),
            "HQ's units": ("host.unit", "host.render_status", "host.rehearsal", "host.tailnet_lock"),
        },
        changes={
            "HQ's units": ("host.unit",),
        },
    ),
}
