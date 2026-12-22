"""Every press HQ offers for a finding, each a record's page draws in its
head of a command a workflow's step takes, and each adopted playbook's own
run from its command's page, what pressing it leaves behind, and which workflow files that work: on the stress estate, the data
sets named, or on a copy of a real database (``--path``), which it never
writes to.

    python manage.py press_census [<seed>...] [--every-seed] [--path <database>] [--user <name>]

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
from collections import Counter
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any, ClassVar, override

from django import forms
from django.contrib import messages
from django.contrib.messages import get_messages
from django.core.management import call_command
from django.core.management.base import BaseCommand
from django.db import transaction
from django.test import Client
from django.test.utils import setup_databases, setup_test_environment, teardown_databases

from hq.domains.control_plane.models import (
    ApprovalRequest,
    ManagedResource,
    OperationRequest,
    ReadRequest,
)
from hq.platform.application import capabilities, instances, sequences
from hq.platform.application.automation_runs import capability_name, operation_registry
from hq.platform.application.command_routes import command_reach, command_url
from hq.platform.application.entity_links import page_url
from hq.platform.application.findings import rules
from hq.platform.application.findings.derived import estate_findings
from hq.platform.application.findings.steps import OfferedPress, Plays, Runs
from hq.platform.application.projection import projection_scope
from hq.platform.application.references import Kind
from hq.platform.application.security import web_principal
from hq.platform.application.web_writes import RETRY_KEY_FIELD
from hq.platform.application.workflow_contracts import ActionLink
from hq.platform.core import seeds
from hq.platform.core.database_copy import on_a_copy
from hq.platform.core.example_estate import doors
from hq.platform.core.management.commands.findings_profile import _user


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


class Command(BaseCommand):
    help = "Every press offered for a finding, what pressing it leaves, and which workflow files that work."
    requires_system_checks: ClassVar[list[str]] = []

    @override
    def add_arguments(self, parser):
        parser.add_argument("seeds", nargs="*", help="Data sets to press on, by name (seeds.SEEDS); busy without")
        parser.add_argument("--every-seed", action="store_true", help="Press on every data set HQ has")
        parser.add_argument("--path", help="A database file to copy and press on, in place of the data sets")
        parser.add_argument(
            "--user", help="Whose presses on --path, by username; the operator who signed in last without"
        )

    @override
    def handle(self, *args, **options):
        # A page answered here carries the context it drew, which a form press is read from.
        setup_test_environment()
        self._rules()
        self._sequences()
        self._presses(self._estates(options))

    def _estates(self, options: dict[str, Any]) -> Iterator[tuple[str, Any]]:
        if options["path"]:
            with on_a_copy(Path(options["path"])):
                call_command("migrate", verbosity=0)
                yield Path(options["path"]).name, _user(options["user"])
            return
        names = list(seeds.SEEDS) if options["every_seed"] else options["seeds"] or ["busy"]
        databases = setup_databases(verbosity=0, interactive=False)
        try:
            # The shell's door with nobody bound, as the seed walk's tests hold it:
            # each set binds who made each of its writes, and each press its own request.
            with doors.seeding("press_census"):
                yield from seeds.each_built(names)
        finally:
            teardown_databases(databases, verbosity=0)

    def _table(self, title: str, header: tuple[str, ...], rows: list[tuple[str, ...]]) -> None:
        self.stdout.write(f"\n## {title} ({len(rows)})\n")
        self.stdout.write(" | ".join(header))
        self.stdout.write(" | ".join("---" for _ in header))
        for row in rows:
            self.stdout.write(" | ".join(each or "-" for each in row))

    def _rules(self) -> None:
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
        self._table(
            "Finding rules, by remedy",
            ("rule", "remedy", "capability", "effect", "sequence"),
            sorted(rows, key=lambda row: (row[1], row[0])),
        )

    def _sequences(self) -> None:
        rows = [
            (spec.name, step.title, step.by, step.takes, _effect(step.takes))
            for spec in sequences.declared()
            for step in spec.steps
            if step.takes
        ]
        self._table(
            "Sequence steps a press takes (StepSpec.takes)",
            ("sequence", "step", "by", "capability", "effect"),
            rows,
        )

    def _presses(self, estates: Iterator[tuple[str, Any]]) -> None:
        raised: set[str] = set()
        rows: dict[tuple[str, ...], list[str]] = {}
        uncovered: dict[tuple[str, ...], list[str]] = {}
        for name, owner in estates:
            found = estate_findings(principal=web_principal(owner))
            tally = Counter(finding.rule for finding in found)
            self.stdout.write(f"{name}: {len(found)} findings, {len(tally)} rules")
            pressed: dict[tuple[str, str, str], Left] = {}
            raised.update(tally)
            drawn: list[tuple[str, ActionLink | _Head]] = [
                (finding.rule, link)
                for finding in found
                for link in (step.link for step in finding.steps if isinstance(step, OfferedPress))
            ]
            drawn.extend(_record_presses(owner))
            drawn.extend(_command_presses())
            for rule, link in drawn:
                if not link.capability:
                    continue
                if link.refusal:
                    row = (
                        rule,
                        link.capability,
                        link.effect,
                        link.method,
                        f"drawn refused: {link.refusal}",
                        "",
                    )
                    rows.setdefault(row, []).append(name)
                    continue
                once = (link.capability, str(link.target), link.url)
                if once not in pressed:
                    pressed[once] = _press(link, owner)
                left = pressed[once]
                row = (rule, link.capability, link.effect, link.method, left.said, ", ".join(left.filed))
                rows.setdefault(row, []).append(name)
                if left.starts_work and not left.filed:
                    uncovered.setdefault(row[:5], []).append(name)
        self._table(
            "Presses offered for a finding, in a record's head or on a playbook's command page, each pressed as its "
            "link submits it and rolled back",
            ("rule", "capability", "effect", "method", "pressing it", "filed under", "data sets"),
            [(*row, _sets(names)) for row, names in sorted(rows.items())],
        )
        self._table(
            "Rules whose remedy runs a command that no data set here raised",
            ("rule", "remedy", "capability", "effect"),
            [
                (
                    rule.name,
                    type(rule.remedy).__name__,
                    getattr(rule.remedy, "capability", ""),
                    _effect(getattr(rule.remedy, "capability", "")),
                )
                for rule in rules.finding_rules()
                if isinstance(rule.remedy, Runs | Plays) and rule.name not in raised
            ],
        )
        self._table(
            "Presses that start work no sequence files",
            ("rule", "capability", "effect", "method", "pressing it", "data sets"),
            [(*row, _sets(names)) for row, names in sorted(uncovered.items())],
        )


@dataclass(frozen=True, slots=True)
class _Head:
    """A press a record's page draws in its head, as the census presses it."""

    capability: str
    target: str
    url: str
    method: str
    refusal: str
    effect: str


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
    response = client.post(link.url, {**(sent or {}), RETRY_KEY_FIELD: uuid.uuid4().hex})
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
    reads: frozenset[tuple[Any, Any]]


def _held() -> _Rows:
    """The operations, the held requests waiting, each declaration's generation and each read asked, now."""

    return _Rows(
        frozenset(OperationRequest.objects.values_list("pk", flat=True)),
        ApprovalRequest.objects.filter(state=ApprovalRequest.State.PENDING).count(),
        dict(ManagedResource.objects.values_list("key", "generation")),
        frozenset(ReadRequest.objects.values_list("pk", "requested_at")),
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
    """How each step of every instance of every workflow stands now, by the instance's name."""

    with projection_scope():
        return {
            f"{spec.name}:{key}": tuple((step.title, step.standing.state) for step in spec.of(subject, key).steps)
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
