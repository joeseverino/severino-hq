"""A command that names what its record must meet, walked through the four places a call passes.

Each such command has a ``CommandExample`` kept with the tests: a record it
runs on, and what breaks each thing it needs of one. ``walked`` holds every
door to one answer, so a new need is proven by the example that breaks it.
"""

from collections import defaultdict
from collections.abc import Callable, Iterable, Mapping
from contextlib import AbstractContextManager, nullcontext
from dataclasses import dataclass, field
from typing import Any
from uuid import uuid4

from django.test import TestCase

from hq.domains.control_plane.models import ApprovalRequest, ApprovalState, CapabilityRule, OperationRequest
from hq.domains.control_plane.providers import PROVIDERS
from hq.platform.core.testing import operator, thrown_away

from .approvals import APPROVE, is_held, offers
from .capabilities import Ran, capability_registry, enveloped, refusal, run_capability
from .held_answer import stands
from .integration_specs import CapabilitySpec
from .record_errors import Refused
from .refusal_codes import Code
from .security import Principal, agent_subject, mcp_principal, web_principal
from .work_runs import CANCEL

# The break of an empty change: the record already says what the call would.
ALREADY = "already"
# The break of a command its own fields address: HQ holds no such record.
MISSING = "missing"

type Broke = Callable[[], object]
# What a call names: its target, blank for none, else the fields that address it.
type Named = str | int | Mapping[str, Any]


@dataclass(frozen=True, slots=True, kw_only=True)
class CommandExample:
    """One call of ``command`` on a record that keeps everything it needs."""

    command: str
    # Store the record, and name it as the call does; blank for a new one.
    kept: Callable[[], Named]
    payload: Mapping[str, Any] = field(default_factory=dict)
    # What leaves each check unmet or unread, by its id: a change to what is
    # stored, or a context it is so within.
    breaks: Mapping[str, Broke]
    # What it is refused on whatever is stored, beside the record it runs on.
    never: tuple[Named, ...] = ()
    # The breaks a press cannot show, since they rest on what its form sends.
    sent: frozenset[str] = frozenset()
    # Who runs it, where no call of it waits for a person: a person's own
    # decision, or an agent's on what it asked for.
    alone: Callable[[], Principal] | None = None


def walked(case: TestCase, examples: Iterable[CommandExample], *, under: str = "") -> None:
    """Hold each command whose name starts ``under`` a prefix to what it
    declares: each thing one needs, each change one works out and each record
    one is addressed by is shown by an example, and each example is answered
    alike at every door."""

    examples = tuple(examples)
    specs = tuple(spec for spec in capability_registry() if spec.name.startswith(under))
    case.assertEqual(_unshown(specs, examples), {})
    for example in examples:
        _walked(case, example)


def _unshown(specs: Iterable[CapabilitySpec], examples: Iterable[CommandExample]) -> dict[str, list[str]]:
    """What no example shows, by the commands that declare it. One example
    shows it for all of them: a need by its id, a change and an address by
    being the same one."""

    breaks = {example.command: example.breaks for example in examples}
    broken = {check for each in breaks.values() for check in each}
    owed: dict[tuple[Any, bool], list[str]] = defaultdict(list)
    for spec in specs:
        shown = breaks.get(spec.name)
        for need in spec.needs:
            owed[need.id, need.id in broken].append(spec.name)
        if spec.change is not None:
            owed[_worked_out_by(spec.change), shown is not None].append(spec.name)
        if spec.addressed is not None and spec.addressed.missing:
            owed[spec.addressed, MISSING in (shown or ())].append(spec.name)
    return {str(what): names for (what, shown), names in owed.items() if not shown and (what, True) not in owed}


def _worked_out_by(change: Any) -> Any:
    change = getattr(change, "of", change)
    return getattr(change, "func", change)


def _walked(case: TestCase, example: CommandExample) -> None:
    """Hold ``example``'s command to what it declares: a kept record is held,
    approved and run, a retry answers as it ran, and one that breaks a check is refused in one sentence
    where its press is drawn, before it is held, at Approve and as it runs."""

    with case.subTest(example.command, kept=True), thrown_away():
        asker, decider = _people(example)
        target = example.kept()
        case.assertIsNone(refusal(example.command, target))
        if asker is not None:
            _approved(case, _held(case, example, asker, target), decider)
    with case.subTest(example.command, retried=True), thrown_away():
        _, decider = _people(example)
        target, key = example.kept(), str(uuid4())
        ran = _asked(example, decider, target, key)
        case.assertIsInstance(ran, Ran, ran)
        # It ran, so what it needs may no longer hold: its answer is the first one.
        case.assertEqual(enveloped(_asked(example, decider, target, key)), enveloped(ran))
        # Cancelled before a worker took it, the work leaves nothing in the way of the next press.
        if cancelled := _cancelled(case, decider):
            again = _asked(example, decider, target)
            case.assertIsInstance(again, Ran, f"{cancelled} was cancelled, and asked again is refused: {again}")
    for check, broke in example.breaks.items():
        with case.subTest(example.command, broken=check), thrown_away():
            _refused_at_each_door(case, example, check, broke)
    for target in example.never:
        with case.subTest(example.command, never=target), thrown_away():
            _, decider = _people(example)
            example.kept()
            drawn = refusal(example.command, target)
            case.assertEqual(
                drawn and drawn.said,
                _why(case, _asked(example, decider, target), Code.PRECONDITION),
                "as its press is drawn",
            )


def _cancelled(case: TestCase, decider: Principal) -> list[OperationRequest]:
    """The work that waits on a record made only for it, each cancelled as its page does."""

    made = [kind for kind, provider in PROVIDERS.items() if provider.ends_with]
    waiting = list(OperationRequest.objects.filter(state=OperationRequest.State.QUEUED, resource__kind__in=made))
    for each in waiting:
        answer = run_capability(CANCEL, {"operation_id": str(each.pk)}, principal=decider, idempotency_key=str(uuid4()))
        case.assertIsInstance(answer, Ran, answer)
    return waiting


def _refused_at_each_door(case: TestCase, example: CommandExample, check: str, broke: Broke) -> None:
    asker, decider = _people(example)
    target = example.kept()
    held = _held(case, example, asker, target) if asker is not None else None
    broken = broke()
    with broken if isinstance(broken, AbstractContextManager) else nullcontext():
        at_the_run = _asked(example, decider, target)
        code = Code.NOT_FOUND if check == MISSING else Code.PRECONDITION
        said = _why(case, at_the_run, code)
        if check not in example.sent:
            drawn = refusal(example.command, target)
            case.assertEqual(drawn and drawn.said, said, "as its press is drawn")
        if asker is not None and held is not None:
            # What broke it may be a request of its own: a preview turned down is one.
            asked = ApprovalRequest.objects.filter(capability=example.command)
            before = asked.count()
            case.assertEqual(_why(case, _asked(example, asker, target), code), said, "before it is held")
            case.assertEqual(asked.count(), before, "a call that could not run was held")
            offered = {action.label: action.refusal for action in offers(decider, (held,))[held.pk].actions}
            if stands(held) is ApprovalState.PENDING:
                case.assertIn(said, offered.values(), "as Approve is drawn")
                case.assertEqual(_why(case, _approve(held, decider), code), said, "at Approve")
            else:
                # What broke ended the workflow it asked in, so nobody decides it.
                case.assertEqual(offered, {}, "a request nothing waits on is offered")
                case.assertIsInstance(_approve(held, decider), Refused)
            held.refresh_from_db()
            case.assertEqual(held.state, ApprovalRequest.State.PENDING)

        nobody = Principal("example-nobody", "web", frozenset())
        _why(case, _asked(example, nobody, target), Code.FORBIDDEN)


def _people(example: CommandExample) -> tuple[Principal | None, Principal]:
    """An agent whose every call of the command waits, and the operator who
    decides it; no agent where who runs it runs it ``alone``."""

    if example.alone is not None:
        return None, example.alone()
    asker = mcp_principal()
    CapabilityRule.objects.create(
        subject=agent_subject(asker), capability=example.command, rule=CapabilityRule.Rule.APPROVE
    )
    return asker, web_principal(operator())


def _asked(example: CommandExample, principal: Principal, target: Named, key: str = "") -> Ran | Refused:
    fields, named = (target, None) if isinstance(target, Mapping) else ({}, target)
    return run_capability(
        example.command,
        {**example.payload, **fields},
        principal=principal,
        target=None if named == "" else named,
        idempotency_key=key or str(uuid4()),
    )


def _held(case: TestCase, example: CommandExample, asker: Principal, target: Named) -> ApprovalRequest:
    answer = _asked(example, asker, target)
    case.assertTrue(isinstance(answer, Ran) and is_held(answer.answer), answer)
    return ApprovalRequest.objects.get(capability=example.command)


def _approve(held: ApprovalRequest, decider: Principal) -> Ran | Refused:
    return run_capability(APPROVE, {"approval_id": str(held.pk)}, principal=decider, idempotency_key=str(uuid4()))


def _approved(case: TestCase, held: ApprovalRequest, decider: Principal) -> None:
    answer = _approve(held, decider)
    case.assertIsInstance(answer, Ran, answer)
    held.refresh_from_db()
    case.assertEqual(held.state, ApprovalRequest.State.APPROVED, held.decision_note)


def _why(case: TestCase, answer: Ran | Refused, code: Code) -> str:
    if not isinstance(answer, Refused):
        raise case.failureException(f"nothing refused it: {answer}")
    case.assertEqual(answer.code, code, answer)
    return answer.said
