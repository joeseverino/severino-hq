"""The examples of the parts a tag draws, beyond the facts and the section."""

from typing import Any
lazy import json
lazy from dataclasses import replace
lazy from datetime import date, timedelta
lazy from decimal import Decimal
lazy from uuid import UUID

from django import forms
lazy from django.contrib.auth import get_user_model
lazy from django.http import HttpRequest
lazy from django.test import RequestFactory

from hq.platform.application.doors import NOBODY, Attribution
from hq.platform.application.tables import Fact
from hq.platform.core.part_examples import table
from hq.platform.core.template_parts import Example, Part
lazy from hq.domains.control_plane.models import ApprovalRequest, ApprovalState
lazy from hq.platform.application import capability_policy, tables
lazy from hq.platform.application.adoption import ONLY_READS, WriteGap
lazy from hq.platform.application.approval_review import (
    SUMMARY,
    ChangePreview,
    applies_to,
    approval_facts,
    compare,
    following,
    grouped,
    settled,
)
lazy from hq.platform.application.approvals import APPROVE, DECISIONS, MOVED, NO_OFFER, Offer, _decision_link
lazy from hq.platform.application.asks import DONE, QUEUED, RUNNING, Ask, Standing
lazy from hq.platform.application.capability_policy import Column, Group, PolicyCell, Row, Rule
lazy from hq.platform.application.checks import Check, Counted, Reading, tallied
lazy from hq.platform.application.connections.credential_mint import CredentialFix
lazy from hq.platform.application.contracts import Effect
lazy from hq.platform.application.entity_links import EntityLink
lazy from hq.platform.application.findings.steps import ByHand, Do, Why
lazy from hq.platform.application.integration_specs import Refused
lazy from hq.platform.application.labels import Listed, dotted
lazy from hq.platform.application.machines import MachineState
lazy from hq.platform.application.pages import PageAction, RowMark, RowOrder
lazy from hq.platform.application.payload_words import UNREAD, ChangeRow, changed_words
lazy from hq.platform.application.quoted import Found
lazy from hq.platform.application.security import MCP_INTERFACE
lazy from hq.platform.application.short_lists import due, horizon, short_list
lazy from hq.platform.application.standards import CheckResult
lazy from hq.platform.application.tables import Cell, DataTable, Field, quiet
lazy from hq.platform.application.tone import Phrase, Tone
lazy from hq.platform.core.models import AgentIdentity
lazy from hq.platform.core.part_examples.moment import DRAWN_AT
lazy from hq.platform.core.part_examples.records import RUN_IN_THE_WAY, absences

# The fields of an example record, as a change sets them and as two records hold them.
_CHANGED_AFTER = {
    "example_effect": "infrastructure_change",
    "example_timeout_seconds": 300,
    "example_hosts": ["example-host-01", "example-host-02"],
}


# What a run asks with, which has no before and no state of its own.
_RUN_PLAYBOOK = "Empty a cache"
_RUN_SENDS = {"example_playbook": _RUN_PLAYBOOK, "example_hosts": ["example-host-01"], "example_cache": "apt"}


_RECORDS = {
    "example.first": {"example_effect": "read", "example_timeout_seconds": 60},
    "example.second": {"example_effect": "read", "example_timeout_seconds": 120, "example_retry": "safe"},
}


def _list_insert() -> tuple[dict[str, str], dict[str, str]]:
    """A policy document before and after one grant is inserted among six and one test is widened."""

    grants = [{"src": [f"group:example-{index}"], "dst": ["tag:example"], "ip": ["tcp:443"]} for index in range(6)]
    tests = [{"src": f"user-{index}@example.com", "accept": ["tag:example:443"]} for index in range(2)]
    inserted = {"src": ["group:example-admins"], "dst": ["tag:example"], "ip": ["*"]}
    after = {
        "grants": [*grants[:3], inserted, *grants[3:]],
        "tests": [tests[0], {**tests[1], "accept": ["tag:example:443", "tag:example:22"]}],
    }
    return (
        {"document": json.dumps({"grants": grants, "tests": tests})},
        {"document": json.dumps(after)},
    )


_LIST_INSERT = _list_insert()


def _policy(agents: int = 1) -> dict[str, DataTable]:
    """Agents' rules as the Agents page draws them for ``agents`` agents: a
    row per action, its rule in every state a rule can be in, and a cell past
    the agents' grant."""

    options = (("", "Default"), *Rule.choices)
    names = ("example-agent", *(f"example-agent-{each}" for each in range(2, agents + 1)))
    columns = tuple(Column(name, name, "MCP", AgentIdentity(client_id=name)) for name in names)

    def row(name: str, label: str, effect: Effect, default: str, rule: str | None, unavailable: str = "") -> Row:
        cells = tuple(
            PolicyCell(
                f"{column.label}-{name}",
                column.label,
                rule,
                options,
                unavailable=unavailable,
                label=f"{label}, for {column.label}",
            )
            for column in columns
        )
        return Row(name, label, effect, default, cells)

    groups = (
        Group(
            "Example records",
            (
                row("example.edit", "Edit an example record", Effect.REMOTE_WRITE, "On", "allow"),
                row("example.move", "Move an example record", Effect.REMOTE_WRITE, "On", None),
                row(
                    "example.stop",
                    "Stop an example container",
                    Effect.DESTRUCTIVE,
                    "Ask me first",
                    "approve",
                ),
                row(
                    "example.delete",
                    "Delete an example record",
                    Effect.DESTRUCTIVE,
                    "Ask me first",
                    "deny",
                ),
            ),
        ),
        Group(
            "Example hosts",
            (row("example.read", "Read an example host", Effect.READ, "On", None, "Not granted"),),
        ),
    )
    return {"table": capability_policy.table("Example rules", columns, groups, settable=True)}


def _approval(
    state: ApprovalState,
    decided_by: Attribution = NOBODY,
    *,
    refused: str = "",
    ends: str = "",
    work: Standing | None = None,
    runs: bool = False,
    **decided: Any,
) -> dict[str, Any]:
    """An approval card's entry (approvals.review()) for a request an agent
    asked with its reason, in ``state``, with what its decision said: while
    it waits, both decisions, Approve ``refused`` where its state refuses it
    now, and what waiting elsewhere ``ends`` it; once approved,
    the ``work`` its call queued. One that ``runs`` asks for a run with its
    parameters, else it changes fields."""

    held = ApprovalRequest(
        id=UUID("00000000-0000-4000-8000-000000000001"),
        state=state,
        requested_interface=MCP_INTERFACE,
        reason="Adopt the example playbooks so the example-host-01 upgrade can run in tonight's window.",
        created_at=DRAWN_AT - timedelta(minutes=12),
        expires_at=DRAWN_AT + timedelta(hours=23),
        **decided,
    )
    pending = state == ApprovalRequest.State.PENDING
    shown, applies, applies_url = applies_to(
        settled(
            compare({}, _RUN_SENDS, label="Asked with")
            if runs
            else replace(
                compare({"example_timeout_seconds": 60}, _CHANGED_AFTER, label="Would change"),
                more_label="Example changes",
                more_url="/example/changes/",
            ),
            held,
            work,
        ),
        # What a run applies to is its playbook, which one of its fields names.
        _RUN_PLAYBOOK if runs else "Playbooks",
        "/example/",
    )
    entry = {
        "held": held,
        "who": Attribution("example-agent", MCP_INTERFACE),
        "decided_by": decided_by,
        "tone": "attention" if pending else "",
        "preview": shown,
        "warnings": ("The check playbook can read changed files beyond its playbook and roles.",) if pending else (),
        "ends": ends,
        **following(shown, work),
        "resource_url": applies_url,
        "resource_label": applies,
        # As an operator is offered it: both decisions while it waits.
        "offer": Offer(
            tuple(
                _decision_link(held.id, each, Refused(refused, settles=False) if refused and each == APPROVE else None)
                for each in DECISIONS
            ),
            "",
        )
        if pending
        else NO_OFFER,
    }
    return {"entry": entry | {"facts": approval_facts(entry)}}


def _arranged_rows() -> DataTable:
    """Services as the services table arranges them: three favorites, in the
    order kept, and one that is not."""

    names = ("app.example.com", "example-dashboard-with-a-long-name.example.com", "home.example.com")
    favorites = [
        (name, RowMark("/example/pin/", True, name, "favorites"), RowOrder("/example/move/", name, at > 0, at < 2))
        for at, name in enumerate(names)
    ]
    arranged = [
        *favorites,
        ("shop.example.com", RowMark("/example/pin/", False, "shop.example.com", "favorites"), None),
    ]
    rows = tuple(
        tables.Row((Cell(name), Cell("Example network")), mark=mark, order=order) for name, mark, order in arranged
    )
    return DataTable("Example services", (Field("Service", kind="identifier"), Field("Open to")), rows)


class _ExampleDistance(forms.Form):
    distance_miles = forms.DecimalField(label="Example miles", min_value=0)


# A table whose rows each open an editor under them (`Row(editor=)`).
def _edited_rows(name: str, first: str, second: str, address: str) -> Example:
    """A section holding a table named ``name`` whose rows ``first`` and
    ``second`` each open an editor, drawn at ``address``."""

    def context() -> dict[str, DataTable]:
        form = _ExampleDistance()

        def row(key: str, miles: str) -> tables.Row:
            editor = tables.RowEditor(
                form, key, "Correct distance", "/example/distance/", "Save distance", {"distance_miles": miles}
            )
            return tables.Row((Cell(key), Cell(miles)), editor=editor)

        columns = (Field("Run"), Field("Miles", kind="numeric"))
        return {"table": DataTable(name, columns, (row(first, "3.10"), row(second, "5.00")))}

    return Example(f'{{% section "{name}" %}}{{% data_table table %}}{{% endsection %}}', context, address=address)


# What each part's default entry, its Part.example, is given (catalog.default_name).
def _signed_in_request() -> HttpRequest:
    """A viewer signed in with no role, for a part that asks what its viewer may see."""

    request = RequestFactory().get("/example/")
    request.user = get_user_model()(username="example-owner")
    return request


BUTTON_ROW_STATES = {
    # A press, what it does, and a fold beside them, open onto the row's whole width.
    "with-a-fold-open": Example(
        '{% section "Example decision" %}{% button_row %}{% button "Approve" look="primary" %}{% muted %}Merges'
        ' example #7.{% endmuted %}{% section "Example change" fold=True open=True %}<pre tabindex="0"><code>'
        "+ image: example/app:1.2.1</code></pre>{% endsection %}{% endbutton_row %}{% endsection %}"
    ),
}

MUTED_STATES = {
    # Muted words as a line beside a value and as a paragraph under it.
    "beside-a-value": Example(
        '{% section "Example muted words" %}<p>3 example checks {% muted %}since the last read{% endmuted %}</p>'
        '{% muted element="p" %}An example sentence under the value, long enough to wrap at a phone width.'
        "{% endmuted %}{% endsection %}"
    ),
}


# A choice of one ({% select %}) with a visible label, then one named by
# its label alone in each status tone, as a rule's setting is.
SELECT = Example(
    '{% select "example" options chosen="allow" label="Example rule" id="example-rule" %}'
    '{% for tone in tones %} {% select "example-"|add:tone options chosen=tone label="Example rule, "|add:tone '
    "tone=tone %}{% endfor %}",
    context={
        "options": (
            ("", "Default"),
            ("allow", "On"),
            ("good", "Example good"),
            ("attention", "Example attention"),
            ("serious", "Example serious"),
            ("neutral", "Example neutral"),
        ),
        "tones": ("good", "attention", "serious", "neutral"),
    },
)


# Agents' rules (capability_policy.table), each setting a toned select:
# every state a rule can be in, and a cell past an agent's grant.
POLICY_TABLE = Example("{% data_table table %}", _policy)
# A column per agent, more than a tablet's width holds side by side.
POLICY_TABLE_STATES = {"agents": Example("{% data_table table %}", lambda: _policy(agents=8))}


# A credential that lacks permissions: the one approved fix, as a
# connection's open line draws it.
CREDENTIAL_FIX = Example(
    '{% section "Example connection" %}{% include "control_plane/_credential_fix.html" %}{% endsection %}',
    lambda: {
        "fix": CredentialFix(
            connection_ref="example-main",
            provider="example",
            missing=("example.read", "example.write"),
            command="example-mint --account example-01 --item example-token",
            by_hand="the example provider's console",
        )
    },
)

STEPS_STATES = {
    # Steps done in order, each numbered: said in words, a command to run
    # with its notes, as a credential's fix draws one, and a value to set.
    "numbered": Example(
        '{% section "Example upgrade" %}{% steps numbered=True %}'
        '{% step %}<span>Pull the example image</span> <span class="muted">An example sentence that says what the step does.</span>{% endstep %}'
        '{% include "partials/_operator_step.html" %}{% include "partials/_operator_step.html" with step=pin %}'
        "{% step %}<span>Check the example</span>{% endstep %}"
        "{% endsteps %}{% endsection %}",
        lambda: {
            "step": ByHand(
                "Make token",
                "example-mint --account example-01 --item example-token --permission example.read",
                Why.TOUCH_ID,
                notes=("Then press Refresh.",),
            ),
            "pin": Do(
                "Pin example-app's image by its digest",
                value="example/app:1.2@sha256:" + "0f" * 32,
                label="Pin digest",
            ),
        },
    ),
    # Steps side by side: done and plain.
    "states": Example(
        '{% section "Example steps" %}{% steps %}'
        '{% step icon="check-circle" done=True %}<strong>Example done</strong> <span class="muted">Done.</span>{% endstep %}'
        '{% step icon="card" %}<strong>Example step</strong> <span class="muted">An example sentence that says what the step is for.</span>{% endstep %}'
        "{% endsteps %}{% endsection %}"
    ),
}


BUTTON = Example(
    '{% button restart.label offer=restart look="primary" %}',
    context=lambda: {"restart": PageAction._built(label="Restart", url="/example/restart/", method="post")},
)

# A quiet control among words: a section head's link onward and an inline
# edit a page action draws; and a control its reader would be refused, in
# the default look and the quiet one, unusable and saying why.
BUTTON_STATES = {
    "quiet": Example(
        '{% section "Example section" %}<p><code>example.com</code> {% include "partials/_page_action.html" '
        'with action=edit extra="quiet" only %}</p>{% aside %}{% button "View all" "/example/" look="quiet" '
        "arrow=True %}{% endsection %}",
        lambda: {"edit": PageAction("Edit example", "/example/edit/")},
    ),
    "refused": Example(
        '{% section "Example section" %}{% for extra in looks %}<p><code>example.com</code> {% include '
        '"partials/_page_action.html" with action=edit extra=extra only %}</p>{% endfor %}{% endsection %}',
        lambda: {
            "edit": PageAction("Edit example", "/example/edit/", refusal="An example reason it waits."),
            "looks": ("", "quiet"),
        },
    ),
}


# A page's actions ({% include "partials/_page_action.html" %}), one of each
# kind: a way to another page, one that posts, one the reader may not take,
# saying why, and one that names the page it stands on.
PAGE_ACTION = Example(
    '{% section "Example actions" %}{% button_row %}{% for action in actions %}'
    '{% include "partials/_page_action.html" with action=action only %}{% endfor %}{% endbutton_row %}{% endsection %}',
    lambda: {
        "actions": (
            PageAction("Open example", "/example/"),
            PageAction._built(label="Restart example", url="/example/restart/", method="post"),
            PageAction("Upgrade example", "/example/upgrade/", refusal="An example reason it waits."),
            PageAction("This page", "/component-catalog/"),
        )
    },
    address="/component-catalog/",
)


PAGE_ACTION_STATES = {
    # A row's buttons whose labels end in a name, one of them hyphenated, as a
    # queue row draws a plan for each container behind (`_action_links.html`).
    "in-rows": Example(
        "{% data_table table %}",
        lambda: {
            "table": DataTable(
                "Example plans",
                (Field("Container"),),
                tuple(
                    tables.Row((Cell(name),), actions=(PageAction(f"Upgrade plan for {name}", f"/example/{name}/"),))
                    for name in ("example", "example-app")
                ),
                headed=False,
            )
        },
    ),
    # The same buttons as a map's node lists them, outside a table.
    "in-a-node": Example(
        '<span class="row-actions">{% include "partials/_action_links.html" with actions=actions only %}</span>',
        lambda: {
            "actions": (
                PageAction("Upgrade plan for example", "/example/"),
                PageAction("Upgrade plan for example-app", "/example/app/"),
            )
        },
    ),
}


def _gap() -> dict[str, WriteGap]:
    """A row whose connection cannot make its change, its action a gap."""

    return {
        "gap": WriteGap(
            "HQ only reads through Example connection example-main. A change through it also needs Example Write.",
            ONLY_READS,
            "Needs manages: 1, Example Apps and Policies Write (account), Example Zone Read (zone) and Example Write",
            "/example/connections/",
        )
    }


# A change its connection cannot make, where a confirmation would offer it:
# what it needs, linked to its setup.
WRITE_GAP = Example(
    '{% section "Example change" %}<p>Example change to example.com.</p>{% button_row %}'
    '{% include "partials/_write_gap.html" %}{% endbutton_row %}{% endsection %}',
    _gap,
)


WRITE_GAP_STATES = {
    # In a row's controls, as a list of messages draws it beside what each says.
    "in-a-row": Example(
        '{% section "Example messages" %}{% data_table table %}{% endsection %}',
        lambda: {
            "table": DataTable(
                "Example messages",
                (
                    Field("From", kind="identifier"),
                    Field("Subject"),
                    Field("Received", kind="status"),
                ),
                (
                    tables.Row(
                        tuple(
                            map(
                                Cell,
                                (
                                    "example-01",
                                    "An example subject a reader asked about the example service",
                                    "2 hours ago",
                                ),
                            )
                        ),
                        gap=_gap()["gap"],
                    ),
                ),
            )
        },
    ),
}


def _approved(work: Standing, *, runs: bool = False) -> dict[str, Any]:
    """A request ``example-person`` approved, its run standing as ``work`` says."""

    return _approval(
        ApprovalRequest.State.APPROVED,
        Attribution("example-person", "web"),
        decided_at=DRAWN_AT - timedelta(minutes=3),
        work=work,
        runs=runs,
    )


# A held request: one waiting, its reason below its change and its
# decision's two buttons, and one decided, with the note its decider wrote.
APPROVAL_CARD = Example(context=lambda: _approval(ApprovalRequest.State.PENDING))


APPROVAL_CARD_STATES = {
    # What it acts on moved since it was asked: Approve refused, its panel saying so.
    "moved": Example(
        '{% include "partials/_approval_card.html" %}',
        lambda: _approval(ApprovalRequest.State.PENDING, refused=MOVED),
    ),
    # A run holds what it would run on: Approve refused, its panel linking that run.
    "behind-a-run": Example(
        '{% include "partials/_approval_card.html" %}',
        lambda: _approval(ApprovalRequest.State.PENDING, refused=RUN_IN_THE_WAY, runs=True),
    ),
    # Adopting the playbooks that wait would move what it is measured against.
    "ending": Example(
        '{% include "partials/_approval_card.html" %}',
        lambda: _approval(ApprovalRequest.State.PENDING, ends="The waiting playbook changes are adopted"),
    ),
    # Approved, and the run its call queued under way, then done, when its rows say what it did.
    "applying": Example(
        '{% include "partials/_approval_card.html" %}',
        lambda: _approved(Standing(RUNNING, "Flush the cache on example-host-01", url="/jobs/runs/example/")),
    ),
    "applied": Example(
        '{% include "partials/_approval_card.html" %}',
        lambda: _approved(Standing(DONE, "Flushed the cache on example-host-01", url="/jobs/runs/example/")),
    ),
    # A run's parameters have no state: how the run stands is the card's Run fact, which opens it.
    "run-running": Example(
        '{% include "partials/_approval_card.html" %}',
        lambda: _approved(Standing(RUNNING, "Emptying apt on example-host-01", url="/jobs/runs/example/"), runs=True),
    ),
    "decided": Example(
        '{% include "partials/_approval_card.html" %}',
        lambda: _approval(
            ApprovalRequest.State.REJECTED,
            Attribution("example-person", "web"),
            decided_at=DRAWN_AT - timedelta(minutes=3),
            decision_note="The upgrade waits for the example-host-02 backup to finish; ask again tomorrow.",
        ),
    ),
}


CARD_STATES = {
    # A card that is the whole of a page outside the frame, as the sign-in
    # draws one: its mark, its own title, its one action and its closing line.
    "alone": Example(
        '{% load static %}{% card element="div" alone=True label="Example sign-in" %}'
        '<img src="{% static "img/logo.png" %}" alt="Example" width="64" height="64">'
        "<h1>Example sign-in</h1>"
        '<p class="muted">An example line before the action.</p>'
        '<p><a class="btn primary" href="/example/">Use example sign-on</a></p>'
        '<p><small class="muted">An example closing line.</small></p>{% endcard %}',
        heads_the_page=True,
    ),
}


# One field that moves, its values long enough to wrap on a phone, and
# one whose words never reach the log.
CHANGE_TABLE = Example(
    "{% change_table preview %}",
    context=lambda: {
        "preview": ChangePreview(
            label="Changes",
            rows=(
                *compare(
                    {"example_description": "An example description long enough to wrap on a phone's width."},
                    {"example_description": "Another example description, longer, so it wraps across lines too."},
                    label="Changes",
                ).rows,
                ChangeRow(
                    label="Example token",
                    before="",
                    after="",
                    change="changed",
                    redacted=True,
                    note="Sensitive values are not shown",
                ),
            ),
            lines=(),
        )
    },
)


def _queued_change() -> ChangePreview:
    """A change an approved request's queued work is making."""

    queued = Standing(QUEUED)
    return replace(
        compare({"example_timeout_seconds": 60}, {"example_timeout_seconds": 300}, label="", amends=True),
        stands=Phrase(queued.label, queued.tone),
    )


CHANGE_TABLE_STATES = {
    # Each value a request may send where a record holds another: one cleared,
    # one turned off, one set to zero, one filled where nothing stood, and two
    # HQ has not read the record's own value of, the second sent blank.
    "blanks": Example(
        "{% change_table preview %}",
        lambda: {
            "preview": ChangePreview(
                label="Would change",
                rows=changed_words(
                    {
                        "example_notes": "Keep the spare",
                        "example_watched": True,
                        "example_share": 100,
                        "example_vendor": "",
                        "example_serial": UNREAD,
                        "example_place": UNREAD,
                    },
                    {
                        "example_notes": "",
                        "example_watched": False,
                        "example_share": 0,
                        "example_vendor": "Example vendor",
                        "example_serial": "EX-1",
                        "example_place": "",
                    },
                ),
                lines=(),
                amends=True,
            )
        },
    ),
    # Its rows in the section around them, as an approval card holds them,
    # once approved: each row says how the work making it stands.
    "in-section": Example(
        '{% section "example-agent wants to change the example timeout" %}'
        "{% change_table preview section=False %}{% endsection %}",
        lambda: {"preview": _queued_change()},
    ),
    "empty": Example(
        '{% section "Example request 3" %}{% change_table preview section=False %}{% endsection %}',
        lambda: {"preview": compare({}, {}, label="Would change")},
    ),
    # What is written where nothing stood, such as a first adoption: one column.
    "first": Example(
        "{% change_table preview %}",
        lambda: {"preview": compare({}, _CHANGED_AFTER, label="Would be applied")},
    ),
    # Many records of one kind, as a catalog's playbooks: what belongs to
    # none, one that moves, one that is new (said by its summary, its fields
    # folded), one that goes, one that stays and so is only named under the
    # table, and a document that would not parse, said as a line diff. Each
    # kind of change has its own status. The whole change is one link away.
    "many": Example(
        "{% change_table preview %}",
        lambda: {
            "preview": replace(
                grouped(
                    {
                        "commit": {"revision": "0123456789abcdef" * 2 + "01234567"},
                        "records": {**_RECORDS, "example.retired": {"example_effect": "read"}},
                    },
                    {
                        "commit": {"revision": "fedcba9876543210" * 2 + "fedcba98"},
                        "records": {
                            **_RECORDS,
                            "example.first": {**_RECORDS["example.first"], **_CHANGED_AFTER},
                            "example.third": {
                                SUMMARY: {
                                    "label": "An example record",
                                    "value": str(dotted("Changes an example thing", "Any example machine", "No sudo")),
                                },
                                **_CHANGED_AFTER,
                            },
                        },
                    },
                    label="Would change",
                ),
                lines=tuple(
                    compare(
                        {"example_notes": "# An example note\nfirst line\nsecond line"},
                        {"example_notes": "# An example note\nfirst line, changed\nsecond line"},
                        label="",
                    ).lines
                ),
                more_label="Example changes",
                more_url="https://example.com/changes",
            )
        },
    ),
    # A document whose list gains one entry mid-way and has another edited:
    # the new entry is one row, the edited one its field, and the entries
    # after the insert stay unsaid.
    "list": Example(
        "{% change_table preview %}",
        lambda: {"preview": compare(*_LIST_INSERT, label="Would change", amends=True)},
    ),
}


CONTROL_LABEL_STATES = {
    # A control label ({% control_label %}) with no control, naming the answer
    # that follows it; the filter bar above draws it for its controls.
    "states": Example(
        '{% card element="article" label="Example stage" %}{% control_label "Example receiving" %}'
        "<p><strong>Example provider</strong></p>{% endcard %}"
    ),
}


COMMAND_STATES = {
    # Text to paste somewhere else: a command short and long enough to wrap
    # at its slashes and spaces, then a block of code as a container's compose
    # change draws it, a title naming a long path, a line longer than a
    # phone's, the words under it and its notes.
    "states": Example(
        '{% section "Example setup" %}{% command text="example-cli status" %}{% command text=long %}'
        '{% command id="example-patch" %}{{ yaml }}'
        "{% title %}Add to <code>{{ compose_file }}</code>"
        "{% detail %}Where its service already has one of these keys, replace it. Then run "
        "<code>docker compose up -d {{ service }}</code> in that directory."
        "{% notes %}<li><strong>Remove</strong> <code>pid: host</code></li>"
        '<li><code>user</code> <span class="muted">Its files must be readable by 1000:1000.</span></li>'
        '<li><strong>Not included</strong> <span class="muted">An example reason it leaves out,'
        ' with <a href="/example/">an example link</a>.</span></li>'
        "{% endcommand %}{% endsection %}",
        {
            "long": "example-cli connect --config /etc/example/example-agent/config.toml "
            "--token-file /run/secrets/example-agent-token --name example-host-01.example.com",
            "yaml": "services:\n"
            "  example-service-with-a-long-name:\n"
            "    volumes:\n"
            '      - "/opt/example-applications/an-example-application-with-a-long-name/configuration:/srv/configuration:ro"\n'
            '    user: "1000:1000"',
            "compose_file": "/opt/example-applications/an-example-application/compose.production.yaml",
            "service": "example-service-with-a-long-name",
        },
    ),
}


def _check_results() -> dict[str, Any]:
    """A result of each standing, as a check ladder's rungs say them: one met
    from a value, one not met with the rules it rests on, one not read
    with what would read it and the names behind each of its counts, and one
    not read with only why."""

    def result(label: str, reading: Reading) -> CheckResult:
        check = Check(
            "example",
            label,
            lambda _subject: reading,
            "an example stranger reaching HQ",
            None,
            unmet="an example is not met",
        )
        return CheckResult(check, reading)

    counts = (
        Counted("not checked", tuple(f"app-{at}.example.com" for at in range(1, 7)), "service"),
        Counted("checked", ("example.com", "an-example-service-with-a-long-name.example.com"), "service"),
    )
    return {
        "met": result("Example address is known", Reading.met("192.0.2.10", detail="Example HQ knows this address.")),
        "unmet": result(
            "Example policy admits the device",
            Reading.unmet(
                "example-tag:example-device-with-a-long-name.example.com",
                detail="No example rule admits it.",
                rules=("example:rule-one", "example:rule-two"),
            ),
        ),
        "unread": result(
            "Example tokens hold what HQ uses",
            Reading.unavailable(
                evidence=tallied(counts),
                fix="connect example",
                fix_url="/example/setup/",
                detail="Example HQ cannot confirm these tokens.",
                counts=counts,
            ),
        ),
        "waiting": result(
            "Example lock signs each key", Reading.unavailable("Waiting on the first read of Example lock")
        ),
    }


# A check's result not met, opened to why, with the rules it rests on.
CHECK_RUNG = Example("{% check_ladder %}{% check_rung result=unmet open=True %}{% endcheck_ladder %}", _check_results)


CHECK_LADDER_STATES = {
    # A route as a check ladder: a stop that holds, opened to what the request
    # carried there, its own checks (one read from a value, one that does not
    # hold with the rules it rests on), and where it was read with its page; a
    # stop not read, and one that does not hold, drawn opened.
    "route": Example(
        '{% section "Example path 4" %}{% check_ladder route=True %}'
        '{% check_rung state="met" kind="Device" open=True data_example="device" %}example-laptop{% detail %}Example OS'
        "{% more %}2 checks{% body %}{% facts items=address %}"
        "{% check_ladder %}{% check_rung result=met %}{% check_rung result=unmet open=True %}{% endcheck_ladder %}"
        '{% list kind="dots" muted=True %}<li>Read from example readings, just now</li>'
        '<li><a href="/example/machines/example-laptop/">Open machine example-laptop</a></li>'
        "{% endlist %}{% endcheck_rung %}"
        '{% check_rung kind="Tailnet" %}example-tailnet.example.com{% more %}Details'
        "{% body %}<p>Example HQ could not read the tailnet.</p>{% endcheck_rung %}"
        '{% check_rung state="unmet" kind="HQ" open=True %}hq.example.com{% more %}Details'
        "{% body %}<p>The name points to example-proxy, and this request came from 192.0.2.10.</p>"
        '{% notice tone="warning" %}Point example-hq.example.com at the example proxy.{% endnotice %}{% endcheck_rung %}'
        "{% endcheck_ladder %}{% endsection %}",
        lambda: _check_results() | {"address": (Fact("Address", "192.0.2.10"),)},
    ),
    # A route with no stop open, so it runs across its box: a stop that holds,
    # stops no check reads, each drawn as what it is, one with nothing to open
    # to, which says no more, and one not read. The proxy's name fills its
    # stop's first line, so its address starts the next.
    "route-across": Example(
        '{% section "Example path 5" %}{% check_ladder route=True %}'
        '{% check_rung state="met" kind="Device" %}example-laptop{% more %}Details'
        "{% body %}<p>Read from example readings, just now</p>{% endcheck_rung %}"
        '{% check_rung icon="network" kind="Home network" %}{{ address }}{% more %}Details{% endcheck_rung %}'
        '{% check_rung icon="proxy" kind="Proxy" %}{{ proxy }}{% detail %}{{ address }}'
        "{% more %}Details{% body %}<p>An example proxy no check reads.</p>{% endcheck_rung %}"
        '{% check_rung icon="container" kind="Container" %}example-app{% detail %}Up 3 days{% more %}Details'
        "{% body %}<p>An example container no check reads.</p>{% endcheck_rung %}"
        '{% check_rung kind="Served" %}{{ served }}{% more %}Details'
        "{% body %}<p>The example controller has not read it.</p>{% endcheck_rung %}"
        "{% endcheck_ladder %}{% endsection %}",
        {"proxy": "example-docker-proxy-01", "address": "192.0.2.214", "served": "example.example.com"},
    ),
    # A stop no check reads, opened: its mark untoned, the route drawn down.
    "route-unchecked": Example(
        '{% section "Example path 6" %}{% check_ladder route=True %}'
        '{% check_rung state="met" kind="Device" %}example-laptop{% more %}Details'
        "{% body %}<p>Read from example readings, just now</p>{% endcheck_rung %}"
        '{% check_rung icon="server" kind="Machine" open=True %}example-host-01{% more %}Details'
        '{% body %}{% list kind="dots" muted=True %}<li>Read from example readings, just now</li>'
        '<li><a href="/example/machines/example-host-01/">Open machine example-host-01</a></li>'
        "{% endlist %}{% endcheck_rung %}"
        "{% endcheck_ladder %}{% endsection %}",
    ),
    # Checks read down as rows, with no route: each in a frame of its own, one
    # of each standing, the one not read opened to what would read it and the
    # names behind each of its counts, and one not read saying why in words.
    "states": Example(
        '{% section "Example checks 2" %}{% check_ladder %}'
        "{% check_rung result=met %}{% check_rung result=unmet %}{% check_rung result=unread open=True %}"
        "{% check_rung result=waiting %}"
        "{% endcheck_ladder %}{% endsection %}",
        _check_results,
    ),
}


ROW_EDITOR = Example(
    '{% row_editor form row.pk label="Edit" action=row.edit_url verb="Save" %}',
    context=lambda: {
        "form": _ExampleDistance(),
        "row": {"pk": 1, "edit_url": "/example/1/"},
    },
    address="/example/",
)


ROW_EDITOR_STATES = {
    # A row's editor: the way in, closed, and the address that opens the
    # first row's form in the line beneath it.
    "states": _edited_rows("Example runs to correct", "example-01", "example-02", "/example/runs/"),
    "open": _edited_rows("Example runs corrected", "example-11", "example-12", "/example/runs/?edit=example-11"),
}


# A row's actions: one that posts a value, and one that deletes.
ROW_ACTIONS = Example(
    "{% data_table table %}",
    lambda: {
        "table": DataTable(
            "Example actions",
            (Field("Name"),),
            (
                tables.Row(
                    (Cell("example-01"),),
                    actions=(
                        PageAction._built(
                            label="Read", url="/example/1/status/", method="post", sends={"status": "read"}
                        ),
                        PageAction._built(label="Delete", url="/example/1/delete/", danger=True),
                    ),
                ),
            ),
            headed=False,
        )
    },
)
ROW_ACTIONS_STATES = {
    # A row's own arrangement in its controls column: favorites with the pair
    # that moves them (the first with no way up, the last with no way down),
    # and a row that is not one, which draws its star alone.
    "arrangement": Example(
        '{% section "Example services" %}{% data_table table %}{% endsection %}',
        lambda: {"table": _arranged_rows()},
    ),
}


def _hosts(note: str = "", *, away: str = "example-host-two", packed: bool = False) -> DataTable:
    return DataTable.of(
        "Example hosts",
        (
            Field("Host", value=lambda name: Cell(name, f"/example/{name}/")),
            Field("State", value=lambda name: Cell.state(MachineState.AWAY if name == away else MachineState.ONLINE)),
            Field("Cost", kind="numeric", value=lambda name: Cell(amount=Decimal(len(name)))),
        ),
        ("example-host-01", "example-host-two"),
        note=note,
        packed=packed,
    )


DATA_TABLE = Example("{% data_table table %}", context=lambda: {"table": _hosts()})


def _requirements() -> DataTable:
    """Requirements each filled by courses, drawn as a meter a segment each in
    its state's tone, its words its label."""

    def meter(*tones: Tone) -> Cell:
        done = sum(tone is Tone.GOOD for tone in tones)
        marks = tuple({"tone": tone, "group": tone} for tone in tones)
        return Cell.meter(marks, f"{done} of {len(tones)} example courses completed")

    return DataTable.of(
        "Example requirements",
        (
            Field("Requirement", value=lambda row: Cell(row[0], name=True)),
            Field("Courses", kind="status", value=lambda row: meter(*row[1])),
        ),
        (
            ("Example core", (Tone.GOOD, Tone.GOOD, Tone.ATTENTION)),
            ("Example electives", (Tone.GOOD, Tone.NEUTRAL, Tone.NEUTRAL, Tone.NEUTRAL)),
        ),
        keeps_order=True,
    )


TABLE_HEADING = Example(
    "{% data_table table %}",
    context=lambda: {
        "table": table(
            "Example updates",
            ("Name", Field("Updated", kind="status", drop=2)),
            ("example-host", "An hour ago"),
        )
    },
)
ROW_GROUP = Example(
    "{% data_table table %}",
    context=lambda: {
        "table": DataTable(
            "Example groups",
            (Field("Host"),),
            groups=(
                tables.Group(
                    "Example group",
                    (tables.Row((Cell("example-host-01"),)), tables.Row((Cell("example-host-02"),))),
                    counted=True,
                ),
                tables.Group("Example other group", (tables.Row((Cell("example-host-03"),)),), counted=True),
            ),
        )
    },
)
ROW_SELECT = Example(
    "{% data_table table %}",
    context=lambda: {
        "table": DataTable(
            "Example selections",
            (Field("Name", kind="identifier"), Field("State", kind="status")),
            (tables.Row((Cell("example-01"), Cell.state(MachineState.ONLINE)), key=1),),
            selectable=True,
        )
    },
)


def _every_kind() -> DataTable:
    """A table of every kind of cell: a group, a row that folds others under
    it with its count and a muted line, a readout, a cut line, a moment, an
    amount, a state, one of whole parts, free text, a part only a narrow box or the open line
    shows, and the count of a fold's rest across the row; an entity named
    as code, a state drawn as ``status_pill`` draws it (a chip, an icon), a
    tip and a title, blocks kept for the open line, a declared part, a row's
    id, data, mark, order and ask, a run of parts as far as its line holds,
    a blank cell, a total in the foot, and a region of its own height."""

    def row(name: str, **options: Any) -> tables.Row:
        return tables.Row(
            (
                Cell(name, f"/example/{name}/", readout=True, name=True, fold=bool(options.get("folds"))),
                Cell("example-operator, on the web", cut=True),
                Cell(moment=DRAWN_AT - timedelta(hours=2), muted=True),
                Cell(amount=Decimal(12)),
                Cell.state(MachineState.ONLINE),
                Cell("an example note that wraps wherever it must", muted=True, role="data"),
            ),
            **options,
        )

    head = row("example-host-01", folds="example-fold")
    head = replace(
        head,
        cells=(
            replace(
                head.cells[0],
                count=2,
                lines=(Cell("Machine", muted=True, parts=Listed(Cell("Online", shows="narrow"))),),
            ),
            *head.cells[1:4],
            Cell(
                parts=Listed(
                    Listed(
                        Cell("Up 1 week,"), Cell("healthy", muted=True, title="An example health check"), join="spaced"
                    ),
                    Cell("example check", muted=True, shows="narrow-more"),
                )
            ),
            *head.cells[5:],
        ),
    )
    rest = tables.Row((Cell("1 more change", "/example/rest/"),), folded="example-fold", across=True)
    blank = row("example-host-03")
    run = Listed(*(Cell.chip(name) for name in ("Debian", "Caddy", "Tailscale", "SQLite")))
    blank = replace(blank, cells=(blank.cells[0], Cell(fit=True, parts=run), *blank.cells[2:-1], Cell(blank=True)))
    from hq.platform.application.pieces import Partial

    def copied(text: str) -> tables.Piece:
        return tables.Piece(Partial.COMMAND, {"text": text}, words=text)

    marked = tables.Row(
        (
            Cell(
                "example-host-04",
                title="An example host",
                parts=Listed(Cell.chip("Edge"), join="spaced"),
                below=(
                    tables.Below("", (Cell("An example note kept for the open line."),)),
                    tables.Below("Also sees", (Cell("example-zone", data={"example": "zone"}), Cell("example-bucket"))),
                    tables.Below("Client ID", (Cell(piece=copied("example-agent")),)),
                    tables.Below("Example address", (Cell(piece=copied("https://hq.example.com/api/example/")),)),
                ),
            ),
            replace(
                Cell.of(EntityLink("example.com", "/example/zone/", kind="zone", kind_label="zone")),
                readout=True,
                tip="Locked to an example digest",
            ),
            Cell(
                piece=tables.Piece(
                    Partial.READING_AGE, {"at": DRAWN_AT - timedelta(days=1)}, words="Last read a day ago"
                )
            ),
            Cell(amount=Decimal(3)),
            Cell.toned("Update", "attention", icon="deploy", tip="1.4.2"),
            Cell(
                "an example note",
                muted=True,
                tip="What the note says in full",
                parts=Listed(
                    Cell("…1234", muted=True, aloud="ending in 1234", data={"example": "digits"}), join="spaced"
                ),
            ),
        ),
        id="example-host-04",
        data={"example": "host-04"},
        mark=RowMark("/example/pin/", True, "example-host-04", "favorites"),
        order=RowOrder("/example/move/", "example-host-04", True, False),
        asks=(Ask("Example read", "/example/read/", compact=True),),
    )
    return DataTable(
        "Example kinds",
        (
            Field("Name"),
            Field("User", css="optional-col"),
            Field("Time", css="date-col key-col"),
            Field("Cost", kind="numeric"),
            Field("State", kind="status"),
            Field("Note"),
        ),
        groups=(
            tables.Group(
                "Example group",
                (head, row("example-host-02", folded="example-fold"), rest, blank, marked),
                counted=True,
                id="example-group",
                data={"example": "group"},
            ),
        ),
        footer=tables.Row((Cell("Total", name=True), Cell(), Cell(), Cell(amount=Decimal(39)), Cell(), Cell())),
        region={"pane": True},
    )


def _queue_kind() -> DataTable:
    """Rows as the queue reads them: a title, its urgency's mark, which only a
    screen reader hears unless serious, and what it means cut to the line
    until the row opens; open, what was read, what to do and where to look,
    each a declared part."""

    from hq.platform.application.decisions import decision
    from hq.platform.application.pieces import Partial
    from hq.platform.core.included_queue import ICON_LINKS, INSIGHT_FACTS, OPERATOR_STEPS
    from hq.platform.core.part_examples.records import ICON_LINKS as LINKS, INSIGHT_FACTS as READ, opened_problems

    def piece(part: Part, **given: Any) -> Cell:
        # Each says on its line what it is about, so its line says something.
        return Cell(piece=tables.Piece(Partial(part.partial), given, words=part.about))

    def row(item: dict[str, Any]) -> tables.Row:
        css = "is-mark" if item["status"] == "serious" else "is-mark visually-hidden"
        mark = Cell.toned(item["urgency"], item["status"], css=css)
        gist = Cell(item["detail"], shows="gist", data={"example": "gist"})
        pieces = (
            piece(INSIGHT_FACTS, **READ.given()),
            piece(OPERATOR_STEPS, steps=item["steps"]),
            piece(ICON_LINKS, **LINKS.given()),
        )
        title = Cell(
            item["label"], "/example/", parts=Listed(mark, gist, join="spaced"), below=(tables.Below("", pieces),)
        )
        return tables.Row((title,))

    return DataTable("Example queue", (Field("Item"),), tuple(row(decision(each)) for each in opened_problems()))


def _identifiers() -> DataTable:
    """Names beside a column of words that takes the room: hosts, hyphenated,
    several to a cell, a dotted grant in code, and a sentence that names a
    directive. Each is whole while its column's share holds it."""

    return DataTable(
        "Example identifiers",
        (Field("Connection"), Field("Reaches"), Field("Grant"), Field("Note", css="key-col")),
        tuple(
            tables.Row(
                (
                    Cell(name, f"/example/{at}/", name=True),
                    Cell(
                        "example-host-01",
                        "/example/host/",
                        parts=Listed(
                            *(
                                Cell(host, f"/example/{host}/")
                                for host in (
                                    "example-lab-server",
                                    "ex-cloud-edge-01",
                                    "example-edge-02",
                                    "example-nas-01",
                                )
                            )
                        ),
                    ),
                    Cell("example.read", readout=True),
                    Cell(
                        "An example policy refused a script that broke its require-trusted-types-for. "
                        "directive, as an example sentence long enough to take the room it is offered.",
                        role="prose",
                    ),
                )
            )
            for at, name in enumerate(("Example API", "Example tailnet"))
        ),
    )


def _long_identifiers() -> DataTable:
    """Image references longer than a line of words naming each row, beside
    the words of the host each runs on and its state."""

    return table(
        "Example images",
        (
            Field("Image", kind="identifier"),
            Field("Runs as", css="key-col"),
            Field("State", kind="status"),
        ),
        (
            Cell(
                "registry.example.net/example-builds/example-automation-server:2026.11.3-example2404-ls45", readout=True
            ),
            "example-automation on example-host-01",
            "Running",
        ),
        (
            Cell("ghcr.io/example-app/example-server:v1.120.0", readout=True),
            "example-server on example-host-01",
            "Stopped",
        ),
    )


def _short_list() -> DataTable:
    """Records that speak for themselves: one with what is said of it, its
    state and its presses, a thing HQ links with a long name, one leaving HQ,
    one with no page, and one found by its own words."""

    def press(label: str, **given: Any) -> PageAction:
        return PageAction._built(label=label, url="/example/group/", method="post", **given)

    document = "An example document with a title long enough to wrap"
    presses = (press("↓", sends={"action": "down"}, title="Move down"), press("Remove", danger=True))
    found = Found((("Runs the nightly ", False), ("backup", True), ("s for example-host-one.", False)))
    return short_list(
        "Example records",
        (
            tables.Row(
                (
                    Cell("Example checking", "/example/checking/").beside(
                        "Example bank", Phrase("Needs review", Tone.ATTENTION)
                    ),
                    Cell("2 example accounts"),
                ),
                actions=presses,
            ),
            (Cell.of(EntityLink(document, "/example/document/", kind="document")), date(2026, 11, 2)),
            (Cell("Example docs").leading_to("https://example.com/"), "An example note"),
            (Cell("Example connection").beside("Reads the example store", Cell.chip("Reads accounts")),),
            (Cell("Example backup host", "/example/host/", lines=quiet(found)), date(2026, 11, 3)),
        ),
    )


def _runs(label: str, headings: tuple[str, str], rows: dict[str, tuple[Cell, ...]]) -> DataTable:
    """A table whose second column runs each row's parts as far as its line holds."""

    columns = (Field(headings[0], kind="identifier"), Field(headings[1]))
    drawn = tuple(tables.Row((Cell(name), Cell(fit=True, parts=Listed(*parts)))) for name, parts in rows.items())
    return DataTable(label, columns, drawn)


DATA_TABLE_STATES = {
    # Every kind of absence, each saying why, beside cells that hold values.
    "absent": Example("{% data_table table %}", context=lambda: {"table": absences()}),
    "kinds": Example("{% data_table table %}", context=lambda: {"table": _every_kind()}),
    "queue": Example("{% data_table table %}", context=lambda: {"table": _queue_kind()}),
    # Hosts in a column as narrow as the words beside it leave it, a dotted
    # grant and a directive in a sentence.
    "identifiers": Example("{% data_table table %}", context=lambda: {"table": _identifiers()}),
    # A name longer than a line of words, which a narrow box gives the row's
    # width, each other column on a line of its own beneath it.
    "long-identifiers": Example("{% data_table table %}", context=lambda: {"table": _long_identifiers()}),
    # A statement true of every row, beneath them once.
    "note": Example(
        "{% data_table table %}",
        context=lambda: {"table": _hosts(note="Each cost is the example host's monthly bill, before tax.")},
    ),
    # A state every row shares, said once above them, its column gone.
    "shared": Example("{% data_table table %}", context=lambda: {"table": _hosts(away="")}),
    # Each column as wide as its values, the room past them at the row's end.
    "packed": Example("{% data_table table %}", context=lambda: {"table": _hosts(packed=True)}),
    # A column of meters, each saying its label, so the column stands.
    "meter": Example("{% data_table table %}", context=lambda: {"table": _requirements()}),
    "short-list": Example(
        '{% section "Example records" %}{% data_table table %}{% endsection %}',
        context=lambda: {"table": _short_list()},
    ),
    # What is due, more than one column holds on a wide screen.
    "horizon": Example(
        "{% page_sections ahead %}",
        context=lambda: {
            "ahead": (
                horizon(
                    "Example horizon",
                    (
                        due(date(2026, 1, 5), "Example renewal", "/example/renewal/"),
                        due(
                            date(2026, 1, 19),
                            "Example certificate with a name long enough to wrap",
                            detail="example-host-01.example.com",
                            state=Phrase("Due soon", Tone.ATTENTION),
                        ),
                        due(date(2026, 2, 2), "Example review", detail="Every quarter"),
                        due(date(2026, 3, 16), "Example payment", state=Phrase("Overdue", Tone.SERIOUS)),
                    ),
                ),
            )
        },
    ),
    # A run of parts in a cell (``Cell(fit=True)``): four that all show, two, and nine.
    "runs": Example(
        '{% section "Example stacks" %}{% data_table table %}{% endsection %}',
        context=lambda: {
            "table": _runs(
                "Example stacks",
                ("Name", "Parts"),
                {
                    "example-01": tuple(map(Cell.chip, ("Debian", "systemd", "Caddy", "Tailscale"))),
                    "example-02": tuple(map(Cell.chip, ("Django", "SQLite"))),
                    "example-03": tuple(Cell.chip(f"example-part-{at:02}") for at in range(1, 10)),
                },
            )
        },
    ),
    # A run of readouts, two and four, the rest past the first three on the open line.
    "runs-read": Example(
        '{% section "Example reads" %}{% data_table table %}{% endsection %}',
        context=lambda: {
            "table": _runs(
                "Example reads",
                ("Connection", "Reads"),
                {
                    "example-main": tuple(Cell(read, readout=True) for read in ("example.read", "example.list")),
                    "example-admin": tuple(
                        Cell(read, readout=True)
                        for read in ("example.read", "example.write", "example.admin", "example.audit")
                    ),
                },
            )
        },
    ),
}


DOT = Example("{{ count }}{% dot %}{{ age }}", context={"count": "3 example hosts", "age": "2 days ago"})
# Marks after a linked name and a bare one, in a line as narrow as its
# longest word, so every place it may break, breaks: each stays on its part's line.
DOT_STATES = {
    "after-a-name": Example(
        '<p style="inline-size: min-content">From {% entity "machine"|entity_of:name %}{% dot %}{{ name }}{% dot %}'
        "{{ age }}</p>",
        context={"name": "example-host-01", "age": "2 days ago"},
    ),
}
ARROW_STATES = {
    "in-a-narrow-line": Example(
        '<p style="inline-size: min-content">Each example host: <a href="/example/">all of them{% arrow %}</a></p>'
    ),
}


ENTITY = Example('{% entity "machine"|entity_of:name %}', context={"name": "example-host-01"})
# A name led by quiet words, in a line too narrow for both: the words go to
# the next line with the name rather than end a line alone.
ENTITY_STATES = {
    "led": Example(
        '<p style="inline-size: 14rem">Built from an example source '
        '{% entity "machine"|entity_of:name lead="on" %}</p>',
        context={"name": "example-host-01"},
    ),
    # A link whose words end on a mark the loader holds to the value before
    # it, in a line too narrow for the link: the mark keeps the value's line,
    # its glyph clear of the link's line and heard in the link's name.
    "closing-mark": Example(
        '<p style="inline-size: 9rem">Example runs: <a href="/example/">Run{% dot %}1.7 mi ({{ state }})</a></p>',
        context={"state": "done"},
    ),
}


PRESENT = Example(
    "{% present repo.release %}<code>{{ repo.release }}</code>{% endpresent %}", context={"repo": {"release": "v1.4.2"}}
)
PRESENT_STATES = {
    # A value that is not there is the one missing mark; a zero is a value.
    "missing": Example(PRESENT.template, context={"repo": {"release": ""}}),
    "zero": Example(PRESENT.template, context={"repo": {"release": 0}}),
}


PAGE_MAIN = Example("{% page_main %}<h1>Example page</h1><p>An example line.</p>{% endpage_main %}", frame="main")


ROW_TOGGLE = Example(
    "{% data_table table %}",
    context=lambda: {
        "table": DataTable(
            "Example toggles",
            (Field("Host"),),
            (tables.Row((Cell("example-host-01", lines=(Cell("An example note", shows="more"),)),)),),
            headed=False,
        )
    },
)
