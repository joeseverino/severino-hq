"""The shared parts a template includes by path that say what waits on the
operator: Notifications, and the pieces a row of it draws on its open line, each
a table's cell can draw as a ``Piece``."""

from hq.platform.application.pieces import Partial
from hq.platform.core.part_examples import records
from hq.platform.core.template_parts import Part, Purpose, included as _part

NOTIFICATIONS = _part(
    "notifications",
    "What waits on the operator, each row what wants doing and why, or that nothing does.",
    purpose=Purpose.RECORDS,
    rules="""
    Every list of problems is drawn by this part from one projection
    (`hq/platform/application/decisions.py`), as one declared table (`notification_table`): the
    Notifications page, the findings page, the dashboard's short list, a thing's problems and a domain's
    own.

    **A row says what is wrong and holds what fixes it.** It reads in this order, its presses last:

    - Its title says what is wrong and links to the thing it is about, whose name leads it. On that
      thing's own page it leaves the name out (`Finding.claim`).
    - A row of work says who asked and how its step stands. Any other says "Urgent" when it is, and no
      heading says so already.
    - Its gist (`Finding.gist`) is the one or two facts that answer the title: a version, a count, an
      error, when. It never says why the rule matters, and is empty where the title says it all.
    - The age of its reading follows only once out of date (`Finding.observed_at`). Its owner then says
      what was read in the past tense, as a notice. Since when (`Finding.since`) is said in the origin
      panel, never on the row.
    - Its presses each run a command, and at most one is primary. The owner's named page is a button
      only where no press would run. A playbook that only looks is a link in the open line. A row whose
      only step is a command run by hand copies it (`PageAction.copy`).
    - A refused press stays, dimmed, and its Blocked word opens why. Dismiss or Restore is the last
      control.

    **The open row holds the rest:** what was read (`Finding.evidence`), what to do, why HQ would refuse
    its press, the pages that help (`Finding.offers`) and its area. It repeats no value the row's line
    says, never emits a fact that only says nothing is wrong, and on its subject's own page leaves out
    the links that page draws (`Finding.own_pages`). A step is read here, never as the words of a link
    to somewhere it is not done (`findings.told.told_to`).

    **Notifications refresh from the top.** No row reads its own subject again. One Refresh in the
    section's aside reads what every row rests on (`Finding.read_now`).

    **A family folds.** Several open items of one rule are one row: how bad, what kind, how many. It can
    be dismissed whole, and offers the press its items share, or one press that runs each item's own
    ("Approve 4", `writes.PressEach`). An item that waits on a decision is never folded. The findings
    page folds nothing.

    **An item is open until its owner stops raising it.** Looking at one closes nothing. Dismissing it
    takes it out of the reader's list and counts, and it comes back when it gets worse, grows, or is
    raised again after clearing. An open problem stays on its record's page.

    - A held request (`Finding.held`) is approved or rejected, never dismissed
      (`notifications.sortable`). Nor is a row whose work is under way.
    - Each reader is offered only the decisions they may take (`approvals.offers`). One the request's
      state refuses now is a refused press. One they may never take is left out, with why among the
      row's facts.
    - The header and the dashboard count what waits on the reader (`notifications.count_waiting`): held
      requests, what they can act on and work that failed. Work that waits, runs or ended well is not
      counted.

    **A notice is not something to do.** `Finding(notice=Notice(day))` reports what happened, was
    measured or is advised, and names the occurrence it tells of. It stands under No action needed, out
    of every count. A dismissed one returns only when that occurrence moves.

    **The Notifications page is grouped by what each item asks** (`decisions.doing`, from the item's own
    presses, hold and wait): the urgent first, then Approvals, To do, Waiting and Done. No action needed
    and Dismissed follow. Filters that match nothing never say nothing is wrong.

    **The dashboard draws a short cut** (`notifications.at_a_glance`): the held requests, what else is
    the reader's to approve and the work they set going, at any length. The rest of what the head counts
    follows while the whole is three or fewer, then a link to how many more there are.
    """,
    example=records.NOTIFICATIONS,
    states=records.NOTIFICATIONS_STATES,
)
ORIGIN_PANEL = Part(
    purpose=Purpose.PROBLEMS,
    name="",
    partial=Partial.ORIGIN_PANEL,
    about="What raised a notification, in the panel its row opens: why, what raised it, and how old its reading is.",
    example=records.ORIGIN_PANEL,
    rules="""
    A page holds one panel, which a Cmd- or Ctrl-click on a row opens. It asks the item's own address
    (`notification_origin`) what to say. A row whose item is in nobody's notifications carries this part
    itself.
    """,
)
INSIGHT_FACTS = Part(
    purpose=Purpose.PROBLEMS,
    name="",
    partial=Partial.INSIGHT_FACTS,
    about="What was read that shows a problem, `facts`: each label once, with every value it was given.",
    example=records.INSIGHT_FACTS,
    rules="""
    A value that names a record is its link: its owner hands the record as the link builder answers for
    it (`("Machine", entity_link("machine", name))`, a `Fact`), never its name alone. Text is never a
    link, a web address included.
    """,
)
OPERATOR_STEPS = Part(
    purpose=Purpose.PROBLEMS,
    name="",
    partial=Partial.OPERATOR_STEPS,
    about="What an operator does about a problem, `steps`: numbered, each a command or words with its notes.",
    example=records.OPERATOR_STEPS,
)
ICON_LINKS = Part(
    purpose=Purpose.PROBLEMS,
    name="",
    partial=Partial.ICON_LINKS,
    about="The pages that help look into a problem, `links`: each its words, one HQ draws an icon for opening with it.",
    example=records.ICON_LINKS,
    states=records.ICON_LINKS_STATES,
    rules="""
    A run of links on one line, each of words that say what it opens: a thing's page is "Open" and its
    name (`action_links.open_link`). An icon never stands in for the words.
    """,
)
