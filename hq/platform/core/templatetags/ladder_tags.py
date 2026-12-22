"""The check ladder: checks read down one after another, each a rung that
is met, unmet or unavailable (``checks.Standing``), and opens to say why:
the connection panel's path to HQ, and inside each of its hops the checks it
rests on."""

from typing import Any

from django import template

from hq.platform.application.checks import Standing
from hq.platform.application.page_parts import html_attributes
from hq.platform.application.standards import CheckResult
from hq.platform.application.status_pill import tone_class
from hq.platform.core.part_examples import tags
from hq.platform.core.template_parts import Option, Part, Purpose, slotted
from hq.platform.core.templatetags.icon_tags import drawn
from hq.platform.core.templatetags.list_tags import LIST

register = template.Library()


def rung_frame(_name: str, given: dict[str, Any]) -> dict[str, Any]:
    """What a rung's partial draws from what a page gave: a check's ``result``
    standing and toned as the result is, or a stop's standing, unavailable
    unless given or the stop is one no check reads (an ``icon`` and no state),
    and its disclosure's attributes, opened when ``open`` and each ``data_*``
    option. A result says its own standing, so it takes no ``state``."""

    result, icon = given["result"] or None, given["icon"] or ""
    if result is not None and not isinstance(result, CheckResult):
        raise TypeError(f"check_rung's result is a CheckResult, not {type(result).__name__}")
    if result is not None and (given["state"] or icon):
        raise ValueError("check_rung's result says how it stands, so it takes no state= or icon=")
    state = result.reading.standing if result else Standing(given["state"]) if given["state"] else None
    if state is None and not icon:
        state = Standing.UNAVAILABLE
    return {
        "result": result,
        "state": state or "",
        "tone": tone_class(result.tone if result else state.tone if state else ""),
        "icon": icon,
        "kind": given["kind"] or "",
        "attributes": html_attributes(
            {"open": bool(given["open"])}
            | {option.replace("_", "-"): value for option, value in given.items() if option.startswith("data_")}
        ),
    }


slotted(
    Part(
        purpose=Purpose.PROBLEMS,
        name="check_ladder",
        rules="""
        **Checks read down a ladder.** `{% check_ladder %}` draws checks one after another, each a `{%
        check_rung %}`. A check's result is `{% check_rung result=result %}`, a `CheckResult` whole: its
        tick and tone are the result's, its summary says the check and the evidence it was read from, a
        few words, and it opens to why it stands so, what each count names, the rules behind it and what
        would let HQ read it. A rung that is no check's result, a stop of a route, holds its tick for how
        it stands (`state`: met, unmet, or unavailable when not read), its `kind`, its statement, a `more`
        part saying what opening it shows, and the `body` part it opens to. `route=True` draws the rungs
        as the stops of a route, the connection panel's path to HQ, and a ladder inside a rung's body
        draws its checks as rows of it.

        **A route reads in one direction.** A route is one surface, each stop on one line with its mark
        on the line; a stop no check reads draws what it is (its rung's `icon`), untoned, in place of the
        tick. It runs across its box, one equal column a stop, while no stop is open and each has room,
        and down it otherwise; it never wraps onto a second row. Its line runs from the first stop's mark
        to the last one's, with any stop opened. A check names what it was read from right after its
        statement, or under it where the line is full, and that evidence is shown at every width.
        *Gate:* the survey's `summaries hiding`.
        """,
        example='{% check_ladder route=True %}{% check_rung state="met" kind="Device" %}example-laptop{% body %}<p>Example HQ confirmed this example device.</p>{% endcheck_rung %}{% endcheck_ladder %}',
        classes=("check-ladder", "is-route"),
        partial="partials/_check_ladder.html",
        about="Checks read down one after another, each a `{% check_rung %}` opening to say why it stands as it does.",
        options={
            "route": Option(about="The stops of a route, from where a request starts to where it ends, on one line.")
        },
        states=tags.CHECK_LADDER_STATES,
    ),
    library=register,
)
CHECK_RUNG = Part(
    purpose=Purpose.PROBLEMS,
    name="check_rung",
    example=tags.CHECK_RUNG,
    classes=(
        *("ladder-body", "ladder-check", "ladder-detail", "ladder-evidence", "ladder-kind", "ladder-mark"),
        *("ladder-more", "ladder-rung", "ladder-statement"),
    ),
    partial="partials/_check_rung.html",
    # The statement and its detail are the list's dot run, as spans.
    draws=(LIST,),
    about=(
        "One rung of a `{% check_ladder %}`: a check's result, its tick, its check and evidence, opening to "
        "why it stands so; or a stop, its tick, its statement with any `detail` part and its `more` part, "
        "opening to its `body` part, which holds any link to what it is about."
    ),
    parts=("content", "detail", "more", "body"),
    options={
        "result": Option(about="A check's result (`standards.CheckResult`), which the rung says whole."),
        "state": Option(choices=("", *Standing), about="How a stop stands, unavailable when not read."),
        "kind": Option(about="What kind of check it is."),
        "icon": Option(
            reads=drawn, about="On a route, a stop no check reads: what it is, drawn untoned in place of the tick."
        ),
        "open": Option(about="Drawn opened."),
    },
    data=True,
    bare_with="result",
    shape=rung_frame,
)
slotted(CHECK_RUNG, library=register)
