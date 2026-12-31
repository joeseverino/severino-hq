"""The shared parts a template includes by path that offer what a reader
can do: an ask, a page's action, the gap where a change cannot be offered,
and a held request's card with its decisions."""

from hq.platform.core.part_examples import pages, tags, work
from hq.platform.core.template_parts import Purpose, included as _part

ASK = _part(
    "ask",
    "A do-this-now control and how its work stands, from `hq_sdk.outbound.ask`.",
    purpose=Purpose.CONTROLS,
    rules="""
    A button that starts work which outlives the request is this part, from an `Ask`
    (`hq/platform/application/asks.py`). It stands wherever a `PageAction` does.

    - It posts to a view that declares only what it asks (`asks.AskMixin`). The view runs the work's
      capability, which answers `asks.Asked`, and answers at once with the page the press was on.
    - `Ask.follows` names the read set the control is drawn again from. No script keeps a timer for it.
    - When the work ends, the part of the page `refresh` selects is swapped in place, or the page's
      content without one.
    - A wait ends. A read nobody answered within its request's life (`read_request_lifetime`) stands
      failed (`Standing.until`), saying who did not answer.
    - A failure is said where it was asked, and links to the work's page where it has one
      (`Standing.url`).
    - A sentence says what the state's word cannot: what the work waits on, or why it failed.
    - In a table's row the note is heard, and shown on the line the row opens to. A head and a list of
      steps say where the ask is with `stands` (`head`, `menu`, `step`).

    **A refusal is said once, in its press's panel.** The button is dimmed, and the word after it
    ("Blocked") opens the sentence. Presses of one row refused for one reason stand together before one
    word (`pages.refused_once`). No page draws the reason again as a line, a paragraph or a control of
    its own. Where the part around it says why (a step's sentence, a notice), `said_by` names those
    words and no word follows.
    """,
    example=pages.ASK,
    states=pages.ASK_STATES,
)
PAGE_ACTION = _part(
    "page_action",
    "One control of a page or a row, from a `PageAction`, drawn by `{% button %}`; an ask, from an `Ask`.",
    purpose=Purpose.CONTROLS,
    pieces=("partials/_action_links.html",),
    rules="""
    A page's action is `{% include "partials/_page_action.html" with action=... %}`, and a run of an
    item's actions is `partials/_action_links.html` with `actions=`.

    - `extra` adds looks. `heard` and `stands` are a head's, which draws a control beside its title and
      again in its menu.
    - `_action_links.html` leaves out one that leads only to the view it is on (`remedies`). A box
      around them asks that first, so it is drawn only around a control.
    - A refused one (`PageAction.refusal`) is an ask held back (`PageAction.asked`), never a link or a
      form. It says why as every ask does.
    - One that names the view it is drawn on is that view's state, never a link to itself, unless it
      opens a dialog.
    """,
    example=tags.PAGE_ACTION,
    states=tags.PAGE_ACTION_STATES,
)
RUN_EVIDENCE = _part(
    "run_evidence",
    "What a run of automation shows for itself, from a `run_evidence.RunEvidence` or a run's record.",
    purpose=Purpose.CONTROLS,
    rules="""
    What a run of automation shows for itself is its row's `evidence` (`Row(evidence=)`): its machines,
    its correlation id, its lease while a worker holds it, and each task's outcome. Every page that
    lists runs draws it alike. A section shows it only to a reader who may open Runs.
    """,
    example=work.RUN_EVIDENCE,
)
