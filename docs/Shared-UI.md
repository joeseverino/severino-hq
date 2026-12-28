# Shared UI

Each shared part's rules, as its `Part` declares them (`rules`), grouped by its
`purpose`. Written by `manage.py shared_ui_reference`
(`hq.platform.core.template_contract`); a test fails when this file falls
behind. What a page is made of is in [Plugins](Plugins.md#shared-ui-contract),
and the rules that hold across parts in [Design](Design.md).

## Each part's rules

### Page frame

#### card

`{% card css="example" heading="example-heading" %}...{% endcard %}` frames what it encloses. It
draws a section unless `element=` names an article, figure or div. `heading` is its
heading's id, or `label` its name when it has no heading, and `busy` marks it while its content
is still coming. `alone` makes it the whole of a page that stands outside the page frame (the
sign-in): centered at a dialog's width, a picture leading it over its own title, and an action
alone on its line the card's width. Each `data_*` option is a
`data-` attribute (True draws it bare). A state of the card is a `data_*` option the stylesheet
reads, never a class written inside an `{% if %}`. No template writes `class="card"` itself
(`test_only_the_tag_draws_a_card`). A card is never wider than the column or track it is placed in
(`.card { min-inline-size: 0 }`), so on a phone what it holds wraps inside it. A card holding only
a table region (a thing's problems, the dashboard's short list) has no inset at its sides, so the
table's rows reach them as a section's do (`:has()` in surfaces.css decides; a page picks
nothing).

A band draws no box of its own: a box is the card around it (`{% card element="div" %}`). A card
holding the band alone is its frame and nothing more: its facts keep their own padding and draw
their edges as every band does. A card holding nothing but a line of facts is a strip of counts,
with a narrower inset and its words a size under its values.

#### headed

A part that draws its own title (a dialog's, an insight's) wraps what it holds in `{% headed %}`, so
a section in it heads itself a level under the one a section where the part stands would take.
`{% headed top %}` is a body under a title at the top level wherever the part stands (a dialog's),
so a dialog opened from inside a section still heads its own sections a level under its title.

#### layout

A run of sibling sections or cards (the sections that close a thing's page, the connection panel's
identity, link and route, a page's run of cards) is one `{% layout %}`, the flow. It lays as many
to a row as keep each at least `--flow-basis` wide (22rem), and one to a row where that is the whole
width. Four to six sections are counted
into rows as a band's cells are, so none stands alone under a fuller row: four stand four across,
two over two or one to a row, five three over two or one to a row. A row's last ones share what it
leaves, and each stands on a row as tall as the tallest, a
section's foot at its frame's bottom. While a member holds a fold (a chart's data) or a table of
nine rows or more, its row stops sharing its height and each member stands at its own, so a partner
is never stretched into an empty box. Every member grows into what its row leaves and none caps its
width, so every row ends at the flow's end. It is measured against the box it sits in, so the same
sections pair in a dialog and on a page. A part that needs more room before it shares a row sets a
wider basis on itself (the connection panel's route), which stays its least width in a counted
row, and a flow holding a route, a chart or a table of two or three columns lays every member at
the width those need, 29rem. A wide one (a table of four columns or more, a fold) goes across the row.

The flow paints its members in the order the markup holds them, so what is read aloud and where the
keyboard goes is what is drawn (WCAG 1.3.2, 2.4.3): nothing reorders them. A page therefore writes
its wide ones ahead of its short ones, which collect after them to share rows rather than one
standing beside the gap a wide one leaves. A section a view declares says which it is
(`Section.spans_row`), so a page of them is laid out by `{% page_sections %}`.

Content with a narrower companion is `kind="split"`: the two share a row while both keep a readable
width and wrap to a column when they cannot. A month as the main takes the room, its companion
keeping its basis beside it; a run of sections in a companion is a flow with `aside=True`, so wrapped
under the main they pair up.

A part's own line of small things is `kind="row"`, and needs no rule in a sheet.

A layout's gap separates its members, and a
member is as narrow as its track. No page writes a layout's class or an auto-fit grid of its own:
the classes are this part's, and `lint:css` refuses `repeat(auto-fit` and `repeat(auto-fill` outside
the parts that lay out something else inside themselves. A layout with nothing in it draws nothing.

#### live_region

The one writer of `data-fragment-live`, through `page_parts.html_attributes` as a part's
`data_fragment_live` is; its set is one `derived_inputs` declares (`hand_drawn`'s live-region shape).
`until` writes `data-fragment-until`, the seconds until the region reads otherwise with no change
to hear, when the page asks for it again (an ask's `Standing.left`).

#### page_bodies

A dialog's body is the `Body` parts a section takes, drawn one under another by
`{% page_bodies body %}` inside the frame it already is (`partials/_modal.html`).

#### page_main

base.html draws every page's content in it, and the component catalog draws each of its entries
in the same part, so an entry stands where a page's content does.

#### page_sections

A page is what its view's `body()` returns, drawn by `page.html`, the one template of every page, or on
a list between its toolbar and its table. The page says what its thing holds, in the order it is read, and never how that sits: short
sections in a row share it, and a fold, a wide table, a band, steps, a readout or a
drawing takes one of its own (`Section.spans_row`). A run is of short sections or of drawings
(a chart, `charted`, a calendar or a week's plan, and the lead figures that sum one up), never both
(`page_body.shares`). A drawing given its `heading` is the whole section. The facts a page opens with
stand under its title, their own heading only said aloud where nothing stands beside it and they are no fold,
and what is wrong with the thing stands above them, or under them when they are a band, which sums
it up; a page where neither holds places `Problems()` itself. Between sections may stand a
`Switch` between its views, a `Notice` with the press that answers it and a value alone, a quiet line. A page that is one table
is that `DataTable`, or the `Form` it is, which its title heads, a list something narrows has its `Filters` over it, and one with nothing to show is an `Empty`, filled by
the page's own way unless it names one. What may be asked of a
section, and what is open about its part of the thing, are its `presses` and `problems`, whose
Refresh is the head's. A press is quiet beside its heading, unless what it does asks to be seen (`boxed`).
What cannot be taken back is a `Confirm`: what it does, the one press that does it and the way back.
One thing with what is beside it on a wide page is a `Split`.
One that `follows` a read set is named in the page's `regions`, and is built alone when it is asked for.
So is what a fold holds that costs a read of its own: `PageMixin.asked` draws the link that asks for it
until the fold is opened.

#### partials/_error_page.html

`{% include "partials/_error_page.html" with code="404" title="Page not found" body="..."
search=user.is_authenticated only %}` is the whole of what 403, 404 and 500 show. It stands
outside the page frame and so titles itself: the status over the title, what happened and what to
do, and the one way back to the dashboard. `request_id` names the id the log line for the failure
carries, linked to `error_url`, the page of the error HQ kept under it, for a reader who may open
it, and `search` offers the search field.

#### partials/_example_connection.html

**A saved copy never says "you" about another reader.** Anything that describes the reader's own
connection includes this part. On a live HQ it renders nothing; on a saved copy
(`SEVERINO_RENDERED_COPY`, set only in code by whatever renders the copy, as the demo does) it
marks the line as an example connection, not the reader's. *Gate:*
`tools/demo_check.py` on the built demo.

#### partials/_messages.html

A page's messages stand over the page in the window's corner, each line a toast that leaves after a while
unless it is an error. The component catalog draws each line in place (`_messages.html#lines`), every tone
visible where its entry stands, as it draws Search's results outside their dialog, so the
toast's corner and its shadow are the page's alone.

#### partials/_modal.html

**About text opens in a dialog.** Long reference text a page explains itself with (a server's
instructions to its clients, a reading's method) sits behind `partials/_about.html`. That is an
info button that opens it in the shared dialog through the platform's `command="show-modal"`
invoker, with no script. It is never content the page's job depends on, which stays on the page.
It goes in a section's body or a head's aside, never in a fold's summary: a button inside the
summary is a control nested in the toggle, whose role a screen reader loses. Host-only, as the
dialog it opens is. A panel a status opens in place (an urgency's origin) is this part with
`popover=True`: it opens as a popover, and its close button hides it. The dialog is a form's
width. `size="wide"` makes it a page in a dialog (the connection panel): two panels side by side,
the window showing around it by a gap that grows with the window. It scrolls under a title that
stays put, and takes the whole screen on a phone.

#### partials/_page_head.html

**One head.** Trail, title, controls, lede, laid out the same at every width. The trail has a
line of its own; the controls end the title's line, and where the title and they don't fit side
by side they wrap to a line of their own under it, so neither squeezes the other. Every line
after the title has the head's whole width: what the page says about its thing and the lede
never share a line with the controls. Two controls stand there at every
width, the lead and the head's Refresh, else the next the page names, and the rest go behind the overflow menu. A head too narrow for three (a container query on
the head) folds the second in too. The lead is chosen by what each control is for, never by where
it stands: not a copy of the record (`PageAction.keeps`) while anything acts on it, nor a
destructive one while another is offered, then one that can be pressed, then the page's primary
(`head_actions`). A destructive verb (a stop) is a link to its confirmation, which
names what it stops.

**A lede earns its line.** Most pages have none. A lede says what the page cannot show: a fact
that changes how you read it ("Lookups run from outside this network"), or the record's own
details. Never a table of contents of the page, a pointer to another page (link to it instead), or
how HQ works inside (a file path, a background mechanism). Never "What X may run: ...", which says
the heading again.

A thing's state is the line under its title (`page_aside`), as words, each of its parts (a
machine's addresses) moving to the next line whole. A page about a day (the
dashboard) names it with `page_dateline`, drawn over the title where a trail stands. A head with
an aside and a line of facts (`page_facts`) stacks its words in a column of their own: the trail
or day, the title, the facts. The aside stands beside the whole column, as the dashboard's
readings stand beside its greeting and the notifications' count. The facts about it at a glance are a band
under the head, as a service, a machine and HQ's own page open.

#### partials/_site_header.html

**The header is one row.** When room runs out, the search field collapses to a button that opens
over the navigation, then the sections move behind the toggle. The navigation never shrinks below
its own content, and the bar's controls all take their size from `--control-size`. The
person's control shows their name beside the mark at any width whose bar has room for it, cut
past four controls, and only the mark where there is none.

**A section opens in place.** A section is a disclosure, and opening one closes any other. On
the bar, its links hang beneath its button. In the toggle's menu, its links run on beneath its
row, a step in, and every other row stays where it was, as an accordion's do.

**The user menu says whose session it is first.** It shows the person's picture, kept by HQ from
sign-on and never loaded from the provider by a page. Then come their name, what the account may
do, and how long ago they signed in, in hours or days. Then what can be set: the two switches
share a line, names over tracks, and the theme has its row. Then where the menu leads.

#### partials/_visit_refresh.html

**A page about one thing asks for that thing's readings.** A machine's page, a service's page and
a record's page name which page they are as `page_visit` (`visit_refresh.page_visit`). They do so
only where a controller will read what it asks for (`cadence.WorkerStanding.takes_reads`): one
whose heartbeat says it reports to this HQ, and is not silent. Where none will, the page draws no
ask and no note, so it never promises a refresh that cannot come. `page.html` draws the ask, and
its note ends the head's first line, in the room the trail leaves. Nobody pressed the ask, so its
note says nothing while the readings are under way or once they land, which the page drawn again
shows: it says only a failure, and the offer of a newer reading it could not draw in place
(`asks.SHOW_NEWER`). It asks the line for no size, so the trail beside it keeps its words and
never moves whatever the note says; a failure's sentence longer than its room is cut, whole in its
title. The dashboard names itself only when a reading its notifications are drawn from is due
(`visit_refresh.PAGES`), and the connection panel only when the tailnet, container or security check
readings it shows are due. The panel asks once its dialog is open, and names itself as the part
to refresh. A region that carries its own address (`data-fragment`) is fetched from there, so the
panel fills in place on whatever page the dialog opened over.

Until the reading lands, a value from an older reading is said as last seen, as of when it was
read, never as how things stand now: its age is no fault. Only a read that fails says so, in the
ask's note, with why.

Once the page is showing, it posts that. HQ works out which kinds the page is assembled from and
asks the controller for those whose last attempt is older than their cadence
(`hq/platform/application/freshness.py`).

- Opening a page never logs in to a machine: a kind whose reader opens a shell is left to the
  scheduled read.
- A page in a background tab asks for nothing, a GET never does, and the request cannot name a
  connection or a kind.
- When the reading lands, the page's content is fetched again and swapped in place, the ask's own
  line kept. Only if that fails does the page load again, once; if the operator has touched it or it
  reloaded a moment ago, it says a newer reading is in and leaves showing it to them.

#### section

`{% section "Agents" counts=agents lede="..." %}body{% aside %}a line, a link, a control{% empty %}No
agent has connected yet.{% foot %}How to read the body.{% endsection %}` is a titled part of a
page: a `<section>` labeled by its heading. Its head stands on the page: the heading with its count
standing in it, the lede under it and the aside beside it. Its body follows in the frame. After
the body comes its foot, drawn only with one: the line that says how to read it (what a figure
means, where the numbers come from), quieter than the body. The heading's line is one control
tall, so a control beside it adds no height and heads in one row are one height. The aside is one
box at the row's end, its words and then its controls, so its parts (a count, a dot, a link) wrap
as one line of text, and it keeps to one line while the row has room for it. A long heading shares
its row with the aside while it keeps 20rem there, its words wrapping beside it, so the aside takes
a line of its own only when the two cannot share one. On a screen 640px wide or narrower, a
phone's, the head is laid out as Primer's PageHeader lays out a narrow one: the heading at the
row's start, a control in the aside (a button, a form's, an ask, a calendar's arrows) at that row's
end, and the aside's words after the controls, on that row while they fit there and otherwise on
the next from its start, filling it; words with no control are one box, from the row's start when
they take a row of their own. A fold's head is the same head, its mark in
a column of its own beside the heading's first line, so no heading is too wide to share the line
with it. The aside draws its words in the count's quiet voice, a link in it set at the size of its link to the rest, so a page writes the words alone. What draws its own edges, cells or fill fills the frame
with no inset and no second border, as a card's flush list group does in Bootstrap. That is a
table's region, a band of facts, a row of metrics, a month's grid, or a list whose rows carry
their own padding. Prose, facts and the empty line sit in the frame's padding. With no body it
draws its empty part as the empty state's line, followed by the link that fills it when
`remedy_label` and `remedy_url` name one (`{% section "Receipts" remedy_label="Upload one"
remedy_url=url %}{% empty %}No receipts.{% endsection %}`), and with neither it draws nothing.
When it counts nothing, its heading stands without a 0 over the line that says none, so that line
is read under the name of what is missing; a closed fold keeps its 0.

Its count is of what it holds: `counts` takes the rows themselves (a list, a table's `things`), never
their number, so the heading cannot say more or fewer than the body shows. `noun` words the count
where the number alone would not say what it counts (`counts=groups noun="image"`, "3 images"), and
`nouns` its plural, which a noun of more than one word is written with (`noun="key set" nouns="key sets"`).

`more_label` and `more_url` end the aside with the quiet link to the whole of what the section
shows part of ("All records", "All runs"), after a dot when the aside says something too, never a
foot under the list. With no address the link is left out, so a page passes the one it has. A
line that dates or sources a section goes beside its heading, not loose under it. A section whose
rows are the latest of more names the rest as its `more_label` and `more_url`.

`figure=True` draws the section as a `<figure>`, its head the `<figcaption>`, for a drawing (a
chart, a calendar) whose title, line under it and legend are a section's head like any other. A
section inside a section heads itself a level down inside the outer frame, and so does one inside
any other frame (a card, a form, a band's cell). The frame's `--surface-inset` is 0 there, so its
head draws no rule and its body adds no frame or inset of its own, and its heading is a quiet
subheading as tall as its words, close over what it heads. A part that draws its own title
(a dialog, an insight card) wraps what it holds in `{% headed %}…{% endheaded %}`, so a section
inside heads itself a level under that title. A dialog is the frame of everything its body
holds: a section, a form or a card there draws no frame of its own. A `<pre>` in a section's body
wraps and scrolls only in height. Two of one heading name their own ids, and `id` is the section's
own (a link to it, a region refreshed in place).

`fold=True` draws it closed with its head as its toggle (`open`, any truthy value such as a form's
errors, starts it open), its count beside it; never a separate "Show all". With `line=True` it is
a fold under another part's line (a step's checks): the disclosure mark alone, ending the line that
already says its heading, its body under it, with no heading element and no frame. What it holds sits on
a panel like its neighbors: a fold of one table has the table's region, and any other fold is a
folded section, its body in the section's frame. `css` and `data_*` are the section's, on a
landmark that never pads itself, whatever `css` names: the frame holds the padding.

A section draws its head inside its frame, over a rule, and a table in its body reaches the
frame's sides.

`edge` takes a status tone (`{% section "Request" edge=entry.tone %}`) for a section that stands
out from those beside it while it is in a state, such as a request waiting for a decision. The
tone runs down the starting edge of whichever box frames it, and with no tone it has no edge.

`tracks=True` lays a section in the tracks of the grid it stands in: it spans them, its head
across them and its body's members in them, so sections one over another (the map's lanes) line
their members up through one declaration of tracks, the grid's, and none declares its own.

`fits=True` draws a section as wide as what it holds, up to its frame's (`section-fit`): a few
short fields and facts read beside their names, the room past them left to the page. Its facts keep
one pair to a row, and its title, a table's first column and its facts start on one line: the frame
is inset by the row toggle's gutter, where a table whose rows open holds its toggles.

A heading is plain words, never markup a filter draws (`|when`): `SectionPart` refuses markup in
it, and a template meets that only as it renders. A heading that names a moment gives it as
`moment`, in the `when` form `|when` takes, and the part draws the `<time>`: after the heading's
words, quieter than them (`{% section day.name moment=day.day when="day" %}`), or as the whole
heading when it has none (`{% section moment=month when="month" %}`). A page built in code builds
the same part as `page_parts.SectionPart`, its body drawn from `template` and `context`, and writes
`{{ part }}`. The part is the head, the frame and the spacing between, so a page states the
content and never the spacing, the frame or the count's look.

#### status_line

A page says how its thing stands in `PageMixin.status`, each part a value: the state in its tone
and since when, what it means, how old the reading is. The head draws them as one dots list, so a
part wraps whole to the next line.

### Values and words

#### cell_line

A fact in a cell with a quiet line under it (a name over its kind, a change over its risk) is `{%
cell_line %}`. Its words alone are `{% cell_line text=... url=... %}`. Markup is its block, its
second line after `{% detail %}`: `{% cell_line %}{% entity link %}{% detail %}Docker host{%
endcell_line %}`. The part draws that line on its own, so no page writes a break or styles a line
of its own. No template writes a `<br>`.

#### dot

A dot between two parts of a line is `{% dot %}` and a link's onward arrow `{% arrow %}`, each
written against its part with no space before it, since it draws its own that no line breaks at,
and a reader never hears it. A run of whole parts is `{% list kind="dots" %}`; any other mark is
the text of an `aria-hidden` element. Text built in Python joins its parts with `dotted(...)`
(`hq_sdk.ui`), and markup built in Python joins with `dotted_html(...)`.

#### facts

A band of facts (`layout="band"`) is every run of small labeled figures: a page's status facts,
its headline figures, a forecast's hours, the dashboard's glance. It is the few facts that sum up
a page or a part, each a cell with its label and mark over its value over its detail. Its cells
are counted into whole even rows on columns every row shares: four stand four across, two over
two or one to a row, never three over one, and N stand in a row once the band holds N of its
floor and the gaps between them. A band holding an
identifier (a version, a tag), or words with a run longer than its narrowest cell (a figure held
to its counted word), counts its rows on a floor as wide as one, so a short version stands whole
on its line and no word breaks. Each cell is its own stack, top-aligned, its value right under its
label, no taller than what it holds; a ragged line across cells is better than a gap inside one.

A band draws no box of its own: a box is the card around it, so a band outside a card draws none.
Anywhere but a card holding it alone (a section's body, a card holding more, the page's ground)
the facts stand apart by a gap (`--band-gap`) with no edges (`--band-rules`), their words at the
content's edge.

`size` sets the values: `small`, an even grid of small centered figures read across, as a
forecast's hours are, a note under one marked; `regular`, status facts; `large`, the headline
figures a page is read for; `lead`, headline figures led by the first, which stands larger and on
a row of its own where the band has no room for it beside them, and is one size with the others
where it counts nothing; `glance`, the readings beside a
page's title. Under 24rem a band reads as a list, each fact a row of its own, its
value beside its label; a value holding an identifier stays there only while it fits whole, and
takes a line of its own under the label where it does not. Small figures keep their grid, and a band beside a page's title its counted rows, two to a
row (a phone's head: label beside value, over a note whose run wraps whole parts to the lines it
needs). Headline figures (`large` and `lead`) count their rows on the floor what they hold
needs, so each label, value, legend entry and line of parts stands whole: a legend's entry or a
line of parts as wide as an identifier, anything else a short figure's. That floor widens only
the cell that needs it: where the band would hold one cell to a row on it, a cell that cannot
share (a legend, a value wider than half the row) keeps a row of its own, and
the others share rows two to a row on a short figure's floor, one left over taking its row
whole, so no row is left half empty. Of three or four led by the first, all
stand on one line where the band holds the lead at two such floors and each other at one: the
lead at those two, or its figure's width where wider, its bar of parts no longer than two, and
the others in even shares of what it leaves. Where not, the lead takes a row of its own, its
bar across it, and the others share the rows under it in even shares: two share a row where
each holds a short figure's floor, a detail wrapping at its words, and take a row each where
not; three stand three across where the lead holds a line of readings or a bar of parts. A lead
of four with no such drawing stands beside the first figure after it, each half the row, over
the other two, so no row holds it alone beside empty room; one whose figure is wider than the
room a third leaves takes its row, over the three. Beside
the lead each of the others is never narrower than its longest word and wraps its words in
its share, so none is pushed to a row alone. A headline's drawing, a run of dots or a line of
readings, stands beside its value as any figure's does, a run of dots in two rows at most where
one does not hold it, and takes the line under it only where the line does not hold even one dot.
Every `large` value is one size, and a figure alone on
a row narrower than it wraps at its words.

A domain's overview is a band of facts at `size="lead"`, in its contributor's order. Overview cards fit their available width, placing three domains side by side
when space permits; empty contributors take no space.

A band of facts beside a page's title (`glance`, the dashboard's) stands on the page's ground: beside
the title while its facts fit there, and on a line of its own under it, from the page's edge,
where not. Fewer than four readings take a column each as wide as four would, so two stand
together rather than at the far ends of the head.

A list, the default, is the facts about one thing, each label beside its value. It lays as many
pairs to a row as keep each a short label and a short value wide, so a few short facts fill a
wide frame rather than stacking down its start. The pairs stand in columns every row shares, so
each label stands under the label above it, and a list of fewer pairs than its columns spreads
them over the row; a column's label is as wide as its longest label and its value takes the
rest, so the values of a column line up. A value that is a run of several (a `labeled` or `codes`
list, addresses) takes the row. Narrower than two pairs it is one pair to a row. A
label with several values holds them as a list inside one fact. Code in a value is
a chip on each line it wraps to, so a value's first line stands on its label's line and
a label longer than its column wraps inside its own row; the value keeps a chip's end padding free at its end,
so a wrapped line's chip stays inside its column in any face. A list opened to read more (in a disclosure, a
popover, a dialog) or set above what a form changes keeps one pair to a row and sits
closer. A table row's small print, and an approval card's facts, which set its width
with its change, keep one pair to a row too. Where it stands
decides this, never an option, so the same summary drawn on a page and in a dialog takes each
one's spacing.

**Facts about several things are grouped by thing.** Where one thing is several (a machine HQ
declares that is a tailnet device too, a certificate and each place it is installed), what they
agree on is said once for the thing, and what each says apart is a list of its own under its
name, the tag's `heading`: a line in the list's voice, set closer to its facts
than to the group before it, with no box or inset of its own. A group with nothing apart is its
heading alone.

A line (`layout="inline"`) is a card's summary, the counts across a domain or the whole of HQ:
each fact one phrase, its bold value then its words ("3 rules"), agreeing with it, then a dot
and its detail ("1 Draft · 22 published"), a fixed gap apart, wrapping fact by fact, so a wide
card holds them on one line. Under the card's head it takes a rule above.

**A frame is filled.** A list of facts lays its pairs across its frame. A card of only a pair or
two shares a row with the sections beside it, so its values never end a third of the way across
the page. A record page's facts are a `{% card %}` that opens its `{% layout %}`, beside its
notes and related records. In a flow, a frame of facts grows into its row as every member does.

**A fact is declared, never written.** `Field(label, value)` beside a kind's read says a fact of its
record once, and its list's column and its page both draw it (`facts(record, *fields)`); a one-off
is a `Fact`. Its value is what it is: words, a `Phrase` in its tone, a declared state, `Code`,
`Quoted` words, a `Commit`, an entity's link, a `Linked` word, a moment, an amount, a count, a run
of them (`Listed`, `dotted`), several as a tuple, a line each, or why there is none (an `Absent`).
One that says nothing is left out by the drawing, never by a branch where it is declared. A
template can only place facts: it has no way to write one.

**A value is the short answer.** A state, a count, a version: never a sentence, never its label's
or its state's word again. The words that explain it are its `detail`, a line each, and a tone
other than neutral or good says why there. A value a domain object words is an `Answer`: its lead
is the value, its `because` the one line under it, and one that opens with the answer again is
dropped; a thing said in several phrases is `Answer.of(...)`, led by the most severe that asks
something of a reader. A figure that counts things takes a `Counted` as its label, which agrees
with it ("1 Draft", "2 Drafts").

**What a figure counts is a click deeper.** A list that grows with what it counts is an answer's
`each`: the value is the button that opens the panel holding it, so a cell is never taller than
its neighbors for how many things it counts.

A tone is its words' own, and the fact that opens with them takes it. A value that sets a link
among its words is drawn as words, its link underlined as one of them. A value opens on a
capital and words in the middle of a line are lowered, whatever case they are handed in; a name, an acronym, code and quoted words stay as written. A line longer than
its cell is a `Cell(cut=True)`, cut at its end and read whole from its tip.

**A figure may be drawn as well as said.** A `Fact` takes one `drawing`, beside its value or
under its detail:

- `Dots`, a part of a whole, one dot each. `Dots.of(filled, whole)` when the parts are only a
  count; `Dots((Dot(...), ...))` when each is something with a page of its own, which then names
  itself when pointed at and links there, beside the figure's own link on its value, and is
  drawn in its own `tone`. Beside a value the dots fill two rows at most,
  keeping those that need a reader, as the `dots` part's rules say. Where the column has no room for even one beside the
  value they take the line under it, so a figure's dots never reach the figure beside it (the
  survey's `into a neighbor`). A history is `Dots(..., ordered=True)`, as the HQ page draws a
  piece of scheduled work's recent runs.
- `Trend`, recent readings oldest first, drawn as a line beside its value, a headline's too,
  narrowing toward its least width before it takes the line under it, each reading saying what it
  is when pointed at.
- `AllocationBar`, the parts of a whole, drawn under the figure and its line as a bar with its
  legend set one under another (`partials/_allocation.html`), each part linking where it has a
  page. In a card the line and the parts share the line's row, so the figures beside it keep their
  lines level.

A drawing repeats what the value and its detail already say, so the words stay. An `icon` is on
figures only: headings carry none.

#### list

Each item is an `<li>` and nothing stands between them. A list with no item draws nothing, so a page
writes each `<li>` under its own test.

A plain list read down (a row's notes, a record's statuses, a section's records) is `{% list %}`.
Its `<li>`s each run their parts inline a small gap apart. An item that sets a link among its
words ("on example-host-01") is `<li class="prose">`, its link underlined as one of them; a link
alone in its item stays the whole of it, in a notice too. In a table's cell its items
are the cell's own lines: a status and the line under it, links one to a line, a name's notes. They sit at the row's rhythm with no gap, and a line that
holds a link is a target tall. `below="Label"` makes a `down` list a block the open row shows
under that label.

A run of whole parts read across one line (a fact's links, a row's context line, a band's
details) is `{% list kind="dots" %}`, each part an `<li>`, with `muted=True` for one said quietly.
The stylesheet draws the dot in the gap before each part, so no template writes a separator and no
line opens on one. The facts a page states under its title (a record's state, a machine's
addresses) are `{% list kind="dots" muted=True %}`, written by the template its view names as
`page_aside`, where the stylesheet sets it small.

A row of places to go (the dashboard's links, a saved copy's own pages) is `{% list kind="chips"
%}`, each item an `<li>` holding one link, `{% entity url|outside label=... %}` for a page outside
HQ. Each link is a chip, a target by its frame and never underlined at rest, and an outside one's
arrow sits quieter than its name. A run of names inside a line stays a `dots` list.

#### listed

A run of things or names a view hands over whole (a container's hostnames, a node's tags, the names
a credential lacks) is `{% listed items kind=... %}`, never a loop that writes what stands between
them: `dots` runs them on one line, `codes` sets names in code, `words` says them in a sentence as
"a, b and c" (`last="or"` for "a, b or c", `mark="."` for the sentence's mark, held to the last
name). `of="service"` makes each name a link to its page. A name that is a `Phrase` is drawn in
its tone, as written. Items each drawn with markup of their
own are a `{% list %}`'s `<li>`s. No template chooses a separator of its own.

A sentence of names that grows with what HQ reads (connections it could not read, records left
unchanged) takes `counted="connection"`: its first three names stand in the sentence and the rest
are said as their count, "a, b, c and 4 more connections", a button whose panel says them. The
panel opens over the page, so nothing on the line moves.

#### muted

Words in the muted voice that name nothing (a context line beside a value, a sentence under it)
are `{% muted %}...{% endmuted %}`, a line among other words, or a paragraph with `element="p"`;
`css` adds the classes of where it stands (`narrow-more`, `row-more`). What names a
value (`.fact-label`, a tile's label, a `<dt>`) is the same voice, drawn by its own part.

#### partials/_change.html

**A change is one primitive.** A value and the one it changes into (a running version and the
newer release, an installed package and the version that fixes it) is `{% include
"partials/_change.html" with from=… to=… %}`, with `code=True` for identifiers and `url` to link
the new value. Old value, arrow and new value share one baseline. A narrow line breaks only between
the two values, with the arrow kept beside the new one, or on the line before it where the two do
not fit together, so a value breaks only where it is wider than its line alone. A reader hears
"1.2.3 to 1.3.0" rather than an arrow.

#### partials/_empty_state.html

**Nothing empty takes space.** A panel with nothing to show is not drawn: the page closes up rather
than carrying a card that says "nothing here". An empty list says whether its own search or
filters emptied it, and offers the way back. A page with nothing yet says what is missing and,
where it can, what would fill it and where (`message`, `why`, an action); controls that only make
sense over data wait for the data. An absence where a value would stand (a fact, a cell, a row) is
the same part with `inline=True`: its words, quiet, in the line that holds them, with no frame.

The message is the fact alone, one sentence ("No playbooks adopted yet."), with no how-to after
it: the action and the page's controls say what to do. An absence that has a reason (nothing
read yet, by what and how often; cannot be read, and why) is `absent=`, an `absence.Absent` the
view hands over, drawn as every absent value is.

#### partials/_identity.html

**An account is named by this part.** It draws its picture (a `data:` URI or an HQ path, never
another host's address) and its name, with a state beside it drawn by `{% status %}`. Its handle
leads to it, then a line in its own words. In a card followed by a band of counts (`{% facts
layout="band" %}`), the two share one line once the card holds the identity beside four counts
across, as the Starred page heads with your GitHub profile, and the band takes the line below when
narrower.

#### partials/_linked_text.html

Every free text written by hand (a record's notes, a message sent through the contact form) is this
part, over the text's runs that `application.where_it_runs.named_links` finds: each name a link as
every mention is, and its line breaks kept.

#### partials/_reading_age.html

**A reading speaks of its age only when a reader must act.** Wherever a page shows what was read,
its age is this part, over the reading's `Freshness` where the page has one. A reading on time says
nothing; past the line `application.freshness` draws for its kind it leads with what is wrong, "Out
of date", or "Could not be read" where a try failed (`tried`), in the attention tone, and the
moment follows in none: "Last read 3 days ago", with when it was tried. A kind whose
moment is the fact, a liveness heartbeat such as the controller's, declares it on its cadence
(`ReadCadence.heartbeat`) and is said while current too. `at`, the moment alone, is for the place
a reading's moment is what is shown (a "Last read" column or band); how often a kind is read is
said only there, on the reading's own row.

#### status

**A state is a pill drawn by `{% status %}`.** `{% status row.state %}` (`status_pill`
from Python) says the state in sentence case (`labels.capfirst`), whatever its source wrote:
Docker's "exited" reads "Exited" beside a model's "Done". A pill holds one declared state, a
`Toned` member carrying its words and tone (a machine's `MachineState`, a model's status as
`TonedChoices`), so it never wraps: any other words are drawn in their tone, never a pill. A state
is drawn only in the tone of the words it leads with: words from data carry theirs, a `Phrase` or a
`Toned` member (`{% status sight.said %}`). `tone=` is written only as one value with the words:
a quoted tone beside quoted words (`{% status "Problem" tone="attention" %}`), or the tone of the
value the words are read from (`{% status verdict.label tone=verdict.tone %}`), as an answer's part
holds both. The tag refuses any other: a tone set on words from data, or read from another value. Several parts are one label (`{% status "HQ
expects" desired tone="serious" %}`); `href`, `title`, `tip`, `css` and `data_*` say the rest. No template or module writes a pill by hand. A pill or a chip sets its own
line height (cards.css), so it is one height wherever it stands, in a cell or beside a run of links
whose line is a target tall; that line keeps its height around it. With `chip=True` it is one of
a record's names (a technology, a domain, a role) as a neutral chip, said as written and taking no
tone, so no template writes a `.tag` by hand. With `pill=False` a declared state is its words in
its tone, as a headline or a line of text says a state. The sentence that says what a state means
takes the same tone beside it. A drifted record's title line is its state and what changed, both
in its tone, as parts of one `.dot-list`, so the sentence shares the state's line where it fits and
wraps under it where it does not. With `icon=` a mark (`partials/_icon.html`)
leads those words in their tone. So a table cell says its state by its mark as well as its
color, as a container's standing does ("1 serious" after a shield). With `ink="context"` only the
mark is toned ("Up to date"), and with `shown=False` the mark stands alone, its words said only
to a screen reader, as a certificate's check after the name it serves is. A first part that is `Code` (a key, a hostname, a version) or `Quoted` is said as written. A cell
that is a state is `Cell.state(member)`: a note its state needs is a line under it, which
wraps between its words and never inside one. *Catalog:*
`status/icon`.

### Lists and tables

#### change_table

A change's before and after is `{% change_table preview %}`, in the section around it. Each
value that moves stands under Field, Before and After, how each row stands under Status (its
kind of change, or once its request is settled how that stands, `ChangePreview.stands`), or
beside its field with no headings where nothing stood before. Each column is as wide as its values, so a
value is read beside its field (`DataTable.packed`), and the value replaced is in view at every
width: a column where it fits, a line above After on a phone. A redacted value is said only to have changed, and a document
that would not parse is shown as its line diff. A comparison of many records of one kind (the
adopted playbooks, from `approval_review.grouped`) names each field a record moves by the
record and the field ("Empty a cache › Access"), says a record that comes or goes whole on one
row (its name and its summary, its fields folded under it), and names the ones that stay on one
line under the table. A record a held request's warning names has its rows marked for attention
(`data-attention` on the `tr`), and the card does not say the warning again. The rows keep the
change's own order. A preview whose rows are part of a larger change (an app update's pins, its files on GitHub) names
the whole as `more_label` and `more_url`, a quiet link in its foot. An empty preview says why it is empty (`ChangePreview.nothing`), or
draws nothing where its title says all of it. What a row leaves out for its reader is
said under its field (`ChangeRow.note`). A value cleared is Empty under After, and one HQ has
not read is Not read under Before.
An approval card and an audit event draw it.

#### data_table

**A table fits its box, at every width.** No screen width is asked anywhere in the table
primitive, and nothing is measured: a table is a grid of its columns' tracks, each row a subgrid
of them, the same with script and without, so every cell stands under its column's heading and a
column is one width down the table. No width is computed in Python. Its columns are sized as
Primer's DataTable sizes its own (`auto` beside `grow`): each column starts at its widest value
whole, up to its share (`--share`: its region's width over one more than the count of columns it
shows, `data-columns`), every column grows alike toward its values whole, and the room left past every
column's values goes to the column that names the rows, which is `auto` where every other is
`fit-content(100%)` (tables.css). A table of a few short values read beside their names (a
change's fields) is `DataTable(packed=True)`: its naming column is as wide as its values too, and
that room goes to a last track no cell stands in, which each row's rule still crosses. The grid has a track for each of `table_layout.TRACKS` columns
after a row's tick-box, a row's controls among them, and a table that declares more is refused,
so no column is drawn over another. A figure, a date and a row's controls keep their line, so their
columns start whole past any share. A column of chips a row cuts (below) starts at half the spare
share more where no row's controls need it, since a cut value loses what a wrapped one keeps. The columns counted are a table's
headings, or with none its widest row, less one with nothing in any row, one ranked to leave at
the region's width and a `wide-only` one in a narrow box, so together they never start wider than
the region, and a value wraps, or a chip is cut, only where the table has no room for it.

A run of short parts in a cell (a project's technologies, what a connection reads) is
`Cell(fit=True, parts=...)`, a dotted run. No count decides how many show: its first three size
the column and wrap with it, the rest ask the column for nothing and show as many as their line
has room for, each whole, and the row opens only when one is cut.

The region turns a table's ranks (`Field(drop=)`) into at most four levels from the widest
(`data-drop`, `table_layout`): its first rank leaves while the region is narrower than 64rem, its
next below 56rem, then 48rem and 40rem, by four container-query rules written once in tables.css,
and any rank past the fourth leaves with it. So a narrow box holds only the columns a row keeps.
Nothing is measured, so a column may leave a box that could still hold it. What leaves shows on
the row's open line. The gates fail a table that runs past its card.

A column its headings rank none for leaves by the rule `leaving_order` follows, after every
declared rank and only at the narrowest widths: its far column at the widest of them and its
nearest below 40rem, so a table keeps every column until a narrow box and a hand-written table
needs no rank of its own to fit a phone. A column holding a button stands,
since a cell held back holds none. This is the column-priority pattern of jQuery Mobile's and
Tablesaw's column toggle (six priorities, each shown from a set width, the columns with none
persisting) rather than their reflow mode, which stacks each cell under its label: at every width
a table is a table, its naming column and the columns it keeps side by side under their headings.
Below 36rem the table is in a narrow box (below).

What is marked `narrow-only` shows in a narrow box alone: a few words in the cell that names the
row, standing in for the columns that left (the audit log's action under its name). What is
marked `wide-only` leaves a narrow box outright, held for no toggle, since what it says is on a
page of its own.

A table of marks (`data-marks` on the table: one row a thing, one column a period, a mark in each
cell, as the cadence matrix is) centers every heading but the names over its column, and its
cells stand closer in a narrow box and where it shares a row with a chart
(`data-marks="compact"`). Its older periods are `wide-only`, so a narrow box keeps the newest
three.

The region marks each body cell that says nothing (`data-blank`) and every cell of a column blank
in every row (`data-blank-column`), which is not drawn. Each body cell carries its column's kind
(`data-kind`), so a figure aligns under its heading on fixed digit widths and a value is cut by
its kind, with nothing written on the cell by hand.

Since a table fits, its region is no scroll box and its heading pins under the page's chrome (a
scroll box in either axis would pin it to the region). Only a region declared a pane, or a
chart's (`chart=True`), scrolls, and pins its heading to its own edge. A region that scrolls takes
focus, named by its table's label so the stop says what it holds, as the focusable scroll box of
the usual responsive-table pattern is; a region that fits is a plain box. The stop is a `group`
where that pattern writes `region`, so it is no landmark: the section or card around a table is
one already, often by the same name. *Gates:*
`test_a_region_that_scrolls_is_a_stop_named_for_its_table`,
`test_a_section_and_the_table_in_it_are_one_landmark`. A pane (`pane=True`) is as tall as its rows
up to a fixed reading height, as a ledger is, and scrolls past it. A table is never
swiped through: in a narrow box its ranked columns have left. A column of words every row must
show, such as what a change sets (its After; its Before is spare and leaves first), is a
`key-col`, which takes no rank and never leaves, nor does the closing figure of a table that marks
none: a table whose kept columns cannot stand at a phone's width declares too many keys.

A key/value table (row headers, no `thead`) sizes its label column to its longest label.

Every row is ruled from the next, a row group's heading included; only the table's last row and a
row whose open line follows it draw no rule, since the card's edge or the open line ends them. A
row's open line holds what left the row: its list of columns (`.row-columns`) is drawn only while
one of its entries is, so a row with nothing gone opens to its controls alone and no empty box.

**A narrow box keeps its rows under their headings.** Below 36rem of its region (the
`table-region` container query in tables.css) every column a row can spare has left for the row's
open line, and what stands is the naming column, each `key-col` (or the closing figure), a row's
state (its pills, a date, or any column under a heading of kind `status` that declares no rank
in a table that ranks its others) and its controls, each under its heading. A column whose rows
each say a moment is a date (`date-col`, which `DataTable` writes), never ranked to leave unless
declared. A column of a row's choices (a field it fills in in each row, or the words standing
where one cannot be, as the agent rules draw a column per agent) stands each choice on a line of
its own beneath the row's name, named by its column (`data-field`), so the row keeps every one
however many columns there are. A table of three such columns or more is in a narrow box
sooner, below the width they ask (`table_layout.FIELD_ROOM`, `data-narrow-below`), so its
choices stand on their own lines before they run past its region.
A heading of kind `status` that declares a
rank is one of a row's secondary checks: it leaves at that rank, whatever its cells hold, and no
later than the table's last ranked column, so a row's own state is declared with no rank and its
checks with one. In a narrow box a pill is as wide as its words up to its column's share, wraps
between them past it, and is never narrower than its longest word, so a row's name is whole before
its state is. Below every rank's width (20rem) the state goes to the open line last; a key never
does. A hash or key with no break in it may break anywhere (cuts.css).

A table's headings, cells, open lines and group headings keep their roles in its grid (table,
row, column header, cell), and its heading pins. A narrow table whose rows
hold labeled controls (below 48rem where a row holds four, which ask a line of their own sooner)
gives them a line of their own: a row's labeled controls take its last line, on
a line of their own from where its name starts, in every row alike, the row's pad under them,
wrapping only between whole controls. A row of icon controls (a star, the order arrows) keeps them
at its end on its first line. *Gates:* the survey's `tables` (each cell a row shows stands under
its column's heading, and no row draws a column's label), `overlaps` (what two boxes draw never
crosses) and `row state kept` (a key or a state never leaves early, and a field its row fills in is never hidden).

**Opening a row moves no column.** An open row keeps its cells as they were, but for a clamp,
which it releases in place, and, in a narrow box, its `narrow-more` parts, which it shows in
place, each on a line of its own that asks its column for no width. What it holds back stands on
the line drawn after it (`tr.row-detail`), whose content asks its columns for no width: the blocks
the server moves there, then an entry for each cell that holds something back, under its column's
name. So every column keeps its edges and every other row its height. *Gate:*
`test_opening_a_row_moves_no_column_and_no_other_row`.

A closed fold's rows are hidden and no height, and still size their columns, so opening it moves
no column (*Gate:* the layout gate's `opens_every_fold`). So their controls would widen a column
shared down the table for every row, and a table of one column with no headings, whose rows each
say one thing (Notifications), may draw each row's controls at the end of its line
(`DataTable(controls_per_row=True)`), after its words, which give way first: no column is shared,
so opening a fold moves no other row's words or controls.

The server writes each cell once. A cell cannot also stand on a line beneath its row, so
tables.js copies what the row holds back onto that line as the row first opens (or as it arrives
drawn open), from the one frame the region draws (`template[data-open-line]`): each cell of a
ranked column, shown where its column has left (`data-drop`), and each cell holding a
part only the open line shows (`row-more`, `line-rest`), shown always, what the row's line already
shows of it only once its column has left (`data-row-shows`). A copy draws no id twice. A cell
held back holds no control, which a copy would draw twice: the region refuses one, so a button
stands in place or moves whole (`row-below`). A row's open line a script adds is
`{% open_line %}`. *Gates:* the byte budgets `ROW_BYTES` and `CHROME_BYTES`
(`test_table_contract.py`), and `test_a_table_names_the_cell_or_the_value_it_cannot_draw`
(`test_part_refusals.py`).

- A `row-below` block, which the row's line never shows, and the row's editor are moved into a
  line the server draws after the row (`tr.row-detail`, `drawn_tables`), shown while the
  row is open: the blocks first, then each labeled block under its label. A row holding a block
  says so on its `tr` (`data-below`), which shows its toggle. A block's stacked parts are spaced
  by their list's gap, with the cell's normal pad after the last part.
- A table whose line is the rest of what a row says and does (`data-line="flat"` on the table)
  draws it flat: one column on no panel, the buttons of its parts side by side, and on a phone
  each the line's width, one to a line.
- The browser's find does not reach into a closed row: what it holds back is not drawn until the
  row opens.
- A part that reads differently on the row's line and on the line beneath asks where it stands
  (`@container style(--cell: line)`, or `open`), which the table primitive sets on its cells, and
  never names the table: an ask's note says its word alone on the row's line and its sentence
  beneath.

A row's opening is its only disclosure. What is shown only once a row is open is marked
`.row-more` (a word, a list item), or `.row-below` for a block, which opens on the line beneath
the row at the table's width. Never a `<details>` inside a cell.

**A table is laid out before any script runs.** Nothing is measured to lay a table out:
`tables.js` only sorts, selects and opens rows, and loads deferred (*Gate:*
`lint:js`). A table is a `DataTable` its view declares, never one
a template writes.

A long value in a cell (a line past `table_layout.LONG`) wraps, and in a narrow box is held to its
third line by a clamp with its mark (`.cell-clamp`, cuts.css), its whole value where its row
opens; a wide box holds it whole. The name a row is read by is never held, nor is a row with no
toggle (a table with no headings, a fold's head), so their values wrap whole, and no cell carries
its value again as a title. Only words are held: each part of words in it (`data-cell`) is clamped
on its own, so a pill or a toggle beside them stays whole, and a cell holding such parts is the
clamp itself, with no box drawn around them. Any other value wraps where the browser breaks it. A
figure, a date or a control is never cut: its column is as wide as it is.

An identifier the row is read by, in a row of many columns (a container's image), is
`code.cell-whole`, which the clamp never holds.

What each part of a cell is decides how it wraps, and the region marks it (`data-cell`,
`table_layout`). The stylesheet keys its cuts, holds and wraps on that mark, never on a
page's class or a cell's tags. The row's `name` is the value of the column that names it, words or
a link to its record's page, drawn bold whether or not it links, which no table declares; an
identifier drawn as code, a sentence (`role="prose"`), a muted note, a moment or a state there names nothing. Free text (a message, a record's words) is declared `Cell(role="data")` and marked `data`;
what a row means in words is `Cell(role="prose")`. A context line is a muted cell. A table declared
later sets as every other does by declaring those, and `lint:css` refuses a table primitive rule
that tells a cell's part by anything else. A long value breaks a digest or a link
in it wherever it must, so it never holds its column wider than its box. An identifier in a
prose column waits for the open row (`row-more`) rather than holding that column at its cap.

A run of links longer than the count its template declares folds behind "+N", and a stacked list
longer than four shows three and "+N more". A row that holds anything back gets one toggle that
lifts every cut and opens every fold in it.

An open row and the line beneath it hold every box in them to its cell, in one rule of the table
primitive (`surfaces.css`). No box asks for a width of its own or grows wider than what holds it,
and a chip is a box, its padding inside that width. So nothing there runs past or over a cell at
any width, whatever a page's own rule says, and no page sizes a box inside a table. `lint:css`
refuses a width, an inline size, a flex basis or a grid's columns on a selector that reaches
inside one (`.data-table` and a combinator, a cell, `.row-detail`, `.row-columns`). Only the table
primitive's sheets may set them (`base.css`, `cuts.css`, `figures.css`, `tables.css`,
`surfaces.css`). *Gates:* `cells` and `cell labels` in the layout survey, read with rows open by
`dev:look --expand`; `lint:css`.

An intrinsic size (`max-content`, `min-content`) goes on an element inside a cell, never on the
`td`. Chromium ignores it on a table cell and WebKit does not, so the two engines would size the
column differently.

A chip on a row's line, in a row whose name links its record's page
(`data-chip`: a readout drawn as code, not part of a sentence, outside the line beneath an open
row), is one line, cut with an ellipsis where its column lacks room, open or not, since the
record's page shows it whole. Its column asks for nothing at its narrowest and the whole chip at
its widest, so it is whole wherever the table has the room. A chip in a row that links no record
wraps whole and holds nothing back. *Gate:* `cut and closed`.

A box set in a line that cuts what it holds (an inline block whose overflow is not visible) takes
its bottom edge as its baseline, so its words ride above the line's. So it is set by its top
(`vertical-align: top`).

A pill is as wide as its words wherever it stands, in a cell alone or beside words, and is one
box: a pill longer than its column wraps inside its own paint, never into two pills. *Gates:*
`a_table_fits_its_box_at_every_width`,
`test_a_blank_column_is_not_drawn_and_a_short_word_is_not_split`, the survey's `sideways`, and the
page crawl, which fails any `.data-table` outside `.table-scroll`.

A region whose tables hold no row draws the one empty state (`partials/_empty_state.html`) in their
place, so no page draws headings over nothing. Its `empty=` says what is missing in the page's
words, with `remedy=` (or `action_url=` and `action_label=`). `filtered=` with `clear=` says its
filter emptied it, with the way back. A table whose rows open an editor (`Row(editor=)`) is a
region of the page's own (`data-fragment`, its id from its label), so an editor opens, saves and
closes in place.

What holds for every row (how a figure was reckoned, what a test corrected for) is the table's
`note`, said once beneath its rows and never repeated in each row's open line. A state every row
of two or more says alike (a column of states, or of pills, past the one naming the row, each
cell the same one word or pill) is said once above the rows, for more than two as true of
every row ("All 6" before the value, and its column's heading where the value is words with no mark, as in
"All 13: TTL 1 hour"), its column gone (`DataTable.shared`), so no column repeats one word down
the table and the line never reads as a state of the table itself.

#### filter_bar

**One filter bar.** `{% filter_bar filtered=... clear=... shown=... total=... %}` draws the page's
controls in one order: the search, then its selects, then its toggles. The search is the bar's
own: `search=` the words it is named by and shows empty, `query=` what was asked, sent as `q`, and
`autofocus=True` where it is the page's first act. Then come one Filter (or the bar's own `verb=`
for a bar that asks a question rather than narrows a list), Clear filters back to `clear` when
anything is set, and the summary at the row's end. A bar with a search puts what follows it after
`{% choices %}`: those choices, with the button that sends them and Clear, stand on the search's
row while it holds them all, and otherwise fold behind one Filters control, a popover panel under
the bar that sends without a script. That button reads Apply unless the bar names its own verb, so
Filter never stands beside Filters. The control counts the choices that narrow (a select off its
"Any", a table's filter with a box ticked, a set of toggles with one off, a ticked toggle), so a
folded bar never hides that its list is narrowed. The panel's id is drawn from the names its
choices send, and from the bar's `id=` where a page draws two bars sending the same names, as a
page of maps does.

The fold is the layout's own measure, never a width written for one page: the bar's sizer, an
inert copy of the row unfolded, takes the room the row needs, and the choices fold exactly when
what is left is none, which is where the row would otherwise wrap. The bar asks beside its summary
only the room of the search and the Filters control, so the summary shares the row where it fits,
as Notifications' count does at a phone. The panel is drawn as the header's sections are: inline
while there is room, a popover once there is none (base.css). A bar with no search, or nothing
after it, keeps its controls in a box of their own, and the button that sends them with Clear is
one line: beside the controls' last line where the row holds both whole, else under them, so a
control is never cut beside it and the two never part.

The summary is the part's words: "`shown` of `total` shown.", unsaid where `total` is none or
where nothing narrows and every one shows. Then, while some are left out, comes the one link that
shows every one (`more=`), as the map's main lanes leave out its context. Last are the page's own
facts about what shows (`{% summary %}`, "1 needs a look."), never a count of its own. A page passes counts and links, never
the sentence. A list's table toolbar is the same bar, its count its pager's. A state no control
holds is the bar's `keep=`, the query's other fields as the view hands them, each sent again while
it has a value. The search takes the line's room; every other control is as wide as what it says,
a select its longest option. A control the script shows only once it has something to act on is
drawn `hidden` in the bar and stays so.

#### history_table

Every table of audit events is this part, its rows the ones the audit log draws (`history.table`,
drawn by `{% data_table %}`): the audit log, an event's other events, a record's recent
changes and a run's chain. On a phone only What and When stay, so What's second line says how it
came out. Each group (`history.HistoryGroup`) is a `tbody` under its heading row where it has a
label, its count every row of history it draws (`HistoryGroup.count`, which a section heading
the table reads too), and a group that starts folded away (`folds`) marks each of its rows as
folded under its heading. An event that changed things heads them: its gutter holds the fold
rather than the row's own toggle. A fold carries at most `history.SHOWN` of what the event
changed, and a last row counts the others and links to the list of them all. Each row's User,
Action and Message are one audit row's: the line's own row, else its newest, so a row names who
did what it says, its "approved by" opening the approval's entry where one was decided. A chain's
steps run oldest first, each later one's time how long after the first it came; each step and
the rows beneath it open the one page that holds the whole step (a run's, an approval's entry,
else its record's), and a title opening the page the table is drawn on is no link. Its headings
are `history.COLUMNS`, without who did each where `hide_who` is set or its reader may not read
the audit log.

#### open_line

The line a row opens to that a script adds is `{% open_line %}value{% endopen_line %}`, the line
the region draws, so it is the same part: a frame the script clones for a row that comes to hold
something beneath it once drawn (ask.js), setting the label and width.

#### partials/_link_chips.html

A page of HQ's own opens in place, and any other says it leaves.

#### partials/_notifications.html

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
outcome was shown, then what is urgent while the whole is three or fewer. How many more the head
counts stands under the rows, a link to their page. There a row is its title, what it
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

#### partials/_row_actions.html

A row reads from its first line: the toggle stands there, so every cell is set at the top, and no
page sets its table's cells otherwise. What can be done to a row's record ends the row as
`Row(actions=)`, under a heading of kind `control`. Each is a `PageAction` drawn as a
compact control with its middle on the first line's. A row's controls stand side by side on one line,
which their column asks for, and the words beside them wrap first; in a narrow box they take the
row's last line. Every row's controls end on one edge, and each draws its edge of its own but the
last, which is quiet only when it sets the row aside (`put_away`, a button). A cell of the row's
actions is a control whatever its heading says.

**A row's controls stand in the row.** The rows' actions, or a column of kind `control`, stand at
every width in the row, every one in the row's cell, with its order and mark, side by side on one
line, all one size. A label keeps one line, uncut. A field a reader fills in (a select) is the
row's value, so a column holding one never leaves, and in a cell it fills its cell and gives way
with its column. The reader's way to dismiss a row (`Row(put_away=)`, Notifications' Dismiss) is the
last of its buttons, drawn quiet; alone on a row's line its words start at the name's edge.

A row's own arrangement (a favorite's star, the pair that moves it) is no part of the cell that
names the row: `Row(mark=)` and `Row(order=)` draw it first in the row's controls column, the star last of
the two, a `RowMark` and a `RowOrder` (`application.pages`), so the table sizes and counts it and
the name keeps its column's whole line.

#### partials/_row_group.html

Rows that belong to sections share one table as a `tbody` per group, headed by
its `Group`'s label and count, which spans every column the headings declare. They are never
two tables kept aligned by hand. A table's only group is headed only where its heading says more
than its rows (`Group.says_more`): uncounted, or with a link, a weight, a fold or
what its rows share. What holds for its rows alike (the machines each step of a run changed) is
said once beside its name (`shares=`), never on each row.

Rows that belong under one row name it (`data-folded`) and show while it is open
(`data-folds`, its toggle in the same gutter as the row toggle); with no script they all show,
and so does each row's open line.
A group folded away is `Group(folds=<id>)`, its rows naming that id.

#### partials/_row_select.html

A cell of fixed width, so selecting moves nothing. A row with no key keeps the cell empty.

#### partials/_row_toggle.html

Every row that can open has its toggle drawn by the server. A table with headings whose rows can
hold anything back (a column that leaves, by its rank or the region's, a long value a narrow box
clamps, a part only the open line shows, a block moved there, an editor or a fold) keeps the
gutter in the column that names each row: the region marks that column's cells `row-gutter` and
draws each row's toggle last in its cell, so no table can hide a value without the way to read
it whole; a table with no headings keeps it in its first column. It shows only where opening the row shows something now: a cell whose column has left, a
`narrow-more` part in a narrow box, a `row-below` part, a part the row never shows, a clamp in a
narrow box, or a fold. A wide box clamps nothing, so a row owes no toggle there for a long
value.

The toggle stands in a gutter every table keeps before its first column, whether or not a row of
it opens, so the names of every table in a region share one edge. The gutter follows from the
server's markup and the box's width alone.

#### partials/_table_heading.html

Each column that may leave has a rank, 1 first (`Field(drop=N)`). A table that declares none
has its order derived by the region (`table_layout.leaving_order`): `optional-col` first, then
from the far end. It never lets go the column that names the row, one marked `key-col`, the
closing figure of a table that marks none, a row's state or its controls; the region turns the
ranks into the widths each leaves at.

**Every table sorts.** A list its server sorts has links in its headings (`Field(sort=)`). Every other
heading has the same control, looking the same, drawn as a button, which the region keeps only
where the table holds two rows to put in order, counted across its groups. A column of controls
and a heading named for assistive technology alone have nothing to order, and
`DataTable(keeps_order=True)` keeps a table's own order, as a list page does with the one page of its
server's order it holds and a change table does with a change. `tables.js` sorts the rows on
the page: ascending, descending, then as they came. A cell whose value is not its words carries
it as `data-sort` (`Cell.sort_value`): a moment its instant, an amount its sum, words a figure's
function wrote (`Figure`: `money`, `measured`, `counted`, `Span`, `span`, `when`) their
number, and `Cell(sort=)` any other. Every other cell sorts by the words it shows, compared as
written, never parsed for a number or a date. Sections keep their own rows.
*Gate:* `test_any_table_sorts_by_a_heading`.

Rows selected together (`data-selectable-table`) start with a column of tick-boxes: the heading
that selects the rows on this page, then each row's, keyed by `Row(key=)` (`DataTable(selectable=True)`).
On a list, selection follows those keys across searches, page turns and live reads. Even an
empty result keeps the count and the controls to copy or clear the selection.

#### partials/_table_toolbar.html

**A table's filter is a popover.** Its button names its panel with `popovertarget`. The panel
(`popover`, its id `table-filter-<name>`) opens in the top layer, placed against the button by
anchor positioning. It sits below the button from its left edge, or from its right edge when that
would cross the screen (`position-try-fallbacks: flip-inline`, which the browser decides against
the viewport). The browser dismisses it on an outside press or Escape, and the fragment primitive
shows it again after a swap that replaces it, found by its id, so a ticked box leaves its menu
open. No script places or closes it.

**A filter whose values grow with the records is typed.** A `typed` `ListFilter` (a
subject, a delivery id) draws a panel holding one search field for its value, matched whole by the
list, so the page weighs the same however many values the records hold. A list that declares its
span (`ListSpan`) draws one more such menu, named for the moment it narrows by, with a date-time
field for each bound, `since` and `before`, in HQ's time zone.

**A field is found by the name it is sent as.** The list's own search and a typed filter are
both search fields: the search is the one sent as `q`, a typed filter's is sent as its filter's
name. A script or check that means one finds it by that name, never by its type or whether it
shows.

#### partials/_toggle_set.html

No chip walls: a set of on-or-off choices is this part, checkboxes in a row of their own words
under one hidden legend, named (`name=`) when Filter sends them and unnamed when the page's script
narrows what it already holds.

#### row_editor

**A row's editor opens under it.** A row edited on the page declares `Row(editor=RowEditor(...))`,
drawn as `{% row_editor form key label=... action=... verb=... field=value %}`: a press in the row's
controls, first of its actions, that leads to the page with that row's editor open (`?edit=<key>`,
the other query kept). On that page the region moves the form
(`.row-editor`) into the line beneath the row and draws the row open, its toggle saying so, and
with no script that line shows, since no toggle can open it. The view declares one form for the
table, drawn for the open row alone. It holds the values the row gives by field name, or what
was sent when it is bound. Its ids carry the row's key, so none is drawn twice. A region that
holds an editor's press is a region of the page (`data-fragment`, its id from its label). So with
script the press, the form and its Cancel are answered there through `fragment.js`'s own paths.
The form posts `next`, the page with the editor closed. *Gate:* `part/row-editor-open`, and
`test_part_refusals.py` for a value its form lacks.

#### switch

`{% switch label=... %}{% choice url=... current=... %}...{% endchoice %}{% summary %}...{%
endswitch %}`: a row of links to the same view (a window, a status, a tab, a sibling), each a
`scope-chip`, the current one `aria-current="page"`, a choice's `count` beside its chip and its
`note` and `mark` inside it. A choice of the view's state is a `.scope-chip`, never a chip of
places to go.

### Figures and calendars

#### partials/_calendar_sources.html

A `{% list %}` of the sources, each a menu row's `{% button %}` with `post` and `pressed`, its box
in its series color, or its swatch beside its name for a reader who may not choose.

#### partials/_chart.html

Every drawing's legend is `partials/_chart_legend.html`, given the drawing, which says its keys
(`legend_keys`, each a `drawings.LegendKey`): a chart's series, a path's ordered bands, a
calendar's kinds and its missed mark, a whole's parts with each figure, share and link.

Spatial drawings use the same chart frame as time series: `PathChart` supplies paths, markers, an
optional scale and its named bands, which its legend keys. The drawing makes no outside requests.

A chart's value axis is `chart_numbers.Axis`: round steps of 1, 2 or 5 times a power of ten, each
tick written with its unit's sign ($40k, 80%), and the unit's words said once over the axis.

A bar's category label wraps in its bar's column, between its words and never at a no-break
space (a day as `when_day` writes it). An axis too crowded for its card thins to every other
label, then to its first and last, at the frame width its labels need (`Chart.half_at`,
`Chart.ends_at`, reading the longest run a line keeps whole, `labels.longest_run`); the
table under the chart names every one.

#### partials/_connection_peering.html

**A connection is its two ends and the link between them.** It draws You, the link and HQ side by
side, the link in its network's color and the verdict's. It stacks the three in one column when
its own box is too narrow for them, wherever it is drawn. Its `#carriage` is a fact's value: which
network the link rides over, with a lookup of the address a link across the internet comes from.
The dialog's shell before the panel arrives (`partials/_connection_loading.html`) is the panel's
own box.

#### partials/_dots.html

**Beside a value a run of dots fills two rows at most, each as full as its room allows.** The
dots wrap in a row with a gap, a target apart where they lead somewhere. The run is a size
container, and the step table in `surfaces.css` (one `@container figure-dots` rule for each
count a row holds, from that count's dots and gaps) draws the dots two such rows hold; a dot
past them is not drawn (`display: none`), so no hidden link is reached.

A filled dot is drawn in its thing's own `tone`: green healthy, amber needs attention, red has
a serious problem, gray where nothing checks it. An empty ring (`filled=False`) is a machine
that is away or not monitored, or a run that failed. Which are kept is `Dots.drawn`: those that
need a reader, then the empty, the healthy and the gray, and of a history (`ordered=True`, in
its given order, oldest first) the latest. Drawn, the healthy lead. Beside a value a run asks for one dot's room, so it takes
the line under the value only where not one fits beside it. In a table's cell a run is drawn
whole. The figure beside the dots says the whole.
`partials/_dots.html` draws either, wherever it stands: beside a fact's value or in a table's
cell.

#### partials/_meter.html

**A proportion is a meter.** A share of a whole, or of the largest of several, is a `<meter>` of its
`value` against its `max`, which the browser draws from its value, so no template writes a width; a
share too small to round up still shows. Given `marks` (each with a `tone`, and a `group`), it is a
segment for each in its tone instead, a gap where the group changes, every segment one width, so a
column of meters lines each mark up under the same mark above. The segments are one control, its
`label` both what it says aloud and its tip.

#### partials/_topology_map.html

**One map.** A graph is drawn by this part from what the map's view (`drawn`) hands it: the filter bar
that narrows it, a lane of cards for each declared kind (a record's own kind, never "records"),
and the one panel beside the lanes that holds the selected node, never a card. A card's edge is
its tone, which the legend above the lanes says in each tone's words. The lanes share one grid of card-wide tracks, which each lane and its cards
take as their own (a subgrid), so a card lines up with the cards of every lane and no lane
declares tracks of its own: a lane spans the row, its heading over its cards, so a heading always
stands over what it heads, and a lane of one card takes one track beside the next. The edges a node stands at the end of are
`partials/_relation_list.html`, grouped by direction under a kicker each, every row the link to
the other end. A page's own list of what a record relates to, grouped by what each says, is
`page_relations.relations` instead. The `graph/` examples draw both from one example graph.

### Controls and asks

#### ask_button

An ask's button is drawn by `partials/_ask.html` alone, around its note. While its work is live it
is `aria-disabled`, which keeps its focus, and its title says what the work said, where a cell
shows only its word. Refused, it is `aria-disabled` too and described by the words that say why (`said_by`).

#### button

Primary for the one thing a page is for; default for the rest; `ghost` for link-like actions that
sit inline; `danger` in red text on the same surface as its neighbors, loud only in its
confirmation; `compact` for one that stands in a row, a list or a head, a line tall; `glyph` for a
square that holds a glyph or an `icon` alone (a row's order and mark, a page's links on a notification
row with `ghost`), its words heard and unseen; `link` for one among words, drawn as a link; `quiet`
for one among words in their muted voice, a section head's link onward or an inline edit, a page
action's through `_page_action.html` with `extra="quiet"` so a refused one keeps its reason; `menu`
for a row of a menu; `bar` for a control of the site header's bar, on the bar's ground. `link`,
`quiet` and `menu` draw no box, so `button_classes` drops a look that paints one beside them, and a
destructive row keeps only its red.

Every control that looks like a button is `{% button label url look="primary compact" %}`, the
one writer of `.btn` (`ui.button_classes` for Python's parts): a link, with `outside=True` one out
of HQ drawn as `{% outside_link %}` draws it, with an `offer` one that posts, with `submit=True`
its form's own, and with neither and no url one a script acts on (`data_*`, `popovertarget`,
`command`). Its words may open with an `icon`, close with a `count` or end with an `arrow`; one with
a glyph or no words is named aloud by its `heard`, else its title. A `<button>` may be a toggle
(`pressed`), a switch drawn with its track (`checked`) or a disclosure (`expanded`). A post
is only ever an offer's: a `Press` drawn by `PageAction.of`, which is None for a reader who
may not run the command, or a `RowOrder`'s or `RowMark`'s press, so a page has no way to draw a
press its reader would be refused. `_page_action.html` draws one; a confirmation's is
`Press(..., confirms=True)`, loud where it destroys. A toggle that posts is a button
with `post` and `pressed`; the calendar's sources are a list of them, each in its series color
(`partials/_calendar_sources.html`). What holds a button (a post's own form, an ask) draws no
box, so every kind of control is the same box in any container, and a container's rule reaches
the `.btn` through it, never the element a kind is drawn as.

The push button is `.btn`, and a `<button>` with no class of its own; a button with a class (a
menu row, a toggle, a close mark) starts from nothing painted (`base.css`) and draws itself, so no
rule takes the push button's look back off. A label keeps its line, from the button rule alone
(`page.css`): one too long for the room beside it moves whole to the next line, and one too long
for a phone is shortened where it is declared. Words that carry data (the permissions a change
needs) are a link in a sentence, which wraps, never a button. A control drawn smaller than a
target asks for its area with `hit=True`. *Gates:* `one line` in the
layout survey.

#### button_row

A row of buttons that stands on its own (a confirmation's, a card's decisions, a page's way on) is
`{% button_row %}`, which a form's closing row draws through too. A sentence beside its buttons
is `{% muted %}`, and a folded section in it (`{% section ... fold=True %}`) is one of its
items while closed, opening onto a line of its own the row's whole width.

#### command

Text to paste somewhere else is `{% command %}`, its Copy button in the code's corner. A command
is `{% command text=... %}`, one tag with no end. A block of code (a container's compose change)
is `{% command %}` holding its code, then `{% title %}` (where it goes, over the code), `{%
detail %}` (the words under it) and `{% notes %}` (`<li>`s, drawn as a stack list), in that order.
The code wraps rather than scrolls, so a long path stays on screen; with no code the notes stand
alone.

#### partials/_approval_card.html

Its heading is Decision, with the edge of its tone while it waits, since the page it stands on is
titled by what was asked and where (`approval_review.title`). A warning no row
of the change carries stands above the change, whose rows stand in the card with no head of their
own (`{% change_table %}`). A change that compares says its state once, under its
Status: what approving would do while it waits; once approved, how the work its call queued stands
(`work_runs.call_work`), its kind of change once that work is done; else how the request ended
(`approval_review.settled`). Its facts follow: what it does beside the
values it moves (`ChangePreview.facts`), who asked and when, who settled it and when (or when
it expires), the reason it was asked, the note its decider wrote, why its reader may take no decision, what
waiting elsewhere would end it (`entry.ends`) and the record it applies to. A change that only lists
what it sends (a run's parameters) has no Status: how its work stands is its Run fact, linked to the
run (`entry.run_fact`, `approval_review.following`). Its buttons come last: the decisions its reader may
take (`entry.offer`), one its request's state refuses now (its subject moved, its
asker stopped) drawn refused, its panel saying why, or once approved the run's, opening it where no Run fact does and cancelling it
while nothing has taken it (`entry.run`); its page draws the card again as that work moves, until it
ends. The card is a section that fits what it holds (`{% section fits=True %}`), so a long title or a
table of many values wraps inside the frame.

#### partials/_ask.html

**Asked-for work is an ask.** A button that starts work which outlives the request is this part,
from an `Ask` (`hq/platform/application/asks.py`). It stands where a `PageAction` does, in a page
or panel head. In a body or panel its note takes a line of its own under the row its button stands
in, reserved before anything is said. In a page's head it takes no room: the head's reading line
("Last read …", `partials/_reading_age.html`) says it, over the words the server drew there, which
keep their room. Under way that is "Refreshing…" for any work; a failure's sentence is cut to the
line, whole in its title. The note is then heard and not seen, and once the work lands the head is
drawn again, its line saying the new reading's age. A head with no reading line says it at
the end of the trail's line, or of the title's where no trail leads to the page, cut to the room
those words leave and whole in its title. A refused
one stands as it does everywhere (below). Its copy in
the head's menu says nothing until there is something to say, then says it at the menu's inset. The
head tells the two apart by `stands` (`head`, `menu`), the one way a place restyles an ask. An
operator's step (`step`) says it after its button, on the same line. Beside a section's heading
(the notifications' Refresh) it says it on its button's line, before the button.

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
button's line, a press of which opens the sentence as a panel hanging from it, as a menu's does. Presses
of one row refused for one reason (`pages.refused_once`) stand together, that one word after the last. No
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

#### partials/_page_action.html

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

#### partials/_run_evidence.html

What a run of automation shows for itself is a declared row's `evidence` (`Row(evidence=)`), which its open
line lists. That is its machines, its correlation id, its lease while a worker holds it, and
each task's outcome, each under its label. Runs draws it in a
run's row, and a section's rows draw it through its `Row(evidence=)`, so a machine's page and
a playbook's page show a run as Runs does. A run's own page draws the same pieces as its facts
(`run_pages.pieces`). A section shows it only to a reader who may open Runs
(`service_context.change_table` and the lists beside it). A section's rows end with what may be done to each record
through `Row(actions=)`, drawn as a row's actions as Runs draws a run's Cancel
button (`work_runs.cancel_action`); a section none of whose rows has one draws no column
for them.

### Forms

#### control_label

A control's visible name is `{% control_label "From" control="id" %}`, the `<label>` of the
control with that id; with no `control` it names what follows.

#### core/_policy_setting.html

A rule is read and changed where it sits, in its agent's column of the rules table
(`capability_policy.table`): a select in the rule's tone for whoever may save the rules, else the
chosen words in that tone, and past the agent's grant the reason, muted, on one line.

#### core/_response_check.html

A response header or policy directive is read from a real response once the Headers fold opens
(connection.js), never from the settings meant to produce it. Until then its state says it is
being read; the script shows the state drawn beside it, Sent or Enforced, or Absent.

#### django/forms/field.html

A field is the view's Django form field, drawn by this template, so its label, help, errors and
required mark come with it; one posted with a button outside the form names that form in its
widget's `form` attribute.

#### django/forms/widgets/choice_cards.html

**A choice that has a consequence says it.** A field whose few answers each change something
different declares `ChoiceCards(described=...)` (`hq/platform/application/forms.py`). Each answer
is a card of its radio, with its few words as the radio's name and what choosing it does as its
description. The whole card is pressable. It draws through the form's own loop, so no page writes
its markup. *Catalog:* `form/choice-cards`.

#### django/forms/widgets/open_select.html

A field that may hold a value HQ does not know offers `OTHER`
(`hq/platform/application/forms.py`) as its last choice, labeled for what the person writes
("Another address"). The box is drawn while that option is chosen, and the field's value is
what it holds.

#### django/forms/widgets/suffixed.html

A number with a unit declares `SuffixedInput(suffix=...)`, the unit beside the box. It draws
through the form's own loop, so no page writes its markup.

#### partials/_form.html

**A form's fields take as many columns as fit.** Fields flow in reading order across as many
columns as hold a field of 18rem, so a wide frame gains columns rather than stretching each input,
and a phone's is one. A textarea, a group of choices, a field marked wide, errors, a command's
confirmation and the actions take the row. A group of checkboxes reads across. Every box stands on
the middle of the first line of its words, by one rule (`base.css`), so a form sets none. A field marked
`starts_pair` (a range's start) begins a row and the field after it ends the pair there, so the
two read across together and a third column never splits them. A command's form is this grid too:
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
the way back, never a template (`form_fields`, `form_note` from the view). A form whose command would be refused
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

**A press leaves the closing row in place.** Whether the answer replaces the page or
a region, the pressed button shows its busy band and keeps its words. A screen reader
hears the progress through the page's one announcer (fragment.js), which takes no room.
A repeat press sends nothing while the first is out. A refusal in place has its own
visible line, which the announcer says too, and a press after it sends again.
*Catalog:* `part/form-actions-in-place`. *Walk:* `FragmentBrowserTests`.

**A pinned row's verb is primary once there is something to save.** A form with `bar=True`
stands among a page's other sections, so until its first edit marks it (`data-changed`) its
verb is drawn as any other button. A form that is the page keeps its verb primary from the
first draw: saving is what that page is for. *Catalog:* `part/form-actions-bar` and
`part/form-actions-bar-changed`.

#### partials/_form_errors.html

**No refusal is silent.** An error on a field the form hides is said here, under the field's
label. *Catalog:* `part/form-errors-hidden`.

#### select

A choice of one drawn from data is `{% select "rule" choices chosen=rule label="What it sets"
tone=tone %}`: a `<select>` named by its first argument, an option for each `(value, words)` of
its second, the chosen one selected, and `label` the name a reader hears (a table cell's
setting). With an `id` its `label` is shown, the `{% control_label %}` drawn before it for that
id, as a question's fields are named (From, To, Port). A value alone is its
own words (a year, a port), and `submit_on_change=True` sends the form as the choice changes,
for a bar whose one choice is its whole query. `tone` says the choice in a status tone, the
status part's ink, edged in it unless neutral, as an agent's rule reads "Allow" in the good tone and
"Off" in the serious one. A select that narrows names the dimension it narrows (`every="type"`),
and the part leads it with "Any type", which claims no total, so no summary contradicts it; with
one choice of its own and none chosen it would narrow to what Any shows, so it is not drawn. A
select that picks a view or an order (the map's View, a table's Sort) offers only named choices.
Its default is named for what it shows ("Main lanes"), never Any or All. The empty option comes
only from `every=`.

### Problems and steps

#### check_ladder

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
on the line; a stop nothing vouches for draws what it is (its rung's `icon`), untoned, in place of the
tick. A stop opens to one line of facts: its state in its tone, where it was read, its page, and
the press that edits it. It runs across its box, one equal column a stop, while no stop is open and each has room,
and down it otherwise; it never wraps onto a second row. Its line runs from the first stop's mark
to the last one's, with any stop opened. A check names what it was read from right after its
statement, or under it where the line is full, and that evidence is shown at every width.

#### control_plane/_connection_ability.html

A part of a connection's row, given the `state` and its `connection`: the ability's name, and its
permission note in its tone where it differs from its neighbors or cannot be used.

#### control_plane/_connection_read.html

A part of a connection's Reads, given the `read` and its `connection`: its name, quiet where its
credential cannot use it, then on the row's open line its state word in its tone where it was not
read cleanly, its record count where it was, and why it was not read. A reading whose records join
no subject (`ObservationSpec.joins`) is shown on no other page, so its `newest` record follows the
count: its title, what it says and when (`newest_at`).

#### control_plane/_credential_fix.html

**A credential's fix is one notice.** The permissions it lacks, then the steps of the one fix
`application.connections.credential_mint` approves, a warning notice a connection's row opens
to; the row's own line says what is missing.

#### notice

`{% notice tone="warning" %}<p>What to do.</p>{% title %}2 jobs failed{% endnotice %}` is every
banner and message a page shows: a callout in its tone, for what needs saying before the content
it is about. `tone` is one of Django's message levels, so a message's `level_tag` is its tone as
it stands; with none it is neutral. An error is an `alert`, which a screen reader says at once,
and any other a `status`. Its `{% title %}` part, written after the body, is its first line, in
bold, words and values alike (`{% title %}{{ name }} cannot be used`). Its body is words, so a
link in it is underlined as one of them; a place to go that stands alone is a `{% button %}`.
`css` and `data_*` are the page's, as a section's are. Among the page's messages (`<ul
class="messages">`, base.html) the same part is a toast, set closer; it is never a second part.
Drawn with no body it is the frame a script clones and fills: base.html holds one per tone in a
`<template data-notice>`. So a line a script adds (`fragment.js`, `demo.js`) is the part the
server draws, and no script writes a notice's class. An error page is a page of its own, never
this part. A press its words explain the refusal of (`press`, a refused `PageAction` or `Ask`, and
nothing else) stands after them and says no reason of its own: the notice is its reason, said once.

#### partials/_icon_links.html

A run of links on one line (`{% list kind="dots" %}`), each a link of words that says what it
opens: a thing's page is "Open" and its name (`action_links.open_link`). An icon never stands in
for the words, so every link is read and pressed alike and each stands on the line's one
baseline, the dot between any two.

#### partials/_insight_facts.html

A value that names a record is its link: its owner hands the record as the link builder answers
for it (`("Machine", entity_link("machine", name))`, a `Fact`), never its name alone, and it is
drawn as every entity is, a page outside HQ with its arrow, its address held to `link_url`. Text
is never a link, a web address included.

#### partials/_origin_panel.html

A page holds one panel, whatever its rows, which a Cmd- or Ctrl-click on a row
opens under the row's title (app.js). What it says is asked of the item's own address
(`notification_origin`) before it opens. A row whose item is in nobody's notifications (a check only its
thing's page words, a step of the request) carries the same part itself.

#### partials/_problems.html

**The page's cut of Notifications.** A thing's page draws the rows Notifications holds about it from this
part, in one card, drawn as the dashboard's card draws Notifications, each row saying how it stands
by its own mark. On a page made of parts a part's rows sit in that part's card
(`partials/_problems.html#rest`); one whose part the page does not draw stays in the problems'
card. The status at the top counts them by urgency ("1
urgent · 1 needs attention") and links to the first, and a figure in the summary band takes the
tone of its part's problems.

#### steps

Steps done in order (`{% steps %}`, each a `{% step %}`) are laid out in rows of as many columns as fit, up to three,
so a short run fills a wide frame and no column stands empty beside a long step; each step's number stands on its
title's baseline. A check's result is a `{% check_rung %}`, never a step. A step an operator takes, a press (a `Press`, its control's `place` beside it),
a command on their own machine (a `ByHand`) or words (a `Do`), each with its notes, is
`partials/_operator_step.html` given `step`: HQ never runs what it hands out, and it carries no secret.
A command stands without its label where a control beside it already says it, and never says why
it is the person's: the command itself shows what to do.

A workflow HQ declares (`sequences.SequenceSpec`) is drawn whole by `{% steps of=sequence %}`,
which encloses nothing: one column read top to bottom at every width in the workflow's order,
never in columns, so nothing in it moves sideways as a step opens or gains a
line, and the room a wide frame leaves beside it stays empty, each step led
by its mark in its tone (done, failed, under way, waiting) where a number would stand. A step says
in words only what its mark and its place cannot (`Step.words`), and says it once. A done step is
its title, linked to the page that holds it, and at most one fact (`#58`, `2 of 2 passed`), then when it finished (`Standing.ended`), as a failed step's word is. The
step it stands at says its word where the word is more than its state, and its sentence under it:
why a step stopped is said once wherever it is drawn.
A step not reached yet (`Sequence.later`) is its title alone, quiet: no step narrates the order
("After you approve"), so a `StepSpec` declares `waiting` words only for what a step waits on that
its place does not say ("Once it is due"). The press that takes the person's step (`Sequence.yours`)
is drawn once on a page, by its row or in the page's head, offered or refused, never in the step's
line: where the head offers it (`listed`), the step is its mark and title alone. The line a page
leads a workflow with names its subject, never the step state its steps draw. While it may
move (`Sequence.moves`) it is drawn again as its read set (`Sequence.follows`) commits, found by the id its
key gives it (`Sequence.anchor`), on every page that draws it, so no page says when it is live and
two ways on one page are each drawn again alone. A step made of parts (a check, an app) is one
line, how many stand where, folding its parts (`{% section line=True %}`): each on a line of its
own, its mark and state in its tone, its name linked, then the step's own title linked to the page
that holds it, where one does, since the line is the fold's toggle and holds no link. A failed
part opens the fold as it is drawn. A part an event told HQ of since its record was read says who
told it, until the next read replaces it.
