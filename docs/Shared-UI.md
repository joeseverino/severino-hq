# Shared UI

What each shared part is for, what it takes, and the rules its caller keeps. The
component catalog draws each one's example and states. What a page is made of is in
[Plugins](Plugins.md#shared-ui-contract), and the rules that hold across parts in
[Design](Design.md).

`mise run fix:derived` writes this file from the `rules` each `Part` declares. Change
them there.

## Each part's rules

### Page frame

#### card

`{% card css="example" heading="example-heading" %}...{% endcard %}` frames what it encloses. No
template writes `class="card"` itself.

- It draws a section unless `element=` names an article, figure or div.
- `heading` is its heading's id, or `label` its name when it has no heading. `busy` marks content
  still coming.
- `alone` makes it the whole of a page outside the page frame, as the sign-in is.
- Each `data_*` option is a `data-` attribute, and True draws it bare. A state of the card is one of
  these, never a class written inside an `{% if %}`.
- The box around a band of facts is `{% card element="div" %}`.

#### headed

A part that draws its own title (a dialog, an insight card) wraps what it holds in `{% headed %}`,
so a section inside heads itself a level under that title. `{% headed top %}` starts from the top
level wherever the part stands, as a dialog does.

#### layout

A run of sibling sections or cards is one `{% layout %}`, the flow. It lays as many to a row as keep
a readable width, and four to six in even rows. No page writes a layout's class or an auto-fit grid
of its own (`lint:css`). An empty layout draws nothing.

- Members are drawn in the order written, which is also the order they are read aloud. Write wide
  ones first, so the short ones after them share rows.
- A table of four columns or more, or a fold, takes the whole row.
- `kind="split"` sets content beside a narrower companion while both stay readable. A run of
  sections in the companion is a flow with `aside=True`.
- `kind="row"` is a part's own line of small things.
- Sections a view declares are laid out by `{% page_sections %}`.

#### live_region

Writes the `data-fragment-live` of a region drawn by hand, for a set `derived_inputs` declares.
`until` is the seconds until the region reads otherwise with no change to hear (`Standing.left`),
when the page asks for it again.

#### page_bodies

A dialog's body is the `Body` parts a section takes, drawn one under another by
`{% page_bodies body %}`. The dialog is their frame.

#### page_sections

A page is what its view's `body()` returns, in reading order. The view says what its thing holds,
never how that sits.

- Short sections share a row. A fold, a wide table, a band, steps, a readout or a drawing takes one
  of its own (`Section.spans_row`). A run holds short sections or drawings, never both
  (`page_body.shares`).
- A drawing given its `heading` is the whole section.
- What is wrong with the thing stands above its opening facts, or under them when they are a band. A
  page where neither fits places `Problems()` itself.
- Between sections may stand a `Switch`, a `Notice` with its press, or a value alone, a quiet line.
- A page that is one table returns that `DataTable`, and one that is a form its `Form`. A list
  something narrows has its `Filters` over it. A page with nothing to show returns an `Empty`.
- A section's `presses` and `problems` are what may be asked of it and what is open about it. A
  press is quiet unless `boxed`, and one rarely asked goes in its `menu`. Refresh is the head's.
- What cannot be taken back is a `Confirm`: what it does, its one press and the way back.
- `Split` sets one thing with what is beside it on a wide page.
- A section that `follows` a read set is named in the page's `regions`. What a fold holds that costs
  a read of its own is drawn through `PageMixin.asked`, which builds it once the fold is opened.

#### partials/_error_page.html

`{% include "partials/_error_page.html" with code="404" title="Page not found" body="..."
search=user.is_authenticated only %}` is the whole of what 403, 404 and 500 show, outside the page
frame. `body` says what happened and what to do. `request_id` names the log line's id, linked to
`error_url` for a reader who may open it. `search` offers the search field.

#### partials/_example_connection.html

Anything that describes the reader's own connection includes this part. On a live HQ it draws
nothing. On a saved copy (`SEVERINO_RENDERED_COPY`) it marks the line as an example connection, not
the reader's. *Gate:* `tools/demo_check.py`.

#### partials/_modal.html

The shared dialog, opened with `command="show-modal"` and no script.

- Long reference text (a reading's method, a server's instructions) opens in it from the info button
  of `partials/_about.html`. Content the page's job depends on stays on the page.
- That button goes in a section's body or a head's aside, never in a fold's summary, where a screen
  reader loses it.
- `popover=True` opens the part in place, as an urgency's origin does.
- It is a form's width. `size="wide"` makes it a page in a dialog, as the connection panel is.

#### partials/_page_head.html

Trail, title, controls and lede, drawn one way on every page.

- Two controls stand beside the title, Refresh among them, and the rest go in the overflow menu. A
  page whose decision takes more names how many (`page_beside`, up to four).
- `head_actions` picks the lead by what each is for. A copy of the record (`PageAction.keeps`) or a
  destructive action never leads while another is offered. Then one that can be pressed leads, then
  the page's primary.
- A destructive action is a link to its confirmation, which names what it stops.
- Most pages have no lede. One says a fact that changes how the page is read ("Lookups run from
  outside this network"), or the record's own details. It never lists the page's contents, points to
  another page, explains how HQ works inside or repeats the heading.
- A thing's state is the line under its title (`page_aside`), in words. `page_facts` is a line of
  facts there, and the aside then stands beside the title and the facts. `page_dateline` names the
  day of a page about a day.
- The facts about a thing at a glance are a band under the head.

#### partials/_site_header.html

The site's one header. When room runs out the search field folds to a button, then the sections move
behind the menu toggle.

- A section is a disclosure, and opening one closes any other.
- The user menu says whose session it is first (picture, name, what the account may do, how long ago
  they signed in), then what can be set, then its links. HQ keeps the picture, and no page loads it
  from the provider.

#### partials/_visit_refresh.html

A page about one thing asks for that thing's readings once it is showing. The view names the page as
`page_visit` (`visit_refresh.page_visit`), and `page.html` draws the ask.

- HQ works out which kinds of reading the page uses and asks for those past their cadence
  (`hq/platform/application/freshness.py`). The request cannot name a connection or a kind. Opening
  a page never logs in to a machine.
- A page names itself only while a controller that reports to this HQ can take the read
  (`cadence.WorkerStanding.takes_reads`). The dashboard and the connection panel do so only while a
  reading they draw is due (`visit_refresh.PAGES`).
- The note says only a failure, or offers a newer reading it could not draw in place
  (`asks.SHOW_NEWER`). Until the reading lands, an older value is said as last seen, with when it
  was read.

#### section

`{% section "Agents" counts=agents lede="..." %}body{% aside %}a line, a link, a control{% empty
%}No agent has connected yet.{% foot %}How to read the body.{% endsection %}` is a titled part of a
page. The part draws the heading, its count, the frame and the spacing, so a page states only the
content.

- `counts` takes the rows themselves, never their number, so the count matches the body.
- The aside holds a line that dates or sources the section, then its controls. Its words are quiet
  already.
- `foot` says what a figure means, or where the numbers come from.
- With no body the section draws its `empty` part, and with neither it draws nothing.
- `more_label` and `more_url` link to the whole of what the section shows part of ("All records").
- `figure=True` draws it as a `<figure>`, for a drawing with a title.
- `fold=True` draws it closed with its head as the toggle, never a separate "Show all". `open`
  starts it open for any truthy value, such as a form's errors. With `line=True` it folds under
  another part's line, as a step's checks do, with no heading or frame.
- A section inside a section, a card, a form or a dialog heads itself a level down and draws no
  frame.
- A heading is plain words, and the part refuses markup in it. One that names a moment gives it as
  `moment`, in the form `when`: `{% section day.name moment=day.day when="day" %}`, or with no words
  where the moment is the whole heading.
- `id` is the section's own. Two sections of one heading each name one.
- `tracks=True` lays the section in the tracks of the grid it stands in, as the map's lanes are.

#### status_line

A page says how its thing stands in `PageMixin.status`, each part a value: the state in its tone and
since when, what it means, how old the reading is.

### Values and words

#### dot

A dot between two parts of a line is `{% dot %}` and a link's onward arrow `{% arrow %}`, each
written against its part with no space before it. A reader never hears either.

- A run of whole parts is `{% list kind="dots" %}`. Any other mark is the text of an `aria-hidden`
  element.
- Text built in Python joins its parts with `dotted(...)` (`hq_sdk.ui`), and markup with
  `dotted_html(...)`.

#### facts

Labeled values, in one of three layouts.

- A list, the default, is the facts about one thing, each label beside its value. Where it stands
  sets its spacing (a page, a dialog, a popover, a row), never an option.
- `layout="band"` is the few figures that sum up a page or a part, each a cell. It draws no box of
  its own: a box is the card around it. Its `size` is `small` (figures read across, as a forecast's
  hours), `regular` (status facts), `large` (headline figures), `lead` (three or four of them, the
  first larger, as a domain's overview is) or `glance` (the readings beside a page's title).
- `layout="inline"` is a card's summary, each fact one phrase, its value then its words ("3 rules"),
  then a dot and its detail ("1 Draft · 22 published").

**A fact is declared, never written.** `Field(label, value)` beside a kind's read says a fact of its
record once, and its list's column and its page both draw it (`facts(record, *fields)`). A one-off
is a `Fact`. A template only places facts.

- Its value is what it is: words, a `Phrase` in its tone, a declared state, `Code`, `Quoted` words,
  a `Commit`, an entity's link, a `Linked` word, a moment, an amount, a count, a run of them
  (`Listed`, `dotted`), a tuple for a line each, or an `Absent` that says why there is none. The
  drawing leaves out one that says nothing, so its declaration needs no branch.
- A value is the short answer: a state, a count, a version. It is never a sentence, and never
  repeats its label or its state. The words that explain it are its `detail`, a line each. A tone
  other than neutral or good says why there.
- A value a domain object words is an `Answer`: its lead is the value and its `because` the line
  under it. One said in several phrases is `Answer.of(...)`, led by the most severe.
- A figure that counts things takes a `Counted` as its label, which agrees with it ("1 Draft", "2
  Drafts"). A list that grows with it is the answer's `each`, which the value opens.
- The part sets the case of a value's words. A name, an acronym, code and quoted words stay as
  written.
- A line that may be longer than its cell is a `Cell(cut=True)`, read whole from its tip.
- Facts about several things are a list for each, the thing's name its `heading`. What the things
  agree on is said once.
- A value that is several on one record and one on another is `own_row`, so it reads alike on both.
- A record page's facts are a `{% card %}` that opens its `{% layout %}`, with notes and related
  records beside it.

A `Fact` takes one `drawing`, which repeats what its words say, so the words stay:

- `Dots`, a part of a whole: `Dots.of(filled, whole)` when the parts are only a count, and
  `Dots((Dot(...), ...))` when each has a page and a `tone`.
- `Trend`, recent readings, oldest first, as a line.
- `AllocationBar`, the parts of a whole as a bar with its legend.

#### list

Each item is an `<li>`, and nothing is written between them. A list with no item draws nothing, so a
page writes each `<li>` under its own test.

- `{% list %}` is read down: a row's notes, a record's statuses. An item with a link among its words
  is `<li class="prose">`. In a table's cell, `below="Label"` makes the list a block the open row
  shows under that label.
- `{% list kind="dots" %}` runs whole parts across a line, with `muted=True` for a quiet one. The
  facts under a page's title are one, in the template its view names as `page_aside`.
- `{% list kind="chips" %}` is a row of places to go, each item holding one link,
  `{% entity url|outside label=... %}` for a page outside HQ. Names inside a line stay a `dots`
  list.

#### listed

`{% listed items kind=... %}` draws a run of names a view hands over whole. No template loops over
them or chooses a separator.

- `dots` runs them on one line, `codes` sets them in code, and `words` says them in a sentence ("a,
  b and c"). `last="or"` changes the last join, and `mark="."` ends the sentence.
- `of="service"` links each name to its page. A `Phrase` is drawn in its tone.
- `counted="connection"` is for a run that grows: three names, then "4 more connections", a button
  whose panel says the rest.
- Items with markup of their own are a `{% list %}`.

#### muted

Quiet words that name nothing (a context line, a sentence under a value) are
`{% muted %}...{% endmuted %}`, or a paragraph with `element="p"`. `css` adds the classes of where
it stands (`narrow-more`, `row-more`). What names a value (a `<dt>`, a tile's label) is drawn by its
own part.

#### partials/_change.html

A value and the one it changes into is `{% include "partials/_change.html" with from=… to=… %}`,
with `code=True` for identifiers and `url` to link the new value. A reader hears "1.2.3 to 1.3.0".

#### partials/_empty_state.html

A panel with nothing to show is not drawn. A page or a list with nothing says so with this part.

- `message` is the fact alone, one sentence ("No playbooks adopted yet."), never how-to. `why`, the
  action and the page's controls say what would fill it.
- An empty list says whether its own search or filters emptied it, and offers the way back. Controls
  that only make sense over data wait for the data.
- An absence with a reason (not read yet, cannot be read) is `absent=`, an `absence.Absent` the view
  hands over.
- `inline=True` is an absence where a value would stand: its words, quiet, with no frame.

#### partials/_identity.html

An account is named by this part: its picture (a `data:` URI or an HQ path, never another host's
address), its name, a state beside it drawn by `{% status %}`, its handle as a link, then a line in
its own words.

#### partials/_linked_text.html

Free text written by hand (a record's notes, a contact message) is this part, over the runs
`application.where_it_runs.named_links` finds. Each name it mentions is a link, and its line breaks
are kept.

#### partials/_reading_age.html

The age of what was read is this part, over the reading's `Freshness`. A reading on time says
nothing.

- Past its kind's limit (`application.freshness`) it leads with "Out of date", or "Could not be
  read" where a try failed (`tried`), then says when it was last read.
- A kind whose moment is the fact, as a heartbeat is, declares `ReadCadence.heartbeat` and is said
  while current too.
- `at`, the moment alone, is for a "Last read" column or band. How often a kind is read is said only
  there.

#### status

A state is a pill, `{% status row.state %}` (`status_pill` from Python). No template or module
writes one by hand.

- A pill holds one declared state, a `Toned` member with its words and tone (a machine's
  `MachineState`, a model's `TonedChoices`). Any other words are drawn in their tone, never as a
  pill.
- Words from data carry their tone, as a `Phrase` or a `Toned` (`{% status sight.said %}`). `tone=`
  goes only beside quoted words (`{% status "Problem" tone="attention" %}`), or is the tone of the
  value the words are read from (`{% status verdict.label tone=verdict.tone %}`). The tag refuses
  any other.
- Several parts are one label: `{% status "HQ expects" desired tone="serious" %}`.
- It says the state in sentence case. A first part that is `Code` or `Quoted` stays as written.
- `chip=True` is one of a record's names (a technology, a domain, a role), with no tone.
  `pill=False` says a declared state as words in its tone, for a headline or a line of text.
- `icon=` leads the words with a mark, so a cell says its state by more than color. `ink="context"`
  tones only the mark. `shown=False` leaves the mark alone, its words for a screen reader.
- A cell that is a state is `Cell.state(member)`, any note it needs on the line under it.

### Lists and tables

#### change_table

A change's before and after is `{% change_table preview %}`, in the section around it, its rows in
the change's own order.

- Status says each row's kind of change, or how it stands once its request is settled
  (`ChangePreview.stands`). `ChangeRow.note` says under its field what a row leaves out.
- A redacted value is said only to have changed. A cleared value is Empty under After, and one HQ
  has not read is Not read under Before.
- Many records of one kind (`approval_review.grouped`) name each field by its record ("Empty a cache
  › Access"). A record a held request's warning names is marked, so the page does not say the
  warning again.
- `more_label` and `more_url` name the larger change its rows are part of.
- An empty preview says why (`ChangePreview.nothing`), or draws nothing where its title says all of
  it.

#### data_table

A table is a `DataTable` its view declares, never one a template writes. It fits its box at every
width: columns leave as the box narrows, and what leaves shows on the row's open line. No page sizes
a column, or a box inside a cell (`lint:css`).

**Which columns stay.** The column that names the row, its state and its controls stay in a narrow
box.

- `Field(drop=N)` ranks a column to leave, 1 first. The region reads four ranks, and any past the
  fourth leave with it. A table that ranks none has its order derived. A ranked column holds no
  control, since the open line would draw it twice.
- `key-col` marks a column every row must show, such as what a change sets. It never leaves. A table
  whose kept columns cannot stand at a phone's width declares too many.
- A column of kind `status` with no rank is the row's own state. Give its secondary checks a rank.
- A table takes at most `table_layout.TRACKS` columns, and refuses more.

**What a cell says.** A closed row says three lines at most (`table_layout.LINES`), so a cell leads
with what you need first. The browser's find does not reach the rest until the row opens.

- The value of the column that names the row is its name, drawn bold. No table declares it.
- Free text (a message, a record's words) is `Cell(role="data")`, and what a row means in words is
  `Cell(role="prose")`. A context line is a muted cell.
- `Cell(fit=True, parts=...)` is a run of short parts, as many as the line holds and how many more
  there are.
- A figure, a date, a pill or a control is never cut.

| Class | Shows |
| --- | --- |
| `row-more` | once the row is open, as an identifier in a column of prose does |
| `row-below` | a block, on the line beneath the open row |
| `narrow-more` | in a narrow box, once the row is open |
| `narrow-only` | in a narrow box alone, standing in for columns that left |
| `wide-only` | never in a narrow box, for what a page of its own says |

The row's one toggle opens all it holds back, so a cell never holds a `<details>`. A part that reads
differently on the two lines asks `@container style(--cell: line)`, or `open`, and never names the
table.

**What the table takes.**

- `packed=True` is for a few short values read beside their names, as a change's fields are.
- `controls_per_row=True` draws each row's controls at the end of its line, for a table of one
  column with no headings.
- `note` is what holds for every row, said once beneath them. A state every row says alike is said
  once above them, its column gone (`DataTable.shared`).
- With no rows the region draws the empty state: `empty=` what is missing, `remedy=` (or
  `action_url=` and `action_label=`) what would fill it, and `filtered=` that its filter emptied it.
- `pane=True` scrolls past a fixed height, as a ledger does, and `chart=True` is a chart's table. No
  other table scrolls.
- A table whose rows open an editor (`Row(editor=)`) is a region of its page, so the editor saves
  and closes in place.
- `data-marks` is a table of marks, a row for each thing and a column for each period.
  `data-line="flat"` draws the open line in one column with no panel, where it is the rest of what a
  row says and does.

#### filter_bar

`{% filter_bar filtered=... clear=... shown=... total=... %}` draws every control that narrows a
page: the search, then its selects, then its toggles, then Clear filters and the count. A list's
table toolbar is the same bar.

- `search=` names the search, `query=` is what was asked, sent as `q`, and `autofocus=True` is for a
  page whose first act it is.
- What follows the search goes after `{% choices %}`. It folds behind one Filters control where the
  row has no room, which counts the choices that narrow.
- A bar asks its own page in place as a choice is made, so what it narrows is one of the page's
  `data-fragment-entries`. Its button shows only with no script. `verb=` renames it, and `action=`
  sends the bar to another page.
- The page passes counts, never the sentence: the bar says "`shown` of `total` shown.", and nothing
  where every one shows. `more=` links to every one. `{% summary %}` adds the page's own fact ("1
  needs a look."), never a count.
- `keep=` is a state no control holds, sent again while it has a value.
- `id=` tells apart two bars on one page that send the same names.

#### history_table

Every table of audit events is this part, its rows `history.table`'s: the audit log, a record's
recent changes, a run's chain.

- A group (`history.HistoryGroup`) that starts folded says so with `folds`.
- An event carries at most `history.SHOWN` of what it changed, and a last row links to them all.
- A chain is titled by its first step and runs oldest first, each later step saying how long after
  the first it came.
- Its headings are `history.COLUMNS`, without the User where `hide_who` is set or the reader may not
  read the audit log.

#### open_line

The line a script adds under a row that comes to hold something once drawn (ask.js) is
`{% open_line %}value{% endopen_line %}`. The script clones it and sets its label and width.

#### partials/_notifications.html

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

#### partials/_row_actions.html

What can be done to a row's record ends the row as `Row(actions=)`, under a heading of kind
`control`. Each is a `PageAction` drawn compact, on the row's first line. They stand in the row at
every width.

- A label keeps one line, uncut.
- `Row(put_away=)` is the reader's way to set the row aside, last of its controls and quiet.
- `Row(mark=)` and `Row(order=)` are a reader's star and the pair that moves the row, a `RowMark`
  and a `RowOrder` (`application.pages`). They are never part of the cell that names the row.
- A field a reader fills in (a select) is the row's value, so its column never leaves.

#### partials/_row_group.html

Rows that belong to sections share one table, a `Group` for each with its label and count, never two
tables kept aligned by hand.

- A table's only group is headed only where its heading says more than its rows (`Group.says_more`).
- `shares=` says once, beside the name, what holds for its rows alike.
- `Group(folds=<id>)` folds the group away, its rows naming that id (`folded`). With no script they
  all show.

#### partials/_table_heading.html

Every table sorts. A list its server sorts names each heading's sort (`Field(sort=)`). Any other
sorts the rows on the page by the words a cell shows.

- A cell whose value is not its words is sorted by that value: a moment, an amount and a figure say
  theirs already, and `Cell(sort=)` gives any other.
- `DataTable(keeps_order=True)` keeps an order that means something, as a change's fields do.
- `DataTable(selectable=True)` starts each row with a tick-box, keyed by `Row(key=)`. On a list the
  selection holds across searches, page turns and live reads.

#### partials/_table_toolbar.html

A list's filters, each a button that opens its panel.

- A filter whose values grow with the records (a subject, a delivery id) is a `typed` `ListFilter`:
  one search field, matched whole.
- A list that declares its span (`ListSpan`) gets one more, a date-time field for each bound,
  `since` and `before`, in HQ's time zone.
- A script or a check finds a field by the name it is sent as, `q` for the search, never by its type
  or whether it shows.

#### partials/_toggle_set.html

A set of on-or-off choices is this part, never a wall of chips. It is named (`name=`) when Filter
sends it, and unnamed when the page's script narrows what it already holds.

#### row_editor

A row edited on the page declares `Row(editor=RowEditor(...))`, drawn as
`{% row_editor form key label=... action=... verb=... field=value %}`: a press, first of the row's
actions, that opens its form under it (`?edit=<key>`).

- The view declares one form for the table, which holds the values the row gives by field name, or
  what was sent when it is bound. A value its form lacks is refused.
- The form posts `next`, the page with the editor closed.

#### switch

`{% switch label=... %}{% choice url=... current=... %}...{% endchoice %}{% summary %}...{%
endswitch %}` is a row of links to other views of one thing (a window, a status, a tab, a sibling),
the current one marked. A choice may take a `count`, a `note` and a `mark`. Places to go are a
`chips` list.

### Figures and calendars

#### partials/_chart.html

A chart is a series, a `PathChart` (paths, markers, an optional scale and its named bands) or
another drawing in the same frame. It makes no outside request.

- Every drawing's legend is `partials/_chart_legend.html`, given the drawing, which says its keys
  (`legend_keys`, each a `drawings.LegendKey`).
- A value axis is `chart_numbers.Axis`: round steps, each tick with its unit's sign ($40k, 80%), and
  the unit's words once over the axis.
- A crowded axis thins its labels. The table under the chart names every one.

#### partials/_dots.html

A run of dots, one for each part of a whole, beside a fact's value or in a table's cell. The figure
beside it says the whole.

- A filled dot takes its thing's own `tone`: green healthy, amber needs attention, red a serious
  problem, gray where nothing checks it. An empty ring (`filled=False`) is a machine that is away or
  not monitored, or a run that failed.
- Beside a value it fills two rows at most, keeping those that need a reader first (`Dots.drawn`). A
  history (`ordered=True`, oldest first) keeps its latest. A table's cell draws every one.

#### partials/_meter.html

A share of a whole, or of the largest of several, is this part, given its `value` and its `max`. No
template writes a width. Given `marks` (each with a `tone`, and a `group`), it draws a segment for
each in its tone instead, and `label` says them aloud.

#### partials/_topology_map.html

A graph is drawn by this part from what the map's view (`drawn`) hands it: the filter bar, a lane of
cards for each declared kind, and one panel beside the lanes for the selected node. A lane is named
for its kind, never "records". A page's own list of what a record relates to is
`page_relations.relations` instead.

### Controls and asks

#### ask_button

`partials/_ask.html` alone draws an ask's button, around its note. `said_by` is the id of the words
that say why a refused one is refused.

#### button

Every control that looks like a button is `{% button label url look="primary compact" %}`, or
`ui.button_classes` for Python's parts.

| `look` | For |
| --- | --- |
| `primary` | the one thing a page is for |
| none | the rest |
| `ghost` | link-like actions that sit inline |
| `danger` | what destroys: red text, loud only in its confirmation |
| `compact` | one in a row, a list or a head |
| `glyph` | a square holding a glyph or an `icon` alone, its words heard |
| `link` | one among words, drawn as a link |
| `quiet` | one among words in their muted voice: a section head's link onward, an inline edit |
| `menu` | a row of a menu |
| `bar` | a control of the site header's bar |

- With a `url` it is a link, and with `outside=True` one out of HQ. With an `offer` it posts, and
  with `submit=True` it sends its form. With none of these a script or the browser acts on it
  (`data_*`, `popovertarget`, `command`).
- A post is only ever an offer's: a `Press` drawn by `PageAction.of`, which is None for a reader who
  may not run the command, or a `RowOrder`'s or `RowMark`'s press. A confirmation's is
  `Press(..., confirms=True)`.
- Its words may open with an `icon`, close with a `count` or end with an `arrow`. One with a glyph
  or no words is named by its `heard`, else its title.
- `pressed` makes it a toggle, `checked` a switch with its track, and `expanded` a disclosure.
- A label keeps its line, so one too long for a phone is shortened where it is declared. Words that
  carry data (the permissions a change needs) are a link in a sentence, never a button.
- A control drawn smaller than a target takes `hit=True`.

#### button_row

A row of buttons that stands on its own (a confirmation's, a card's decisions, a page's way on) is
`{% button_row %}`. A sentence beside them is `{% muted %}`. A folded section may be one of its
items.

#### command

Text to paste somewhere else, with its Copy button. A command is `{% command text=... %}`, one tag
with no end. A block of code is `{% command %}` holding its code, then `{% title %}` (where it
goes), `{% detail %}` (the words under it) and `{% notes %}` (`<li>`s), in that order.

#### partials/_ask.html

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

#### partials/_page_action.html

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

#### partials/_run_evidence.html

What a run of automation shows for itself is its row's `evidence` (`Row(evidence=)`): its machines,
its correlation id, its lease while a worker holds it, and each task's outcome. Every page that
lists runs draws it alike. A section shows it only to a reader who may open Runs.

### Forms

#### control_label

A control's visible name is `{% control_label "From" control="id" %}`, the `<label>` of the control
with that id. With no `control` it names what follows.

#### core/_response_check.html

A response header or policy directive is read from a real response once the Headers fold opens
(connection.js), never from the settings meant to produce it. Until then its state says it is being
read.

#### django/forms/field.html

A field is the view's Django form field, so its label, help, errors and required mark come with it.
One posted with a button outside the form names that form in its widget's `form` attribute.

#### django/forms/widgets/choice_cards.html

A field whose few answers each change something different declares `ChoiceCards(described=...)`
(`hq/platform/application/forms.py`). Each answer is a card, its few words and then what choosing it
does.

#### django/forms/widgets/open_select.html

A field that may hold a value HQ does not know offers `OTHER` (`hq/platform/application/forms.py`)
as its last choice, labeled for what the person writes ("Another address"). The field's value is
what the box then holds.

#### django/forms/widgets/suffixed.html

A number with a unit declares `SuffixedInput(suffix=...)`.

#### partials/_form.html

**A form's fields take as many columns as fit.** Fields flow in reading order across as many
columns as hold a field of 18rem, so a wide frame gains columns rather than stretching each input,
and a phone's is one. A textarea, a checkbox, a group of choices, a field marked wide, errors, a command's
confirmation and the actions take the row. A group of checkboxes reads across. Every box stands on
the middle of the first line of its words, by one rule (`base.css`), so a form sets none. A field marked
`starts_pair` (a range's start) begins a row and the field after it ends the pair there, so the
two read across together and a third column never splits them. A field another one calls for is
marked `when` (`repeat=weekly`), and forms.css shows it for that choice. A command's form is this grid too:
`.form` is the one form layout. *Catalog:* `form/page-pairs`, `form/boxes`.

**Every form a page is about is drawn one way.** A page that is a record's form or a command's
returns the `Form` it is: one card spanning its column holding this one partial. It draws the
form's token, then its errors above the fields (`partials/_form_errors.html`), then each field
with its help under it (`templates/django/forms/field.html`). It ends with one closing row
(`partials/_form_actions.html`): the primary verb, Cancel, and a note on what saving does where
the page has one. For a standard form pass just `form` and `verb`. Use `only` to keep the
page's other values out of the form. A custom fields template that reads the page's context
needs that context too. `fields` names a template for fields beyond the form's own loop,
and `method="get"` makes it a query with no write token. `bar=True` pins the closing row to the
screen's foot once the form has changed, drawn in its place from the first draw so nothing moves.
A field's help is its command's meaning (`records.described`), so the form and the command page
say the same; a form writes its own only for what it alone asks. The view supplies the verb and
where the form goes when nothing opened it, never a template (`form_note` from the view): Cancel
and the save go back to the page that opened it (`security.opened_from`). A form whose command would be refused
whatever it holds, or whose reader may run none of the commands its page `runs`, draws its verb
refused, as any such press is, and leaves out its `note`, with nothing for the view to say. A form
a script or test finds names its `data-` attributes as `hooks`.

A form that asks one question is one visible field of a line (words, a number, a date, one
choice) closed by its verb alone. It draws its button on the field's line where the field keeps
18rem beside it, and under it where it cannot, as a search or lookup form does. The partial
derives it (`asks_one_question`, then `.form.is-question`), so no page flags it. *Catalog:*
`form/lookup`, and `form/lookup-help` with its help and an error.

A form whose fields stand one to a row of a table (a group chosen for each record, a verdict for
each request) is the same partial with `table_body` naming the template that draws the table, its
`{% data_table %}`. The form lays out no fields of its own, so it adds no box: the table reaches
its section's sides as a table section's does, and the closing row stands under it. The page draws
it inside the one section that heads what it saves, never with sections of its body standing
alone, so the closing row is framed with every field it sends. The form
declares one field for each row, named by the row (`group-<id>`), so each control's name and id
are its own. A row moved between two drawings still posts its own value, where a formset's names
follow each row's place. Each row's cell draws its field with `partials/_row_field.html`: the
control, its label for a screen reader alone (the column's heading names it on the page), and its
errors under it. A row's own buttons are posting `{% button %}`s, which post the page's own form,
so they sit in this one.

#### partials/_form_actions.html

A press leaves the closing row in place: the button shows it is busy and keeps its words, and a
repeat press sends nothing while the first is out. A form with `bar=True` draws its verb as primary
only once something is edited. A form that is the page keeps it primary from the first draw.

#### partials/_form_errors.html

An error on a field the form hides is said here, under the field's label.

#### select

A choice of one drawn from data is
`{% select "rule" choices chosen=rule label="What it sets" tone=tone %}`: its name, then an option
for each `(value, words)`. A value alone is its own words.

- `label` is heard only. With an `id` it is shown too, as a question's fields are (From, To, Port).
- `tone` says the choice in a status tone.
- A select that narrows names what it narrows (`every="type"`), which leads it with "Any type". The
  empty option comes only from `every=`. With one choice and none chosen it is not drawn.
- A select that picks a view or an order offers only named choices, its default named for what it
  shows ("Main lanes"), never Any or All.

### Problems and steps

#### check_ladder

Checks read down a ladder, each a `{% check_rung %}`.

- A check's result is `{% check_rung result=result %}`, a `CheckResult` whole. Its summary says the
  check and what it was read from, and it opens to why it stands so.
- Any other rung gives its `state` (met, unmet, or unavailable when not read), its `kind`, its
  statement, a `more` part saying what opening it shows, and the `body` it opens to.
- `route=True` draws the rungs as the stops of a route, as the connection panel's path to HQ is. A
  stop nothing vouches for gives its `icon`, drawn in place of the tick. Each stop opens to one line
  of facts: its state, where it was read, its page and the press that edits it.

#### control_plane/_connection_read.html

Given the `read` and its `connection`, a reading's name, and on the open line its record count, or
why it was not read. One whose records join no subject (`ObservationSpec.joins_by`) is shown on no
other page, so its `newest` record follows the count.

#### notice

`{% notice tone="warning" %}<p>What to do.</p>{% title %}2 jobs failed{% endnotice %}` is every
banner and message a page shows, for what needs saying before the content it is about.

- `tone` is one of Django's message levels, and with none it is neutral. An error is an `alert`,
  which a screen reader says at once.
- `{% title %}` comes after the body and is drawn first, in bold.
- A link in the body is one of its words. A place to go that stands alone is a `{% button %}`.
- `press` is a refused `PageAction` or `Ask` whose reason the notice says, and nothing else.
- `css` and `data_*` are the page's. An error page is a page of its own, never this part.
- A script clones the empty frame base.html holds for each tone (`<template data-notice>`), and
  never writes a notice's class.

#### partials/_icon_links.html

A run of links on one line, each of words that say what it opens: a thing's page is "Open" and its
name (`action_links.open_link`). An icon never stands in for the words.

#### partials/_insight_facts.html

A value that names a record is its link: its owner hands the record as the link builder answers for
it (`("Machine", entity_link("machine", name))`, a `Fact`), never its name alone. Text is never a
link, a web address included.

#### partials/_origin_panel.html

A page holds one panel, which a Cmd- or Ctrl-click on a row opens. It asks the item's own address
(`notification_origin`) what to say. A row whose item is in nobody's notifications carries this part
itself.

#### partials/_problems.html

A thing's page draws the rows Notifications holds about it from this part, in one card. On a page
made of parts, a part's rows sit in that part's card (`partials/_problems.html#rest`), and one whose
part the page does not draw stays here.

#### steps

Steps done in order are `{% steps %}`, each a `{% step %}`. A check's result is a
`{% check_rung %}`, never a step.

A step an operator takes is `partials/_operator_step.html` given `step`: a press (a `Press`, its
control's `place` beside it), a command on their own machine (a `ByHand`) or words (a `Do`), each
with its notes. HQ never runs what it hands out, and it carries no secret. A command never says why
it is the person's.

A workflow HQ declares (`sequences.SequenceSpec`) is drawn whole by `{% steps of=sequence %}`, which
encloses nothing. It is drawn again as its read set commits (`Sequence.follows`), so no page says
when it is live.

- A step says in words only what its mark and its place cannot (`Step.words`), and says it once. A
  done step is its title, linked to the page that holds it, and at most one fact (`2 of 2 passed`),
  then when it finished and how long it took. An approval names who gave it.
- The step it stands at gives its sentence: what it waits on, or why it stopped.
- A step not reached yet (`Sequence.later`) is its title alone. A `StepSpec` declares `waiting`
  words only for what its place does not say ("Once it is due"), never the order ("After you
  approve").
- The press that takes the person's step (`Sequence.yours`) is drawn once on a page, by its row or
  in the page's head, never in the step's line. Where the head offers it (`listed`) the step says
  "Waiting for you".
- The line a page leads a workflow with names its subject, never the state its steps draw.
- A step made of parts (a check, an app) is one line saying how many stand where, folding its parts
  (`{% section line=True %}`). That line is the fold's toggle, so it holds no link.
