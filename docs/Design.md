# Design

HQ has one look, built from a small set of shared parts. A page is assembled from them
and never styles itself. Extensions ship no CSS: they draw the host's parts and take
every fix.

This page is for anyone adding or changing what a page draws, an extension's pages
included. It holds the rules across parts. A part's own rules are on its `Part`
declaration (`rules`), under its name in [Shared UI](Shared-UI.md#each-parts-rules).

**What the browser gate fails.** Only what a reader would see break:

- content past the page's edge, cut or out of reach;
- one thing drawn over another;
- an accessibility or focus failure;
- a color too faint to read;
- a control too small or unlabeled;
- the page jumping under a press;
- a page error.

A flaw that loses nothing (where a line wraps, a stray word, a frame short of its box)
has no check. Those are judged by looking ([Held by eye](#held-by-eye)), and the Visual
changes job draws every page and catalog entry that changed.

**Browsers.** HQ supports the current and the previous release of Safari (Mac and iOS),
Chromium and Firefox. `mise run audit:bcd <feature>` says which have a feature. A newer
one goes inside `@supports`, or is named in `degrades`
(`tools/lint/stylelint.config.mjs`) with what an engine without it draws.

## Adding UI

1. **Find the part.** Most pages are a head, a band or card of facts, and a table or
   list.
2. **If one almost fits, extend it:** its sheet under `static/css/app/`, its partial,
   and its rules on its `Part`. A page that needs a different look of a part gets an
   option on it.
3. **Add a part only where the structure differs.** One with no tag is a `Part` in
   `hq/platform/core/included_parts.py`. A new container of content is a surface ([One
   frame per thing](#layout)).
4. **A template of no part writes only the layout classes**
   (`template_classes.CLASSES`). Every other class belongs to the part whose partial
   writes it.
5. **Give each new state an example.** The browser gate reads what is drawn, so a state
   nobody draws is held by nothing.
   - A page's state (empty, failing, waiting, crowded) is a fixture in the browser gate.
   - A part's state (a long heading, a value that wraps) is an `Example` in its `Part`'s
     `states`, filled as an extension's page fills it. The component catalog draws it as
     `part/`, the part's name and the state's. Examples that need records are in
     `hq/platform/core/part_examples/`.
   - Several parts together are an entry of a family in
     `hq/platform/core/tests/browser/catalog/families/`. A new family is a module there,
     imported by the catalog's `__init__.py`.
   - An entry whose state may fail to appear gives a `premise`, the probe that says it
     did.
6. **Look at it** at phone, tablet and desktop width (`mise run dev:look`), against
   [Held by eye](#held-by-eye), and meet the [definition of
   done](../AGENTS.md#definition-of-done).
7. **Walk the workflow it serves from end to end.** Every thing named is a link, and
   every relationship shows from both ends. Nothing shows a raw kind name, an empty
   table or a nag.

## Rules

### Words

**The owner's words.** Readers know their machines and nothing of how HQ is built.

- A thing is called by its own noun: "DNS record", "certificate", "service". Never kind,
  resource, provider, capability, consumer, claim, finding, generation, revision,
  standing, facet, projection or lineage.
- HQ "reads" and "applies". It never observes, reconciles, converges or renders.
- What HQ expects is never "declared" or "desired". What differs was "changed outside
  HQ", never drift.
- A job that stops reporting "stopped reporting", never lost its lease. The work is
  HQ's, or Ansible's where Ansible acts, never the automation worker's.
- A page never asks for a setting's name or a credential's field value. It says what the
  setting lets HQ do, and the connection's guide says how.
- A held request says the change the agent asked for and its target.

Comments and identifiers keep the internal vocabulary.

**A title is a short noun.** A label (a heading, a tab, a fold's title, a column, a
button, a link to another page) is one to three words in sentence case, the plainest
name a stranger would understand: "Devices", "Rules", "Access", "History".

- It is the term GitHub, Stripe, Cloudflare, Vercel or Tailscale's dashboards use.
- It never opens with a question word, and holds no pronoun, no "every" or "all", and no
  clause saying what the part holds.
- Two things on one page never share a name.
- A sentence that explains it, if one is needed, is the lede or the help text.
- A kicker over a heading names the group, in no word the heading repeats.

**A thing has one name:**

| Thing | Its one name |
| --- | --- |
| the list of what needs doing | "Notifications" |
| search, and its box | "Search", "Find anything" |
| a fresh read | "Refresh" ("Refresh all" for everything) |
| a filter form's button | "Filter" |
| making a new record, on its list, form and command | "Add" and the record: "Add an asset" (`labels.adding`) |
| saving the form of a record that exists | "Save changes" (`labels.SAVE_CHANGES`) |
| changing a record | "Edit" |
| deleting a record HQ owns | "Delete" |
| taking down a live thing | "Remove" |
| letting go of what HQ watches | "Stop tracking" |
| taking a live thing into HQ | "Manage in HQ" |
| pushing what HQ says to a service | "Apply HQ's config" |
| dismissing a notification, and undoing it | "Dismiss", "Restore" |
| the map opened at a thing | "Map" |
| a wait | "shortly" |

A retired label's one name is a swap in `tools/lint/vale/styles/Plain`, which
`lint:files` holds.

**A sentence says what is true, in a few plain words.**

- A detail is one short sentence the reader needs in order to act, or nothing. Delete a
  line before rewording it. Past about twenty words it carries a second thought.
- It never argues with itself, hedges, praises, explains HQ's machinery, narrates the
  page ("Open one to see") or denies what nobody said.
- It names a thing once, by what owns it ("the playbooks you adopted"), and never chains
  "of" phrases.
- The reader is "you" when the reader acts. Anyone else is named, or named by role ("an
  admin", "the agent"), never "a person" or "someone".
- What an agent or a client's author reads (an API or MCP description, an error) is held
  to the same.
- A comment says what the code does now. How it came to be is the commit message's.

**Say what HQ knows, once.** A sentence is derived from the record that holds its
answer, never a placeholder or a hardcoded string. Each fact appears once, where it
belongs: a card does not repeat the strip beside it.

**A check's title states the fact it checks:** "Keys are kept in a vault". It makes no
sweeping claim, and never says "knows", "ensures" or "limited".

### Values

**A missing value says why, or is left out.** A value HQ does not have, with no reason
to give, is left out with its row. One HQ knows the reason for is an `absence.Absent`:
never read, cannot be read, none exist, or does not apply. A value slot is typed
`T | Absent`, and the value tags draw it, so no page words an absence itself.

**A zero is information.** It says the thing was checked and there is none, so it stays.
A total over values some of which are absent says how many it counts (`absence.summed`).

**Values read as what they are.** `|readout` puts identifiers (keys, hosts, paths,
ports) in `<code>` and leaves counts, words and phrases as text. A figure is never a
chip: it stands in a band of facts, a numeric column or a sentence, and says a state in
ink (`<span class="figure tone-attention">`).

A template prints a value bare (`Runs on {{ host }}.`). Markup built in Python goes
through `format_html` from `hq/platform/application/printable.py`.

| To say | In a template | Notes |
| --- | --- | --- |
| a moment | `{{ at\|when }}` | how far it lies within a day of now, else its day and time. Its other forms (`when:"day"`) are `moments.WHEN_FORMS` |
| a moment as plain text | `{{ at\|when_text }}` | for an attribute |
| a count | `{{ n\|counted:"check" }}` | a phrase gives its plural too: `counted:"newer release,newer releases"` |
| words that agree with a count said elsewhere | Python's `ui.agreed`, handed over whole | "fix them" |
| a figure with its unit | `{{ miles\|measured:"mi,2" }}` | the number after the comma is the decimal places |
| an amount | `{{ total\|money }}` | |
| a length of time | a `moments.Span` | in the one unit it holds whole |

HQ's template engine withholds Django's `date`, `time`, `timesince`, `timeuntil`,
`pluralize`, `filesizeformat` and `{% now %}` (`hq/platform/core/template_engine.py`). A
time of day always has its minutes. A date column sorts on the `datetime` its `<time>`
holds. Python says these as [AGENTS.md](../AGENTS.md#structural-checks) lists.

**A bare count stands in its heading,** after its words
(`{% section "Readings" counts=readings %}`), and the same in a summary, a group row and
a tab. It is never in parentheses. What stands at the far end of a head is the section's
aside, a count with its unit ("3 events") among them.

### Layout

**One frame per thing.** A box that holds content is a *surface*: one border, radius,
background and shadow, from the one list in `static/css/app/surfaces.css`. A new one
adds its selector there and declares only its layout. A surface inside a surface draws
no frame and no inset. A popover's frame comes from that sheet's panel list.

**The box spaces its blocks.** The page, a region, a card, a section's body and a dialog
stack their blocks with one gap, `--stack-gap`. A part carries no margin for what may
stand beside it, and a page adds none. A box that lays its members out (`{% layout %}`,
a flex row) spaces them by its own `gap`.

**Size to content, fit the window.**

- A run of sibling sections or cards is `{% layout %}`. Rows wrap.
- What must change shape asks its own container (`@container`), so it reads the same in
  a narrow card as on a phone. A viewport breakpoint is for what the viewport decides
  (the header, a full-screen modal), and says why in a comment.
- Prose fills the card or section it sits in.
- Never make an element that holds buttons a size container. Chrome restyles its
  contents once it is measured, so every button fades in on load.

**Text wraps, or is cut in one sheet.** `static/css/app/cuts.css` holds every cut: one
line with an ellipsis, or a clamp at the last line. A name breaks at its hyphens, and a
word only where it alone is longer than its line. HQ writes no break or hidden character
into a name, so what a person copies is the value. `white-space: nowrap` is for a
control's label or a line that is cut.

**One band.** A row of readings or choices is one surface, its cells divided by
hairlines. A part that draws one says its count on its box
(`data-band="{{ items|band }}"`), and `static/css/app/figures.css` picks its rows by
that count, so none is left with three over one.

**Dense, never empty.** What is too big or too loud is made compact, never set bare on
the page's background. A verdict sits where it belongs (on the link between two ends),
evidence beside its value, detail on demand. A card that is mostly empty is a layout to
redesign, and a frame across the page is filled or narrowed to what it holds. A value
goes under its label only where the two do not fit on one line.

**A page that is one document extends `document_page.html`,** as the API reference does.
It has no page head or footer, fills the view, and brings its own gutters.

**What covers what scrolls beneath it** (a sticky head, a fade) paints `var(--ground)`,
the surface it sits on. A link to part of a page lands below the sticky header, from one
`scroll-padding-top`.

**One menu.** Every menu is a `[data-menu]` holding a button and the `popover` it names
with `popovertarget`. The browser opens, places and closes it, and hands focus back,
with no script. It opens on a press. Every control in it is a plain row, a destructive
one told apart by its color alone. A group in the site header is one of a set of
`<details name>`, so opening one closes the others.

**One disclosure.** Every `details` shows the same mark. A section that folds is
`{% section fold=True %}`, its heading the toggle.

### Type and color

The stylesheet is every sheet in `static/css/app`, linked in the order
`hq/platform/core/stylesheets.py` gives. Within a cascade layer a later sheet wins a
tie, so a new sheet is named there where its rules belong. `lint:css` refuses these, and
its message names what to write:

- a color literal, or a palette chosen by `prefers-color-scheme` or `data-theme`;
- a border, a shadow or a corner of a sheet's own;
- an auto-fit grid, a reading measure, or text cut outside `cuts.css`;
- capitals outside `.eyebrow`, the one kicker over a group;
- a generated mark with no spoken alternative (`"›" / ""`);
- a stop of its own for reduced motion.

**A state's color is its tone's.** A part in a state carries the tone's class
(`tone_class`, `{% status %}`, or `series-good` for a series) and reads the role it
sets: `--tone-mark` for marks and words, `--tone-bg`, `--tone-tint` and `--tone-wash`
for fills, `--tone-line` for an edge.

**Text never fades.** An opacity under 1 is for an inactive control or a mark that is
not text. Quiet text takes an ink token that clears 4.5:1: `--ink-3` on a tinted fill,
`--muted` on a surface, `--code-muted` beside code.

**What names a value is sentence case in the muted voice** (`.fact-label`, a `<dt>`).
Words in that voice anywhere else are `{% muted %}`.

**A link is underlined only among words.** Words are a `p`, a `small`, a `.muted` line,
or anything marked `.prose` because it reads as a sentence. There a link needs more than
its color (WCAG 1.4.1), so one rule in `base.css` gives it a quiet underline. A link
that is the whole of its line, row or item has none until hover or focus. A mark after a
name (`{% entity link mark="," %}`), a separator and a status stand outside the link.

**A dot is a swatch.** A dot for a state or a kind, and a square key for a series
(`swatch-key`), is the `swatch` class, colored by its `series-N` slot or its tone. No
part writes a dot's size or shape. A smaller or larger one sets `--mark-size`.

A key to press is said in `.keyboard-only`, which a touch screen hides.
`.visually-hidden` is read only by a screen reader. A radio group shows where the
keyboard is through its chosen state, since Safari stops matching `:focus-visible` once
an arrow key moves the choice.

### Styles and scripts

**No page writes a style.** The content security policy refuses a `<style>` element, and
HQ writes no `style` attribute. A value drawn to scale is an element that carries it:
`<meter>`, `<progress>`, or an SVG mark placed in percent. A script that places a part
writes through `style.setProperty`. `RenderedPageTests` holds every page to this.

**No script builds markup.** It clones a `<template>` the server drew, in the partial
that owns the region, and fills it through `textContent`. A script that clones a frame
from anywhere on the page loads only through `templates/scripts/<name>.html`, which
draws the frame beside its tag (`ScriptFrameTests`).

### Actions

**An action says its command's words.** What a button, a link, a remedy or a toast says
is declared on the command it runs ([Extensions](Plugins.md#capabilities)).

- A press is an `action_links.Press`: the command, its record and what it is given. It
  takes a `variant` of the declared words, and no label.
- `action_links.offer(press, reader)` alone makes it a link: absent where the reader may
  not run it, refused with why, `held` where it waits for an approval, or usable.
- Whether it would succeed is its command's to say (`CapabilitySpec.needs`). The same
  answer draws the press refused and refuses the call, so a page gives no reason of its
  own.
- A finding's press may say an `intent` where the command's name would not say what this
  press does ("Edit internal record"). An intent names no value, since the row names the
  thing.
- A template names a button with `{% words "name" "variant" %}`.

A refused press stands as an `aria-disabled` control. Its word ("Blocked") stands after
it and opens the reason, which is said nowhere else on the page.

A press answers `integration_specs.requested` ("Refresh requested."). Work waiting its
turn says `asks.WAITING`. A saved change says when it goes live with
`asks.APPLIES_SHORTLY`, and the form it is saved from with `asks.APPLIES_ONCE_SAVED`
beside the save button.

### A read is a fragment

A part of a page that is fetched after it, refreshed in place or asked again is a
*region*: an element with an id and the `data-fragment` address that answers it. The
opening comment of `static/js/fragment.js`, the one script that fetches, places and asks
again, says what each `data-fragment` attribute means.

- **On the server** the part is `{% partialdef name inline %}` in the page's own
  template. Any `PageMixin` view answers a request that names a part with that part
  alone (`hq/platform/application/fragments.py`), and a view that does not know the name
  answers the page, where the region is found by its id.
- **A part drawn many times** (a row, a list's results) names no part, and takes its id
  from what it draws, so two on one page are told apart.
- **A live region** is drawn by `{% live_region %}` or a part's `data_fragment_live`
  option. It names a read set `hq/platform/application/derived_inputs.py` declares, and
  is asked for again when that set changes.
- **A script** that needs a part calls `hqFragment.swap(region, {url})`, and one that
  asks again calls `hqEvery(work, {ms})`. Any part of a page can be swapped, so a
  behavior listens on the document, or sets its elements up through
  `hqFragment.each(selector, setup)`. New content hears `hq:fragment`.
- **A swap keeps what the reader did:** the focus, the disclosures opened, what was
  typed and the scroll. The region is `aria-busy` while it waits.
- **A press that fails** falls back to the link or form it enhanced, and a post is never
  acted on twice.

**Pressing a control moves nothing else.** Its feedback is drawn in room already held
for it or in the control's own box. What the server says of a post is the page's
messages, in the window's corner. A row whose work moves keeps its shape in every state
(`PressedRefreshBrowserTests`).

Nothing on the dashboard is fetched after it is drawn, unless somebody opens it or a
reading its notifications rest on is due.

A shortcut key (`data-hotkey`) is an arrow, Escape or `/`, never a letter.

### Moving between pages

The browser holds the page left until the next one draws. HQ lays no transition over it,
since Chromium drops every press while a view transition plays.

A link to a page of HQ's is prefetched when the pointer or finger goes down on it, so a
GET has no effect. `hq/platform/core/speculation.py` refuses a speculative request at
every route that answers without a session, at the audit writer and at the outbound
boundary. `SpeculativeRequestTests` and `GetHasNoEffectTests` request every page and
route, an installed extension's included.

### A control is big enough to hit

A target is hit through at least 24 by 24 CSS px (`--target-min`, WCAG 2.5.8), counting
the area it hangs over the space beside it. A control drawn smaller asks for that area
with `hit=True` on `{% button %}`, or `data-hit` in its own partial. `data-hit="coarse"`
hangs it only for a finger, where the control is packed too close for one under a mouse.
The survey's `small targets` (`tools/browser/probes/boxes.py`) passes a smaller one only
by one of the criterion's exceptions:

- **Spacing:** a 24 px circle centered on it crosses no other target, nor another small
  one's circle.
- **Equivalent:** it names in `data-target-equivalent` the id of a control that does the
  same job, is big enough, and stands in the same cell or region.
- **Inline:** it is set among words that are no target's.
- **The browser's own control,** at the size the browser draws it. One HQ styles is held
  to the size.

## Held by eye

These are judged by looking at the page at every width `dev:look` draws. A number for
any of them would fail a page that reads well as readily as one that does not.

Movement:

- What the server draws is where things stay: a script or a fetched part fills room the
  page already holds.
- Opening a disclosure moves nothing before it.

Tables and names:

- A table row stays a few lines tall. A cell that would make it a column of text gives
  the rest to the open row.
- An identifier alone in a row is a chip of one line. Its version is said in words
  beside it.
- Nothing is cut while its table has room to show it, and a cut value's box ends where
  its words end.
- No column is drawn that no row has anything in.

Heads and asides:

- On a phone a page's lead control stays beside its title.
- A title breaks at its spaces, and is never squeezed into a column beside its controls.
- A heading's aside wraps under the heading, and leaves no word alone on its last line.

Alignment:

- Every run of words on a line stands on its baseline: a chip, a pill, a change's two
  values, a band's facts, a link among words.
- A box in a line that cuts what it holds is set by its top.
- An external link's arrow stays with its last word.
- A route is one row or one column, its hops evenly spaced, its line running from the
  first stop's mark to the last's.
- Sections and cards that share a row start and end together. Each holds its contents at
  its top and its foot at its bottom.
- A card much shorter than its peers shares a row with short ones.
- A filled box and a band's cells keep their padding. A band's values are one size, and
  a drawing beside one never sets its cell's width.
- A form fills its rows, and controls in a row share one height. A section of
  notification cards ends its buttons at one edge.
- A row reads from its first line, and a table's names share one edge whether or not a
  row opens.
- What reads as one unit (a state, a time, a control's label) does not wrap.

Decoration:

- One disclosure to a row, and one mark to a summary.
- A dividing line shows against the surface it is drawn on, and a block of code stands
  apart from every surface, in both palettes.
- A card ends where its content does.
- A tooltip is on something that takes focus.
- A sentence is never set in a row of chips.
- A current or chosen item is drawn from the ARIA state that names it (`aria-current`,
  `aria-selected`), never from a class beside it, and looks unlike the items around it.
