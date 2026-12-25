"""The press census (``mise run audit:presses``): every press HQ offers for a
finding, on each rule's own examples and on the data sets asked or a copy of a
real database, which it never writes to, with each a record's page draws in its
head of a command a workflow's step takes, and each adopted playbook's own run
from its command's page: what pressing it leaves behind, and which workflow
files that work.

Each press a finding offers is pressed as its link submits it (a form as its
page opens holding, its confirmation ticked), inside a transaction rolled back
after, and judged by the rows it left: an operation queued (work that outlives
the request), a held request, a declaration whose generation moved (work the
controller converges later), a read asked, or nothing that outlasts it. It
ends with each press that starts work no workflow (``SequenceSpec``) files:
none is of its operation (``OperationRequest.instance``), and no workflow's way moved.
"""

import logging
import uuid
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any, override

from django import forms
from django.contrib import messages
from django.contrib.messages import get_messages
from django.core.management import call_command
from django.db import transaction
from django.test import Client
from django.test.utils import setup_databases, setup_test_environment, teardown_databases

from hq.domains.control_plane.models import (
    ApprovalRequest,
    ManagedResource,
    OperationRequest,
)
from hq.platform.application import capabilities, instances, reading_due, sequences
from hq.platform.application.automation_adoption import operation_registry
from hq.platform.application.automation_runs import capability_name
from hq.platform.application.command_forms import CONFIRMATION
from hq.platform.application.command_routes import command_reach, command_url
from hq.platform.application.entity_links import page_url
from hq.platform.application.findings import rules
from hq.platform.application.findings.derived import estate_findings
from hq.platform.application.findings.steps import OfferedPress, Plays, Runs
from hq.platform.application.projection import projection_scope
from hq.platform.application.references import Kind
from hq.platform.application.resource_capabilities import kind_converges
from hq.platform.application.security import web_principal
from hq.platform.application.tests.finding_estates import as_examples_are, firing, standing
from hq.platform.application.web_writes import RETRY_KEY_FIELD
from hq.platform.application.workflow_contracts import ActionLink
from hq.platform.core import example_estate, seeds
from hq.platform.core.database_copy import on_a_copy
from hq.platform.core.example_estate import doors
from hq.platform.core.management.commands.findings_profile import _user
from tools.task import usage


@dataclass(frozen=True, slots=True)
class Left:
    """What one press left behind."""

    operations: int
    held: int
    declarations: int
    reads: int
    filed: tuple[str, ...]
    refusal: str

    @property
    def said(self) -> str:
        if self.refusal:
            return f"refused: {self.refusal}"
        parts = [
            *([f"queues {self.operations} operation(s)"] if self.operations else []),
            *([f"holds {self.held} request(s) for approval"] if self.held else []),
            *([f"moves {self.declarations} declaration generation(s)"] if self.declarations else []),
            *([f"asks {self.reads} read(s)"] if self.reads else []),
        ]
        return ", ".join(parts) or "nothing that outlasts the request"

    @property
    def starts_work(self) -> bool:
        return not self.refusal and bool(self.operations or self.held or self.declarations or self.reads)


@dataclass(frozen=True, slots=True)
class _Head:
    """A press a record's page draws in its head, as the census presses it."""

    capability: str
    target: str
    url: str
    method: str
    refusal: str
    effect: str


@dataclass(frozen=True, slots=True)
class _Estate:
    """An estate HQ holds while it is read: its name, whose presses are
    pressed, and each press offered there with the rule or the page offering it."""

    name: str
    owner: Any
    offered: list[tuple[str, ActionLink | _Head]]


def main() -> None:
    """The census of what the task was asked (``mise tasks info audit:presses``)."""

    # A page answered here carries the context it drew, which a form press is read from.
    setup_test_environment()
    _rules()
    _sequences()
    _presses(_estates())


def _estates() -> Iterator[_Estate]:
    asked = usage()
    if path := asked.text("path"):
        with on_a_copy(Path(path)):
            call_command("migrate", verbosity=0)
            yield _whole(Path(path).name, _user(asked.text("user")))
        return
    names = list(seeds.SEEDS) if asked.switch("every_seed") else asked.repeated("seeds")
    databases = setup_databases(verbosity=0, interactive=False)
    try:
        # The shell's door with nobody bound, as the seed walk's tests hold it:
        # each set binds who made each of its writes, and each press its own request.
        with doors.seeding("press_census"):
            yield from _examples()
            for name, owner in seeds.each_built(names):
                yield _whole(name, owner)
    finally:
        teardown_databases(databases, verbosity=0)


def _examples() -> Iterator[_Estate]:
    """Each example that raises a rule, by the name ``dev:look`` draws it by, with the presses that rule's findings offer."""

    with as_examples_are():
        for rule, fires in firing().items():
            for at, example in enumerate(fires, 1):
                with standing(example):
                    owner = example_estate.example_owner()
                    yield _Estate(f"finding/{rule}/{at}", owner, _offered(owner, rule))


def _whole(name: str, owner: Any) -> _Estate:
    """A data set's estate, with every press offered on it."""

    return _Estate(name, owner, [*_offered(owner), *_record_presses(owner), *_command_presses()])


def _offered(owner: Any, rule: str = "") -> list[tuple[str, ActionLink | _Head]]:
    """Each press the findings ``owner`` is told of offer, those of ``rule`` alone where it is given."""

    return [
        (finding.rule, step.link)
        for finding in estate_findings(principal=web_principal(owner), rule=rule)
        for step in finding.steps
        if isinstance(step, OfferedPress)
    ]


def _table(title: str, header: tuple[str, ...], rows: list[tuple[str, ...]]) -> None:
    print(f"\n## {title} ({len(rows)})\n")
    print(" | ".join(header))
    print(" | ".join("---" for _ in header))
    for row in rows:
        print(" | ".join(each or "-" for each in row))


def _rules() -> None:
    raised = _raised_by()
    rows = []
    for rule in rules.finding_rules():
        remedy = rule.remedy
        capability = remedy.capability if isinstance(remedy, Runs) else ""
        rows.append(
            (
                rule.name,
                type(remedy).__name__,
                capability,
                _effect(capability),
                "finding_run" if isinstance(remedy, Plays) else raised.get(rule.name, ""),
            )
        )
    _table(
        "Finding rules, by remedy",
        ("rule", "remedy", "capability", "effect", "sequence"),
        sorted(rows, key=lambda row: (row[1], row[0])),
    )


def _sequences() -> None:
    rows: list[tuple[str, ...]] = [
        (spec.name, step.title, step.by, step.takes, _effect(step.takes))
        for spec in sequences.declared()
        for step in spec.steps
        if step.takes
    ]
    _table(
        "Sequence steps a press takes (StepSpec.takes)",
        ("sequence", "step", "by", "capability", "effect"),
        rows,
    )


def _presses(estates: Iterator[_Estate]) -> None:
    rows: dict[tuple[str, ...], list[str]] = {}
    uncovered: dict[tuple[str, ...], list[str]] = {}
    for estate in estates:
        pressed: dict[tuple[str, str, str], Left] = {}
        for rule, link in estate.offered:
            if not link.capability:
                continue
            if link.refusal:
                said, filed = f"drawn refused: {link.refusal}", ""
                left = None
            else:
                once = (link.capability, str(link.target), link.url)
                if once not in pressed:
                    pressed[once] = _press(link, estate.owner)
                left = pressed[once]
                said, filed = left.said, ", ".join(left.filed)
            row = (rule, link.capability, link.effect, link.method, said, filed)
            rows.setdefault(row, []).append(estate.name)
            if left and left.starts_work and not left.filed:
                uncovered.setdefault(row[:5], []).append(estate.name)
    _table(
        "Presses offered for a finding, in a record's head or on a playbook's command page, each pressed as its "
        "link submits it and rolled back",
        ("rule", "capability", "effect", "method", "pressing it", "filed under", "estates"),
        [(*row, _sets(names)) for row, names in sorted(rows.items())],
    )
    _table(
        "Presses that start work no sequence files",
        ("rule", "capability", "effect", "method", "pressing it", "estates"),
        [(*row, _sets(names)) for row, names in sorted(uncovered.items())],
    )


def _record_presses(owner: Any) -> Iterator[tuple[str, _Head]]:
    """Each press of a command a workflow's step takes (``StepSpec.takes``)
    that the page of a record a workflow is of draws in its head, by the
    record's kind, as ``owner`` opens that page."""

    taken = {step.takes for spec in sequences.declared() for step in spec.steps if step.takes}
    kinds = {spec.record for spec in sequences.declared() if spec.record}
    client = Client()
    client.force_login(owner)
    for record in ManagedResource.objects.filter(kind__in=kinds, enabled=True).order_by("key"):
        reached = {command_reach(name, record.key)[0]: name for name in taken}
        page = client.get(page_url(Kind.RESOURCE, record.key))
        for action in page.context["page"].actions if page.context else ():
            name = reached.get(getattr(action, "url", "").partition("?")[0])
            if name is not None:
                yield (
                    f"page of {record.kind}",
                    _Head(name, record.key, action.url, action.method.upper(), action.refusal, _effect(name)),
                )


def _command_presses() -> Iterator[tuple[str, _Head]]:
    """Each adopted playbook's own run, as its command's page offers it to a
    person with no workflow naming it."""

    for name in sorted(capability_name(each) for each in operation_registry()):
        if url := command_url(name):
            yield "command page", _Head(name, "", url, "GET", "", _effect(name))


def _sets(names: list[str]) -> str:
    unique = list(dict.fromkeys(names))
    return ", ".join(unique[:3]) + (f" and {len(unique) - 3} more" if len(unique) > 3 else "")


def _raised_by() -> dict[str, str]:
    """Each rule a workflow raises or speaks through, by the workflow's name."""

    found: dict[str, str] = {}
    for spec in sequences.declared():
        for finds in (spec.finds, *(step.finds for step in spec.steps)):
            name = finds if isinstance(finds, str) else getattr(finds, "rule", "")
            if name:
                found.setdefault(name, spec.name)
    return found


def _effect(capability: str) -> str:
    spec = capabilities.capability_spec(capability) if capability else None
    return str(spec.effect) if spec else ""


def _press(link: Any, owner: Any) -> Left:
    """What pressing ``link`` leaves, rolled back after: a post sent to its
    route as the browser sends it, signed in as ``owner``; a form's command
    run with what its link fills in, as the form submits it untouched."""

    told = _Told()
    logging.getLogger("severino").addHandler(told)
    try:
        with transaction.atomic():
            before, ways = _held(), _ways()
            refusal = _posted(link, owner) if link.method == "POST" else _submitted(link, owner)
            after = _held()
            operations = after.operations - before.operations
            moved = {key for key, generation in after.generations.items() if before.generations.get(key) != generation}
            left = Left(
                len(operations),
                after.pending - before.pending,
                len(moved),
                len(after.reads - before.reads),
                _filed(operations, ways),
                # What a refusal keeps from its answer, in the log only: its cause, said here.
                " ".join((refusal, *told.said)) if refusal else "",
            )
            transaction.set_rollback(True)
    except Exception as exc:  # noqa: BLE001 - a press that raises is reported as its error, and the census goes on
        return Left(0, 0, 0, 0, (), f"{type(exc).__name__}: {exc}")
    finally:
        logging.getLogger("severino").removeHandler(told)
    return left


def _posted(link: Any, owner: Any, sent: dict[str, Any] | None = None) -> str:
    """Post to the press's route as its button does, or its form as it opens
    holding (``sent``); why it was refused, or ""."""

    client = Client()
    client.force_login(owner)
    # The shared form a button posts through sends its confirmation and what the button names.
    fields = {**link.sends, CONFIRMATION: "on"} if sent is None else sent
    response = client.post(link.url, {**fields, RETRY_KEY_FIELD: uuid.uuid4().hex})
    refused = [str(each) for each in get_messages(response.wsgi_request) if each.level >= messages.WARNING]
    if response.status_code >= 400:
        form = response.context.get("form") if response.context else None
        refused[:0] = [f"answered {response.status_code}", *(_errors(form) if form is not None else ())]
    return " ".join(refused)


def _submitted(link: Any, owner: Any) -> str:
    """Open a form press's page as its link does and submit its form as it
    opens holding, its confirmation ticked; why it was refused, or ""."""

    client = Client()
    client.force_login(owner)
    page = client.get(link.url)
    if page.status_code >= 400 or not page.context or (form := page.context.get("form")) is None:
        return f"opened {page.status_code}"
    sent: dict[str, Any] = {}
    for field in form:
        value = field.value()
        if field.name == getattr(form, "switch", None):
            # A switch's page offers the state it is not in.
            sent[field.html_name] = "false" if value else "true"
            continue
        if value is True or (isinstance(field.field, forms.BooleanField) and field.field.required):
            sent[field.html_name] = "on"
        elif value not in (None, False, "", []):
            sent[field.html_name] = value
        elif field.field.required and (choices := [key for key, _ in getattr(field.field, "choices", ()) if key]):
            # A choice nothing chose (the machines a run reaches): the first, as a person would pick one.
            sent[field.html_name] = [choices[0]] if isinstance(field.field, forms.MultipleChoiceField) else choices[0]
    return _posted(link, owner, sent)


def _errors(form: Any) -> list[str]:
    return [f"{name}: {' '.join(errors)}" for name, errors in form.errors.items()]


@dataclass(frozen=True, slots=True)
class _Rows:
    operations: frozenset[Any]
    pending: int
    generations: dict[str, int]
    reads: frozenset[tuple[Any, ...]]


def _held() -> _Rows:
    """The operations, the held requests waiting, the generation of each declaration the controller converges and
    each read asked, now."""

    return _Rows(
        frozenset(OperationRequest.objects.values_list("pk", flat=True)),
        ApprovalRequest.objects.filter(state=ApprovalRequest.State.PENDING).count(),
        {
            key: generation
            for key, kind, generation in ManagedResource.objects.values_list("key", "kind", "generation")
            if kind_converges(kind)
        },
        frozenset((row.kind, row.subject, row.asked_at) for row in reading_due.asked()),
    )


def _filed(operations: frozenset[Any], before: dict[str, tuple[Any, ...]]) -> tuple[str, ...]:
    """The workflows the work a press left is a step of: each its operations
    is of, and each whose ways it moved, a step reading
    the work it asked (a read, a declaration's change)."""

    flows = (
        OperationRequest.objects.filter(pk__in=operations)
        .exclude(instance=None)
        .values_list("instance__workflow", flat=True)
    )
    after = _ways()
    moved = {name.partition(":")[0] for name in after.keys() | before.keys() if after.get(name) != before.get(name)}
    return tuple(sorted({*flows, *(f"{name} (its way)" for name in moved)}))


def _ways() -> dict[str, tuple[Any, ...]]:
    """How each step of every instance of every workflow stands now, and since when, by the
    instance's name: a read asked again stands as it did, from a later moment."""

    with projection_scope():
        return {
            f"{spec.name}:{key}": tuple(
                (step.title, step.standing.state, step.standing.since, step.standing.ended)
                for step in spec.of(subject, key).steps
            )
            for spec in sequences.declared()
            for key, subject in spec.now(instances.composer()).items()
        }


class _Told(logging.Handler):
    """The causes a refusal logs and keeps from its answer."""

    def __init__(self) -> None:
        super().__init__(logging.WARNING)
        self.said: list[str] = []

    @override
    def emit(self, record: logging.LogRecord) -> None:
        cause = record.exc_info[1] if record.exc_info else None
        self.said.append(f"({type(cause).__name__}: {cause})" if cause else f"({record.getMessage()})")
