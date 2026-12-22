"""The shared parts a template includes by path that offer what a reader
can do: an ask, a page's action, the gap where a change cannot be offered,
and a held request's card with its decisions."""

from hq.platform.core.part_examples import pages, tags, work
from hq.platform.core.template_parts import Purpose, included as _part

ASK = _part(
    "ask",
    "A do-this-now control and how its work stands, from `hq_sdk.outbound.ask`.",
    *("ask", "ask-elapsed", "ask-in-head", "ask-in-menu", "ask-note", "ask-said"),
    *("ask-sentence", "ask-why", "ask-word", "is-refused"),
    purpose=Purpose.CONTROLS,
    public=True,
    rules="""
    **Asked-for work is an ask.** A button that starts work which outlives the request is this part,
    from an `Ask` (`hq/platform/application/asks.py`). It stands where a `PageAction` does, in a page
    or panel head. In a body or panel its note takes a line of its own under the row its button stands
    in, reserved before anything is said. In a page's head it takes no room: the head's reading line
    ("Last read …", `partials/_reading_age.html`) says it, over the words the server drew there, which
    keep their room. Under way that is "Refreshing…" for any work; a failure's sentence is cut to the
    line, whole in its title. The note is then heard and not seen, and once the work lands the head is
    drawn again, its line saying the new reading's age. A head with no reading line says it on one
    line in the gap beneath the head, as wide as the head, cut there and whole in its title. A refused
    one stands as it does everywhere (below). Its copy in
    the head's menu says nothing until there is something to say, then says it at the menu's inset. The
    head tells the two apart by `stands` (`head`, `menu`), the one way a place restyles an ask. Beside a
    section's heading (a queue's Refresh) it says it on its button's line, before the button.

    **A wait ends.** A read asked of the controller waits as long as a read request lives
    (`read_request_lifetime`). Its standing carries that end (`Standing.until`), the control asks for
    itself again then (`data-fragment-until`), and a read nobody answered by it stands failed, saying
    who did not answer, until it is asked again or the controller's next read settles it. A failure whose
    work has a page of its own (`Standing.url`) links its sentence there. Nothing counts up for good.

    Pressing it posts to a view that declares only what it asks (`asks.AskMixin`): the request runs
    the work's capability, stores the ask and answers at once with the page it was pressed on, which
    draws the control from what is stored. Work refused, or failed as it was asked, which nothing
    stores, is answered with its sentence, and the control says it as failed work. Every capability an
    ask runs answers `asks.Asked` (its standing and what asking did), so the view reads the answer and
    words nothing of its own.

    While its work is live the control is a region of its page, found by its id and asked for again
    when the live stream says the set it is drawn from changed (`Ask.follows`, `core.live`). No script
    keeps a timer for it: while no stream is open, fragment.js's one loop asks every live region again
    each time it tries the stream.

    - The note beside the button is a live region (`role="status"`) that changes only when the state
      does. The elapsed time ticks next to it outside the region, so nothing is read out every second.
    - While its own work is live the button is `aria-disabled`, not disabled: it keeps the focus the
      operator just gave it and ignores a second press.
    - When the work ends, the part of the page named by the ask's `refresh` selector is fetched again
      and swapped in place; without one, the page's content (`#content`, a region of its own). Only if
      that cannot be had does the page load again, though never while the operator is using it and
      never twice running; then it offers the reading as a link.
    - A failure is said in the note, where it was asked.
    - A refused control is described by what says why (`aria-describedby`): its note, which takes
      the id a refused ask, following no work, has no use for, or the words of the part drawing it
      (`said_by`, a step's sentence, a notice), where it draws no note.

    In a table's row the note takes no line: it is heard alone, saying the state's word ("Waiting",
    "Failed"), and the button says the state in its own box, busy while the work is live and, once it
    failed, edged in the failure's tone with a dot at its corner, so the row neither grows nor moves.
    The sentence is the button's title, and the line the row opens to says the word and the sentence
    under the button's label, so a reader with no title to hover still reads why.

    **A refusal is said once, in its press's panel.** A refused one's note never changes, so wherever
    it stands (a head, its menu, a step's line, a cell) its word ("Blocked") follows the button on the
    button's line, a press of which opens the sentence as a panel hanging from it, as a menu's does. No
    page draws the reason again as a line, a paragraph or a control of its own. *Gate:* the survey's
    `refused presses saying why`, on every page and catalog entry it reads.

    Each thing is said once. A sentence that only says the state's word again ("Waiting" and
    "Waiting…") is dropped where every standing is made (`asks.Standing`), so the word stands alone,
    in a cell and beside a head's button alike, and the row opens no line for it. A sentence earns its
    place by saying what the word cannot: what the work waits on, or why it failed.

    Without script the same button is a form post back to the page, which draws the control from what
    is stored. So a page loaded while the work is live says so and follows it.

    A job's panel (`_job_progress.html`) and the readings a page asks for when it opens
    (`_visit_refresh.html`, answered alone by `control_plane:visit`) are the same ask drawn
    differently; one behavior in `ask.js` lands all three. *Gates:*
    `FragmentBrowserTests.test_a_pages_ask_outlives_the_swap`; `PressedRefreshBrowserTests`;
    `ComponentLayoutTests.test_a_rows_ask_says_its_sentence_on_the_line_its_row_opens_to`;
    `hq/platform/core/tests/test_action_budgets.py`.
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
    item's actions (`ActionLink`s) is `partials/_action_links.html` with
    `actions=`, which leaves out a way that leads only to the view it is drawn on (`remedies`), so a box
    around them asks it first and is drawn only around a control. `extra` adds looks: a head draws a
    control twice, beside its title and in its menu, and both are the same control. `heard` marks the
    copy beside the title, whose ask is heard there and seen on the head's reading line, and `stands`
    passes where the head draws it to the ask (`head`, `menu`).

    A refused one (`PageAction.refusal`), by any method, is never a link or a form: it is an ask held
    back (`PageAction.asked`), which keeps its focus (`aria-disabled`) and says why where it stands: the
    word after it, which opens the sentence as its panel (and in a row whose controls have a cell of their
    own, the line the row opens to), or,
    `said_by`, the notice that draws it, whose own sentence is the reason, so a reason is said once and
    never in a title alone. One that names the view it is
    drawn on (a switch between views) is that view's state, `aria-current`, never a link to itself,
    unless it opens a dialog: then it is the dialog's one way in. A POST one is the button's `offer`,
    which sends what it carries.
    """,
    example=tags.PAGE_ACTION,
    states=tags.PAGE_ACTION_STATES,
)
WRITE_GAP = _part(
    "write_gap",
    "What stands where a change would be offered when its connection cannot make it, from a `WriteGap`.",
    purpose=Purpose.CONTROLS,
    rules="""
    A form or a row that would offer a change its connection cannot make offers this instead: what the change
    needs, linked to the setup step that gives it (`data-write-gap`), and the whole reason in words
    after it, never in a title. A row draws it through `Row(gap=)`, its reason on the line the row opens
    to, and a form through its `gap`, in its verb's place. A page's head draws no gap: its refused
    verbs say the reason in their panels.
    """,
    example=tags.WRITE_GAP,
    states=tags.WRITE_GAP_STATES,
)
APPROVAL_CARD = _part(
    "approval_card",
    "A held request, from `approvals.review()`: what was asked, its facts, its change and its decisions.",
    purpose=Purpose.CONTROLS,
    rules="""
    Its heading is Decision, with the edge of its tone while it waits, since the page it stands on is
    titled by what was asked and where (`approval_review.title`). A warning no row
    of the change carries stands above the change, whose rows stand in the card with no head of their
    own (`{% change_table section=False %}`). A change that compares says its state once, under its
    Status: what approving would do while it waits; once approved, how the work its call queued stands
    (`approval_review.work`), its kind of change once that work is done; else how the request ended
    (`approval_review.settled`). Its facts follow: who asked and when, who settled it and when (or when
    it expires), the reason it was asked, the note its decider wrote, why its reader may take no decision, what
    waiting elsewhere would end it (`entry.ends`) and the record it applies to. A change that only lists
    what it sends (a run's parameters) has no Status: how its work stands is its Run fact, linked to the
    run (`entry.run_fact`, `approval_review.following`). Its buttons come last: the decisions its reader may
    take (`entry.offer`), one its request's state refuses now (a run in its way, its subject moved, its
    asker stopped) drawn refused, its panel saying why, or once approved the run's, opening it where no Run fact does and cancelling it
    while nothing has taken it (`entry.run`); its page draws the card again as that work moves, until it
    ends. The card is a section that fits what it holds (`{% section fits=True %}`), so a long title or a
    table of many values wraps inside the frame.
    """,
    example=tags.APPROVAL_CARD,
    states=tags.APPROVAL_CARD_STATES,
)

RUN_EVIDENCE = _part(
    "run_evidence",
    "What a run of automation shows for itself, from a `run_evidence.RunEvidence` or a run's record.",
    purpose=Purpose.CONTROLS,
    rules="""
    What a run of automation shows for itself is a declared row's `evidence` (`Row(evidence=)`), which its open
    line lists. That is its machines, its correlation id, its lease while a worker holds it, and
    each task's outcome, each under its label. Runs draws it in a
    run's row, and a section's rows draw it through `ServiceSection.below`, so a machine's page and
    a playbook's page show a run as Runs does. A run's own page draws the same pieces as its facts
    (`run_pages.pieces`). A section shows it only to a reader who may open Runs
    (`service_context.recent_work`). A section's rows end with what may be done to each record
    through `ServiceSection.actions`, drawn as a row's actions as Runs draws a run's Cancel
    button (`work_runs.cancel_action`); a section none of whose rows has one draws no column
    for them.
    """,
    example=work.RUN_EVIDENCE,
)
