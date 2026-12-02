"""Open a playbook's form on inputs HQ holds: a finding's current, authorized
ones, or a run's own for Run again."""

from contextlib import suppress
from typing import TYPE_CHECKING, Any
from urllib.parse import parse_qs, urlsplit

from django.core.exceptions import ValidationError as DjangoValidationError
from pydantic import TypeAdapter, ValidationError

from hq.domains.control_plane.models import OperationRequest

from ..record_errors import PolicyError, RecordNotFound
from .model import LookInto
from .steps import Press
lazy from .. import automation_runs
lazy from .derived import estate_findings, finding_key, rule_of
lazy from .rules import rule_for

if TYPE_CHECKING:
    from ..security import Principal


def finding_run(capability: str, key: str, principal: Principal) -> dict[str, Any]:
    """The values a finding's fix or investigation fills its playbook's form
    with, only while this reader's finding offers that command: a key that
    names no finding the reader sees is a missing record, and a finding that
    does not offer the run refuses it as it stands."""

    rule = rule_of(key)
    standing = estate_findings(principal=principal, rule=rule) if rule_for(rule) is not None else ()
    finding = next((each for each in standing if finding_key(each) == key), None)
    if finding is None:
        raise RecordNotFound("No finding you can see has that key.")
    if automation_runs.runs_procedure(capability):
        for link in (*finding.offers, *(step.link for step in finding.steps if isinstance(step, Press))):
            query = parse_qs(urlsplit(link.url).query)
            if link.capability == capability and not link.refusal and query.get("finding") == [key]:
                return _investigation_fields(capability, query["hosts"], finding.look_into)
    raise PolicyError("That finding does not offer this run now, so nothing ran.")


def run_again(capability: str, run_id: str) -> dict[str, Any]:
    """What Run again fills the playbook's form with from the run ``run_id``
    of it: its machines, and its parameters only where it acted, so a
    preview's inputs never fill a run that acts. Empty for any other run."""

    # An id that is no UUID names no run.
    with suppress(DjangoValidationError):
        run = OperationRequest.objects.filter(pk=run_id, action=OperationRequest.Action.RUN).first()
        asked = (run.input or {}) if run is not None else {}
        if asked and automation_runs.capability_name(str(asked.get("operation", ""))) == capability:
            parameters = {} if automation_runs.CHECK in asked else asked.get("parameters") or {}
            return {
                "hosts": list(asked.get("hosts") or ()),
                **{f"parameters.{name}": value for name, value in parameters.items()},
            }
    return {}


def _investigation_fields(capability: str, hosts: list[str], look_into: LookInto) -> dict[str, Any]:
    initial: dict[str, Any] = {"hosts": hosts}
    manifest = next(
        (
            each
            for each in automation_runs.operation_registry().values()
            if automation_runs.capability_name(each.id) == capability
        ),
        None,
    )
    declared = manifest.input_type.model_fields if manifest else {}
    for name, value in look_into.inputs.items():
        if field := declared.get(name):
            with suppress(ValidationError):
                initial[f"parameters.{name}"] = TypeAdapter(field.rebuild_annotation()).validate_python(
                    value, strict=True
                )
    return initial
