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
    **A notification row says what is wrong and holds what fixes it.** Every list of problems is drawn by it, so every row's urgency, words and
    buttons share one edge. The Notifications page, the findings page, the dashboard's short list, a thing's
    problems, the checks a subject does not meet, the steps a request contradicts and a domain's own
    list all use one projection (`hq/platform/application/decisions.py`). They draw it as
    one declared table (its rows `notification_table`). A row is a table row as any other: its words in the cell that names
    it, what it offers in its actions (`Row(actions=)`), so it stands at the table's own density and gives way
    as every table does. It reads, in order:

    - its line (`row-line`), which holds all the row says, its presses last: no word of a row is
      drawn after a press, at any width. The line breaks only before what does not fit, and its
      lines stand one gap apart in every row. In a narrow box what follows the title stands beside it
      only where all of it fits, and otherwise under it, from the title's edge;
    - the title. It states what is wrong and links to the thing it is about, whose name leads it, but
      on that thing's own page, which names it already (`Finding.claim`). It is what a reader
      presses, so it leads; a group's heading, a family's name and their counts read above it. The
      domain that raised it is said in the row's open line, where no heading names it;
    - who asked, on a row of work, then its one mark: how its step stands (`standing`), or the word
      "Urgent" in its tone, only when it is urgent and no heading over it says so already
      (`notification_table._marked`). A row that needs attention carries no mark, its word kept for a screen
      reader. Under the title, it leads the line the phrase is on;
    - what HQ read of this one (`row-gist`, `Finding.gist`), quiet: a short sentence of the one or two
      facts that answer its title (a version, a count, an error, when), never why its rule matters,
      and nothing where the title says it all. At rest it takes two lines at most, at every width, and one
      longer than a line of words reads whole once its row's toggle opens it. A held request's says what is asked,
      the whole change its buttons decide one press away. A row of work (a workflow's instance, or
      one whose step stands somewhere) whose title links to the work's page has its phrase cut to
      the room left there, whole on that page; where not even a few words fit, the presses take the
      next line. Away from Notifications it folds nothing;
    - after the phrase, as its next words with no dot, once out of date, how old the reading it is drawn from is
      (`Finding.observed_at`). An out-of-date reading never asserts a live condition: its owner
      says what was read, in the past tense, as a notice. Since when (`Finding.since`) is said in
      the origin panel, never on the row;
    - buttons: its presses, each running its command, and a second only where it has two (a held
      request's Approve and Reject); the owner's named page is its button only where no press would
      run, and otherwise a link in its open line, as is a playbook that only looks into it: a read is
      never a button beside a press. A step you take is read in the open row, never as the words of
      a link to somewhere it is not done (`findings.told.told_to`). Where its only step is a command run by hand, its
      one control copies that command, in the copy's words (`PageAction.copy`). A family's row offers the press
      its items share; else, where two or more items each press one command at an address of its
      own, one press in that command's words and how many it runs ("Approve 4"), which runs each
      at the address drawn, as its own call (`writes.PressEach`); else none. A press its command
      would refuse now stays a dimmed button and says why in the panel its Blocked word opens, and is
      not counted in its family's; presses refused for one reason say it once, after the last of them. A playbook's press is offered only on a machine HQ runs
      playbooks on (`playbook_reach.logged_in`). At most one is primary. Where the reader sorts their own
      notifications, Dismiss or Restore is the last of them (`row_actions put_away=`).

    **Notifications refresh from the top.** No row reads its own subject again. The card that holds them
    draws one Refresh in its section's aside (`partials/_notifications.html#refresh`), beside a Dismiss
    all where there is one. It asks the controller to read what every row rests on
    (`Finding.read_now`) in one press (`notification_table.refresh`), and draws nothing where no row rests on
    a reading or its reader may not ask.

    Closed, a row is one line where its words fit. Everything taller is the row's `row-below`, opened
    by its toggle into the line beneath, from the title's edge to the table's. A row toggles only where
    opening it shows something more, or releases a cut meaning, and with no script every row shows all
    of it. The line beneath holds, in order:

    - what was read that shows it (`Finding.evidence`), each label once with its values beside it,
      a record linked to its page, and no value its line already says (`decisions._facts`), nor a
      value of measures its line gives each of; a fact that only says nothing is wrong ("Nothing
      serious") is never emitted;
    - what to do, where a command or an instruction is a step, one standing alone and several
      numbered, without the words a button beside it says. A command is `{% command text=... %}`;
    - why HQ would refuse its press now, where the button does not say it;
    - the pages that help look into it (`Finding.offers`), each in words, the map's opening
      with its icon; under a title that opens its subject's page, only those that page does not
      draw (`Finding.own_pages`): the map around it, what it affects, its own reads and the list
      of its kind are that page's;
    - the area it is in, where no heading names it.

    A Cmd- or Ctrl-click on a row opens what raised it, read
    from the code rather than written down. That is the finding rule, its severity and the line its
    detector is defined at, or the domain and key of anything else.

    A next step an owner names as a short label with a `url` is a link to that page; one it writes as
    a sentence is shown as a sentence. Each action renders once, by method and URL, through the
    page-action renderer and the shared POST form, and the transport keeps the owner's full workflow.
    Under Dismissed a row is its title and the way back; work that ended well is gone from every page
    once dismissed, and an open problem stays on its record's, with no second Dismiss. A row that says
    how its work stands says that alone, never its urgency too. A link to a row (`/notifications/#…`) lands on it
    open.

    Several findings of one rule, a family, fold under a row saying how bad, what kind
    and how many, which opens to their rows: on the Notifications page (`notification_table`) and
    wherever a thing's problems are drawn (`fold`). The findings page keeps each row its own, its
    filter being by rule.

    The dashboard reads, under the greeting, as notification rows (`glance`) under no heading of
    their own (`notifications.at_a_glance`): the held requests, everything else that is yours to
    approve and the work you set going, at any length, a row of work staying from the press until its
    outcome was shown, then the rest of what the head counts, the urgent first, while the whole is three
    or fewer. How many more there are stands under the rows, a link to their page, and is never one:
    a single row left out is drawn in that place. There a row is its title, what it
    means and its buttons, holding nothing beneath; its title opens the row on the page that shows the
    rest, steps included, or a held request's own page.

    **An item is open until its owner stops raising it.** Nobody closes one by looking at it. What a
    reader can do with one they are not acting on is dismiss it. It leaves their notifications and their
    counts, stays reachable in a fold below while its owner still raises it, and comes back on its own
    when it gets worse, grows, or is raised again after clearing (its `since` after the dismissal).
    The header and the dashboard count what waits on its reader (`notifications.count_waiting`): a
    request held for their decision, anything else they can act on, and work that failed. A row of
    work that waits its turn, runs or ended well is drawn and counted nowhere, so a dashboard whose
    rows only follow work says "Nothing to do.", and while that work is under way the counts follow
    it as its row does. One with only dismissed items says so and links
    to them, and never claims all is clear. A held request (`Finding.held`) is decided by
    its Approve or Reject, never dismissed: its row has no Dismiss and no mark hides it
    (`notifications.sortable`), as a row whose work is under way has none until that work ends. It is composed with no decision on it: each reader is offered only the
    decisions the rule that refuses them lets that reader take (`approvals.offers`): one the request's
    state refuses now is its refused press, whose panel says why, and one the reader may never take is
    left out, saying why among the row's facts.

    **A family folds.** A finding's family is its rule's title ("Image
    advisories"), in the words it would head a list with. Several open items of one family from one
    domain are one line in Notifications (how bad, what kind, how many), a row that opens to theirs, and
    can be dismissed whole. A family of one is the item alone, and what waits on a decision is never
    folded: each is a row of its own, read before it is approved.

    **Dismissing a row costs one write.** A row's button names the row itself (its revision
    and key), so dismissing or restoring one composes nothing. With script it happens in place, the
    row becoming one quiet line with the way back and the counts over it following. Only "all of
    these" asks the server what "these" are.

    **A notice is not something to do.** An owner marks an item a notice (`Finding(notice=Notice(day))`)
    when it reports something that happened, was measured or is advised, and there is nothing to
    resolve. It names the occurrence it tells of, such as the day of the last session. Notifications keeps
    notices in their own section, out of every count, and a dismissed notice is done with: it returns
    only when that occurrence moves. The line is drawn once (`notifications.split_waiting`) from what
    each item says of itself.

    **The Notifications page is grouped by what each item asks of its reader** (`decisions.doing`, read from
    the item's own presses, hold and wait, never its rule's fallback remedy): the urgent first,
    whatever they ask, then Run (a press HQ carries out), Approve (a held request or a press that
    approves a change), Yours (only the reader can do it, outside HQ) and Waiting (work under way, or
    a time it settles by itself, whatever it offers meanwhile), each headed by its short noun and count
    (`notifications.by_doing`), their order in Notifications kept within each. A refused press asks nothing, so
    its row is Yours, and a request decided elsewhere (a deploy held for its reviewer) is held, so
    Approve. No action needed, then Dismissed, follow as one list each. The machine reads carry the
    same class as `doing`. Filters that match nothing offer a way back; they never say
    that nothing is wrong.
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
    A page holds one panel, whatever its rows, which a Cmd- or Ctrl-click on a row
    opens under the row's title (app.js). What it says is asked of the item's own address
    (`notification_origin`) before it opens. A row whose item is in nobody's notifications (a check only its
    thing's page words, a step of the request) carries the same part itself.
    """,
)
INSIGHT_FACTS = Part(
    purpose=Purpose.PROBLEMS,
    name="",
    partial=Partial.INSIGHT_FACTS,
    about="What was read that shows a problem, `facts`: each label once, with every value it was given.",
    example=records.INSIGHT_FACTS,
    rules="""
    A value that names a record is its link: its owner hands the record as the link builder answers
    for it (`("Machine", entity_link("machine", name))`, a `Fact`), never its name alone, and it is
    drawn as every entity is, a page outside HQ with its arrow, its address held to `link_url`. Text
    is never a link, a web address included.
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
    A run of links on one line (`{% list kind="dots" %}`), each a link of words that says what it
    opens: a thing's page is "Open" and its name (`action_links.open_link`). An icon never stands in
    for the words, so every link is read and pressed alike and each stands on the line's one
    baseline, the dot between any two.
    """,
)
