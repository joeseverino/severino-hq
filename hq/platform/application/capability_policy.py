"""Whether a credential's call runs, waits for approval, or is refused (docs/Security.md#what-hq-enforces).

An agent's destructive call waits for a person by default, since a caller that
may have read untrusted text most deserves a second look. Operators are never
subject to policy.
"""

from dataclasses import dataclass
from typing import Annotated, Literal, TypedDict

from django.db import transaction

from hq.domains.control_plane.models import CapabilityRule
from hq.platform.core.models import AgentIdentity
lazy from hq.domains.control_plane.providers import PROVIDERS
lazy from hq.platform.core.audit import say_on_delete, say_on_save

from .approval_subjects import no_rule_allows
from .approvals import is_destructive
from .command_fields import Describe
from .contracts import Effect
from .default_hold import held_by_default, may_be_held_by_default, needs_approval
from .doors import interface_label
from .labels import Listed, dotted, field_label, lower_first
from .pieces import Partial
from .projection import read_once
from .security import (
    AGENT_SURFACES,
    NEEDS_A_PERSON,
    PolicyDenied,
    Principal,
    agent_subject,
    could_hold,
    is_agent,
    is_interactive,
    person,
    subject_of,
)
from .tone import Tone
lazy from . import capabilities, tables
lazy from .agent_access import agent_label, client_names
lazy from .agent_registry import identities, identity_of
lazy from .entity_links import kind_label
lazy from .integrations import held_graph
lazy from .ui import counted

Rule = CapabilityRule.Rule


@dataclass(frozen=True, slots=True)
class Decision:
    rule: str
    source: str
    default: str

    @property
    def overrides_a_hold(self) -> bool:
        return self.rule == Rule.ALLOW and self.default == Rule.APPROVE


def default_rule(spec, command, target, *, principal: Principal) -> str:
    return Rule.APPROVE if held_by_default(spec, command, target, principal=principal) else Rule.ALLOW


def permit(spec, principal: Principal) -> None:
    """Refuse a principal who may not run ``spec`` whatever it sends: its
    authority, or the operator's rule that keeps an agent off it."""

    spec.authorize(principal)
    if is_agent(principal.interface) and _own_rule(spec, principal) == Rule.DENY:
        raise PolicyDenied.naming(f"{spec.name} is refused by {principal.actor} policy.")


def _own_rule(spec, principal: Principal) -> str | None:
    return (
        CapabilityRule.objects.filter(capability=spec.name, subject=agent_subject(principal))
        .values_list("rule", flat=True)
        .first()
    )


def decide(spec, principal: Principal, command, target) -> Decision:
    """At most one query. ``command`` is the validated command, which is what
    runs, or None for a press not filled in yet, held wherever some call of it is."""

    default = default_rule(spec, command, target, principal=principal)
    if is_interactive(principal):
        return Decision(Rule.ALLOW, "operator", default)
    if not is_agent(principal.interface):
        return Decision(default, "default", default)
    wider = spec.waits
    if is_destructive(spec, command) or wider is not None:
        default = Rule.APPROVE

    # The agent's own rule beats the default outright: it is how one agent is
    # allowed what the rest still wait for, and how one is kept off what its
    # grant carries. Only a call wider than any standing consent waits past it.
    # A press is asked of every row a page draws, so the rules are read once for them all.
    rule = (
        read_once("policy.rules", rules).get((agent_subject(principal), spec.name))
        if command is None
        else _own_rule(spec, principal)
    )
    if rule == Rule.ALLOW and wider is not None and (command is None or wider(command)):
        return Decision(Rule.APPROVE, "default", default)
    if rule is None:
        return Decision(default, "default", default)
    return Decision(rule, f"{principal.actor} policy", default)


def standing(spec, principal: Principal, target: str | None) -> str | None:
    """What a press of ``spec`` on ``target`` meets when ``principal`` makes
    it, before its form is filled: ``decide``'s rule, or None where they may not run it."""

    rule = decide(spec, principal, None, target).rule if spec.permitted_to(principal) else Rule.DENY
    return None if rule == Rule.DENY else rule


def rules() -> dict[tuple[str, str], str]:
    return {(row.subject, row.capability): row.rule for row in CapabilityRule.objects.all()}


def narrowed() -> frozenset[str]:
    """Every agent a rule holds to less than the default, by its subject."""

    return frozenset(
        CapabilityRule.objects.filter(rule__in=(Rule.APPROVE, Rule.DENY)).values_list("subject", flat=True)
    )


# How much each rule lets an agent do, least first; None is the default.
_WIDTHS = (Rule.DENY, Rule.APPROVE, None, Rule.ALLOW)


def widens(command: PolicyCommand, _current: None) -> bool:
    """Whether any cell of ``command`` lets its agent do more than its rule does now."""

    held = rules()
    return any(
        _WIDTHS.index(cell.rule or None) > _WIDTHS.index(held.get((cell.subject, cell.capability)))
        for cell in command.rules
        if (cell.rule or None) in _WIDTHS
    )


def set_rule(*, subject: str, spec, rule: str | None) -> bool:
    """Set an agent's rule, or clear it with None. Returns whether anything changed.

    Refuses approval on a read, allowing a call that always waits for a
    person, and an agent rule for a capability its grant does not carry or its
    sign-in could never use. Who may set one at all is
    ``GOVERN_AGENTS``'s, which ``Principal.require`` holds to a person. The rule
    and its audit row commit together.
    """

    if rule is not None and rule not in Rule.values:
        raise ValueError(f"{rule!r} is not a rule.")
    if not agents_may_hold(spec):
        raise ValueError(f"You can only {spec.title.lower()} in the browser, so no agent has a rule for it.")
    if rule == Rule.APPROVE and not spec.effect.changes:
        raise ValueError(f"{spec.title} only reads. It can be allowed or blocked, not held for approval.")
    if rule == Rule.ALLOW and no_rule_allows(spec):
        raise ValueError(f"{spec.title} always waits for approval when an agent asks, so no agent can be allowed it.")
    if rule is not None:
        identity = identity_of(subject).first()
        if identity is None:
            raise ValueError(f"No agent named {subject} has connected yet.")
        if not _held_by_grant(spec, identity.granted):
            raise ValueError(f"The sign-in service does not allow {subject} to use {spec.title}.")
        if not _usable_by(spec, identity):
            raise ValueError(
                f"{subject} signs in as itself, and {spec.title} needs an agent signed in through a person."
            )

    with transaction.atomic():
        existing = CapabilityRule.objects.select_for_update().filter(subject=subject, capability=spec.name).first()
        before = existing.rule if existing else None
        if before == rule:
            return False
        said = f"From {_name(before)} to {_name(rule)}"
        if rule is None:
            if existing is not None:
                say_on_delete(existing, said)
                existing.delete()
        else:
            row = existing or CapabilityRule(subject=subject, capability=spec.name)
            row.rule = rule
            say_on_save(row, said)
            row.save()
    return True


def agents_may_hold(spec) -> bool:
    """Whether a token on some agent surface could ever be granted ``spec``."""

    return any(could_hold(surface, spec.required_capabilities) for surface in AGENT_SURFACES)


def _held_by_grant(spec, granted) -> bool:
    """Whether ``granted`` carries every capability ``spec`` requires.

    Asked of a grant alone, since whether its agent has a person behind it is
    ``_usable_by``'s question.
    """

    return all(capability in frozenset(granted) for capability in spec.required_capabilities)


def _usable_by(spec, identity: AgentIdentity) -> bool:
    """Whether ``identity``'s sign-in could ever run ``spec``: one that keeps
    something of a person's (``NEEDS_A_PERSON``) needs a person behind it."""

    return identity.person_id is not None or NEEDS_A_PERSON.isdisjoint(spec.required_capabilities)


def _name(rule: str | None) -> str:
    return "Default" if rule is None else Rule(rule).label


# Form field names are produced and parsed only here.
_FIELD_SEPARATOR = "|"


def field_name(subject: str, capability: str) -> str:
    return _FIELD_SEPARATOR.join(("rule", subject, capability))


def _parse_field(name: str) -> tuple[str, str] | None:
    parts = name.split(_FIELD_SEPARATOR)
    if len(parts) != 3 or parts[0] != "rule":
        return None
    return parts[1], parts[2]


def submitted_rules(post) -> list[dict[str, str]]:
    """The policy form's cells as ``SET_POLICY``'s ``rules``: every field the form names, by what it names."""

    found = []
    for name, value in post.items():
        parsed = _parse_field(name)
        if parsed is not None:
            subject, capability = parsed
            found.append({"subject": subject, "capability": capability, "rule": value})
    return found


@dataclass(frozen=True, slots=True)
class Column:
    """One agent's column."""

    subject: str
    label: str
    detail: str
    identity: AgentIdentity


@dataclass(frozen=True, slots=True)
class PolicyCell:
    field: str
    column: str
    rule: str | None
    options: tuple[tuple[str, str], ...]
    unavailable: str = ""
    # What a reader hears the setting named: its action, group and agent.
    label: str = ""

    @property
    def tone(self) -> str:
        return Rule(self.rule).tone if self.rule else Tone.NEUTRAL

    @property
    def words(self) -> str:
        """The chosen option's words, for a reader who may not change it."""

        return dict(self.options).get(self.rule or "", "")


@dataclass(frozen=True, slots=True)
class Row:
    name: str
    label: str
    effect: Effect
    default: str
    cells: tuple[PolicyCell, ...]
    # The types whose changes its default holds, which its open line lists.
    held_types: tuple[str, ...] = ()

    @property
    def effect_label(self) -> str:
        """What the command does, beside its name: a read changes nothing and says nothing."""

        return self.effect.label if self.effect.changes else ""

    @property
    def overrides(self) -> tuple[PolicyCell, ...]:
        return tuple(cell for cell in self.cells if cell.rule)


@dataclass(frozen=True, slots=True)
class Group:
    label: str
    rows: tuple[Row, ...]


def split_by_default(groups: tuple[Group, ...]) -> tuple[tuple[Group, ...], tuple[Group, ...]]:
    """``(changed, at_default)``: the groups with only the rows where some rule
    differs from the default, then with only the rest. A group with no row on
    a side is left out of it, and every row is on exactly one side."""

    def kept(*, changed: bool) -> tuple[Group, ...]:
        rows = (
            Group(group.label, tuple(row for row in group.rows if bool(row.overrides) is changed)) for group in groups
        )
        return tuple(group for group in rows if group.rows)

    return kept(changed=True), kept(changed=False)


def table(label: str, columns: tuple[Column, ...], groups: tuple[Group, ...], *, settable: bool) -> tables.DataTable:
    """The rules as one table, a group per resource, headed once since the
    columns are the same for every resource. A column per agent, so a rule is
    read and changed where it sits. Each setting is a select where
    ``settable``, else its words."""

    def action(row: Row) -> tables.Cell:
        does = tables.Cell.toned(row.effect_label, row.effect.tone)
        return tables.Cell(row.label, parts=Listed(does if row.effect_label else None, join="spaced"))

    def default(row: Row) -> tables.Cell:
        held = tuple(tables.Cell(name) for name in row.held_types)
        return tables.Cell(row.default, muted=True, below=(tables.Below("Types", held),) if held else ())

    def setting(cell: PolicyCell) -> tables.Cell:
        context = {"cell": cell, "rules_settable": settable}
        return tables.Cell(
            piece=tables.Piece(
                Partial.POLICY_SETTING,
                context,
                words=cell.unavailable or cell.words,
                field=settable and not cell.unavailable,
            )
        )

    heads = (
        tables.Field("Action"),
        tables.Field("Default", css="key-col"),
        *(tables.Field(each.label, kind="control", title=each.detail) for each in columns),
    )
    rows = (
        tables.Group(
            group.label,
            tuple(tables.Row((action(row), default(row), *map(setting, row.cells))) for row in group.rows),
        )
        for group in groups
    )
    return tables.DataTable(label, heads, groups=tuple(rows))


def columns() -> tuple[Column, ...]:
    names = client_names()
    return tuple(
        Column(
            subject_of(identity.client_id, identity.person_key),
            # As its row on the Agents page reads: one client two people signed
            # in is two columns, each named for its person.
            agent_label(identity, names),
            str(dotted(*(interface_label(interface) for interface in identity.interfaces))),
            identity,
        )
        for identity in identities().values()
    )


def matrix() -> tuple[tuple[Column, ...], tuple[Group, ...]]:
    """Every capability against every column, grouped by what it acts on."""

    cols = columns()
    grants = {column.subject: column.identity.granted for column in cols}
    current = rules()
    grouped: dict[str, list] = {}
    for spec in capabilities.capability_registry():
        if agents_may_hold(spec):
            grouped.setdefault(_subject_label(_subject(spec)), []).append(spec)
    groups = []
    for label in sorted(grouped):
        specs = sorted(grouped[label], key=lambda spec: (spec.effect.rank, spec.name))
        rows = tuple(
            Row(
                spec.name,
                # The command's own title, whole: a title cut down to fit its
                # group stops saying what the command does.
                spec.title,
                spec.effect,
                default,
                tuple(_cell(spec, column, current, grants, label) for column in cols),
                held_types,
            )
            for spec in specs
            for default, held_types in (_default(spec),)
        )
        groups.append(Group(label, rows))
    return cols, tuple(groups)


def _subject(spec) -> str:
    return spec.subject_resource or spec.name.split(".", 1)[0]


def _subject_label(subject: str) -> str:
    """What a group of commands acts on, by the name its own page has."""

    resource = held_graph().resources.get(subject)
    if resource is not None:
        return resource.label
    return field_label(subject)


def _default(spec) -> tuple[str, tuple[str, ...]]:
    """What happens with no rule set, and the types it holds: a destructive
    call, one that waits for a person, or one whose every type needs approval
    always asks, and any other asks for the types that do, counted on its line and listed on
    its open line."""

    if spec.effect is Effect.DESTRUCTIVE or spec.waits is not None:
        return Rule.APPROVE.label, ()
    if may_be_held_by_default(spec):
        written = spec.writes or PROVIDERS
        names = tuple(
            sorted(lower_first(kind_label(kind)) for kind in written if needs_approval(PROVIDERS[kind], spec))
        )
        if len(names) == len(written):
            return Rule.APPROVE.label, ()
        if not names:
            return f"{Rule.APPROVE.label} for types that need approval", ()
        if len(names) == 1:
            return f"{Rule.APPROVE.label} for {names[0]}", ()
        return f"{Rule.APPROVE.label} for {counted(len(names), 'type')}", names
    return Rule.ALLOW.label, ()


def _cell(spec, column: Column, current, grants, group: str) -> PolicyCell:
    field = field_name(column.subject, spec.name)
    if not _held_by_grant(spec, grants[column.subject]):
        return PolicyCell(field, column.label, None, (), "Not granted")
    if not _usable_by(spec, column.identity):
        return PolicyCell(field, column.label, None, (), "Person sign-in only")
    options = [("", "Default")]
    if not no_rule_allows(spec):
        options.append((Rule.ALLOW, Rule.ALLOW.label))
    if spec.effect.changes:
        options.append((Rule.APPROVE, Rule.APPROVE.label))
    options.append((Rule.DENY, Rule.DENY.label))
    return PolicyCell(
        field,
        column.label,
        current.get((column.subject, spec.name)),
        tuple(options),
        label=f"{spec.title}, {group}, for {column.label}",
    )


SET_POLICY = "agent.policy.set"


@dataclass(frozen=True, slots=True)
class RuleCell:
    """One cell of the policy: the rule for one capability and one agent; empty for the default."""

    subject: str
    capability: str
    rule: str = ""


@dataclass(frozen=True, slots=True)
class PolicyCommand:
    """The cells a person submitted; those already as they hold change nothing."""

    rules: Annotated[tuple[RuleCell, ...], Describe(api="The policy cells to set, each one rule.")]


class PolicyApplied(TypedDict):
    """What applying the rules changed, and why any rule was left as it was."""

    ok: Literal[True]
    changed: Annotated[int, Describe("How many rules changed.")]
    problems: Annotated[
        list[str], Describe("Why each rule that did not change was refused, a sentence each; empty when none was.")
    ]
    message: Annotated[
        str, Describe("What the call did, in a sentence; empty when it changed nothing and refused some.")
    ]


def apply_changes(command: PolicyCommand, *, principal: Principal) -> PolicyApplied:
    """Apply the cells that differ from what holds, each on its own.

    ``changed`` counts what moved; ``problems`` says why each refused cell was
    left as it was, so one refusal does not undo the rest.
    """

    person(principal)
    current = rules()
    changed, problems = 0, []
    for cell in command.rules:
        spec = capabilities.capability_spec(cell.capability)
        if spec is None:
            problems.append(f"{cell.capability} is no longer something HQ can do.")
            continue
        wanted = cell.rule or None
        if current.get((cell.subject, cell.capability)) == wanted:
            continue
        try:
            if set_rule(subject=cell.subject, spec=spec, rule=wanted):
                changed += 1
        except ValueError as exc:
            problems.append(str(exc))
    said = f"Saved {counted(changed, 'change')}." if changed else "" if problems else "Nothing changed."
    return {"ok": True, "changed": changed, "problems": problems, "message": said}
