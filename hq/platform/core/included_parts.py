"""The shared parts no tag draws, which a template includes by path, each
declared once as a ``Part``. A tag's part is declared where its tag is
registered; the template contract reads both (``template_contract.parts``).
A ``public`` one is an extension's to include too."""

from hq.platform.application.pieces import Partial
from hq.platform.core.included_actions import APPROVAL_CARD, ASK, PAGE_ACTION, WRITE_GAP
from hq.platform.core.included_queue import ICON_LINKS, INSIGHT_FACTS, OPERATOR_STEPS, ORIGIN_PANEL, WORK_QUEUE
from hq.platform.core.part_examples import charts, connection, forms, graph, pages, records, tags
from hq.platform.core.template_parts import Part, Purpose, included as _part
from hq.platform.core.templatetags.table_tags import ROW_ACTIONS, ROW_GROUP, ROW_SELECT, ROW_TOGGLE, TABLE_HEADING

FIELD = Part(
    purpose=Purpose.FORMS,
    name="",
    partial="django/forms/field.html",
    about="A form field as every form draws it: its label, its control, its help and its errors.",
    classes=("check-row", "command-confirm", "field", "field-effect", "has-errors", "is-pair-start", "is-wide"),
    pieces=("django/forms/widgets/clearable_file_input.html",),
    example=forms.FIELD,
    rules="""
    A field is the view's Django form field, drawn by this template, so its label, help, errors and
    required mark come with it; one posted with a button outside the form names that form in its
    widget's `form` attribute.
    """,
)
CHART = _part(
    "chart",
    "A measure over time from `hq_sdk.ui.line_chart`, or quantities that add up from "
    "`hq_sdk.ui.stacked_bar_chart`, or a spatial path from `hq_sdk.ui.PathChart`.",
    *("bar-chart", "chart-axis", "chart-band-*", "chart-category", "chart-cats", "chart-dot", "chart-frame"),
    *("chart-ends-*", "chart-grid", "chart-half-*", "chart-hit", "chart-labels", "chart-legend"),
    *("chart-line", "chart-mark", "chart-mark-label", "chart-path", "chart-path-frame", "chart-path-marker"),
    *("chart-path-scale", "chart-path-segment", "chart-scroll", "chart-tick", "chart-trend", "chart-unit"),
    *("line-chart", "series-*", "stacked"),
    purpose=Purpose.FIGURES,
    pieces=("partials/_chart_legend.html", "partials/_chart_path.html"),
    public=True,
    rules="""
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
    """,
    example=charts.CHART,
    states=charts.CHART_STATES,
)
CADENCE = _part(
    "cadence",
    "Whether a thing happened, period by period, from `hq_sdk.ui.Cadence`.",
    *("cadence", "cadence-count", "cadence-head", "cadence-label", "cadence-mark", "cadence-note"),
    *("cadence-strip", "cadence-title", "cadence-week", "is-hit", "is-no-data"),
    purpose=Purpose.FIGURES,
    public=True,
    example=charts.CADENCE,
)
CADENCE_MARK = Part(
    purpose=Purpose.FIGURES,
    name="",
    partial=Partial.CADENCE_MARK,
    about="One period of a cadence matrix's row, given `week`: its mark and what it says.",
    draws=(CADENCE,),
    example=charts.CADENCE_MARK,
)
MONTH_GRID = _part(
    "month_grid",
    "A calendar month as a grid of weeks, each day its events, a span across the days it covers.",
    *("is-*", "is-all-day", "is-compact", "is-end", "is-gap", "is-outside", "is-past", "is-selected", "is-start"),
    *("is-today", "is-weekend", "month-date", "month-day", "month-day-head", "month-grid", "month-item"),
    *("month-item-dot", "month-mark", "month-more", "month-of", "month-span", "month-week", "month-weekday"),
    purpose=Purpose.FIGURES,
    draws=(CHART,),
    example=records.MONTH_GRID,
    states=records.MONTH_GRID_STATES,
)
WEEK_PLAN = _part(
    "week_plan",
    "Which days of the week a thing is scheduled for, from `hq_sdk.ui.WeekPlan`.",
    *("is-planned", "week-plan", "week-plan-day", "week-plan-label", "week-plan-mark", "week-plan-note"),
    "week-plan-notes",
    purpose=Purpose.FIGURES,
    draws=(CHART,),
    public=True,
    example=charts.WEEK_PLAN,
)
PAGE_HEAD = _part(
    "page_head",
    "A page's head: its trail, its title, its facts and its actions, the overflow of them in a menu.",
    *("is-column", "overflow-menu", "overflow-menu-copies", "overflow-menu-panel", "page-actions", "page-facts"),
    *("page-head", "page-head-copy", "page-name", "page-trail", "page-trail-row"),
    purpose=Purpose.FRAME,
    rules="""
    **One head.** Trail, title, controls, lede, laid out the same at every width. The trail has a
    line of its own; the controls end the title's line, and where the title and they don't fit side
    by side they wrap to a line of their own under it, so neither squeezes the other. Every line
    after the title has the head's whole width: what the page says about its thing and the lede
    never share a line with the controls. Two controls stand there at every
    width, the lead and the next the page names, and the rest go behind the overflow menu. A head too narrow for three (a container query on
    the head) folds the second in too. The lead is chosen by what each control is for, never by where
    it stands: not a destructive one while another is offered, then one that can be pressed, then the
    page's primary (`head_actions`). A destructive verb (a stop) is a link to its confirmation, which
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
    readings stand beside its greeting and what needs you. The facts about it at a glance are a band
    under the head, as a service, a machine and HQ's own page open.
    """,
    example=pages.PAGE_HEAD,
    states=pages.PAGE_HEAD_STATES,
)
MODAL = _part(
    "modal",
    "A dialog: its title, what it is for, the body a template names, and its close.",
    *("modal", "modal-*", "modal-close", "modal-foot", "modal-head", "modal-lede", "modal-panel"),
    purpose=Purpose.FRAME,
    pieces=("partials/_about.html",),
    example=pages.MODAL,
    rules="""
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
    """,
    states=pages.MODAL_STATES,
)
READING_AGE = Part(
    purpose=Purpose.VALUES,
    name="",
    partial=Partial.READING_AGE,
    about="When a reading was taken, `at` the moment, in the one wording every page uses; `unread` why there is none.",
    public=True,
    rules="""
    **A reading speaks of its age only when a reader must act.** Wherever a page shows what was read,
    its age is this part, over the reading's `Freshness` where the page has one. A reading on time says
    nothing; past the line `application.freshness` draws for its kind it leads with what is wrong, "Out
    of date", or "Could not be read" where a try failed (`tried`), in the attention tone, and the
    moment follows in none: "Last read 3 days ago", with when it was tried. A kind whose
    moment is the fact, a liveness heartbeat such as the controller's, declares it on its cadence
    (`ReadCadence.heartbeat`) and is said while current too. `at`, the moment alone, is for the place
    a reading's moment is what is shown (a "Last read" column or band); how often a kind is read is
    said only there, on the reading's own row.
    """,
    states=pages.READING_AGE_STATES,
)
TOPOLOGY_MAP = _part(
    "topology_map",
    "The map of how things connect, laid out and filtered by its own script, each node's edges stated from it.",
    *("topology-detail", "topology-lane", "topology-map"),
    *("topology-node", "topology-node-*", "topology-node-degree", "topology-node-link"),
    *("topology-node-select", "topology-node-title", "topology-workspace"),
    *("relation-arrow", "relation-kind", "relation-link", "relation-list", "relation-other", "relation-reading"),
    *("relation-values", "relation-verb"),
    purpose=Purpose.FIGURES,
    pieces=("partials/_relation_list.html",),
    drawing_of="control_plane/topology.html",
    rules="""
    **One map.** A graph is drawn by this part from what the map's view (`drawn`) hands it: the filter bar
    that narrows it, a lane of cards for each declared kind (a record's own kind, never "records"),
    and the one panel beside the lanes that holds the selected node, never a card. A card's edge is
    its tone, which the legend above the lanes says in each tone's words. The lanes share one grid of card-wide tracks, which each lane and its cards
    take as their own (a subgrid), so a card lines up with the cards of every lane and no lane
    declares tracks of its own: a lane spans the row, its heading over its cards, so a heading always
    stands over what it heads, and a lane of one card takes one track beside the next. The edges a node stands at the end of are
    `partials/_relation_list.html`, grouped by direction under a kicker each, every row the link to
    the other end. A page's own list of what a record relates to, grouped by what each says, is
    `partials/_relationships.html` instead. The `graph/` examples draw both from one example graph.
    """,
    example=graph.TOPOLOGY_MAP,
    states=graph.TOPOLOGY_MAP_STATES,
)

DOTS = Part(
    purpose=Purpose.FIGURES,
    name="",
    partial=Partial.DOTS,
    about="A count as a row of dots, those it reached filled.",
    classes=("is-filled", "is-unread", "figure-dot", "figure-dots"),
    rules="""
    **Beside a value a run of dots fills two rows at most, each as full as its room allows.** The
    dots wrap in a row with a gap, a target apart where they lead somewhere. The run is a size
    container, and the step table in `surfaces.css` (one `@container figure-dots` rule for each
    count a row holds, from that count's dots and gaps) draws the dots two such rows hold; a dot
    past them is not drawn (`display: none`), so no hidden link is reached. Which are kept is
    `Dots.drawn`: the hollow, then those nothing read (`filled=None`, a solid dot in the hollow
    ring's gray), then the filled, and of a history (`ordered=True`, in its given order, oldest first)
    the latest. Drawn, the filled lead. Beside a value a run asks for one dot's room, so it takes
    the line under the value only where not one fits beside it. In a table's cell a run is drawn
    whole. The figure beside the dots says the whole.
    `partials/_dots.html` draws either, wherever it stands: beside a fact's value or in a table's
    cell.
    """,
    example=records.DOTS,
    states=records.DOTS_STATES,
)
METER = Part(
    purpose=Purpose.FIGURES,
    name="",
    partial=Partial.METER,
    about="A proportion as a bar, or as a segment for each of what it counts.",
    classes=("meter", "meter-break", "meter-mark", "meter-marks"),
    public=True,
    rules="""
    **A proportion is a meter.** A share of a whole, or of the largest of several, is a `<meter>` of its
    `value` against its `max`, which the browser draws from its value, so no template writes a width; a
    share too small to round up still shows. Given `marks` (each with a `tone`, and a `group`), it is a
    segment for each in its tone instead, a gap where the group changes, every segment one width, so a
    column of meters lines each mark up under the same mark above. The segments are one control, its
    `label` both what it says aloud and its tip.
    """,
    example=records.METER,
    states=records.METER_STATES,
)
RESPONSE_CHECK = Part(
    purpose=Purpose.FORMS,
    name="",
    partial=Partial.RESPONSE_CHECK,
    about="What HQ sent back, read by the browser: the name it fills with the value, or the state it shows.",
    rules="""
    A response header or policy directive is read from a real response once the Headers fold opens
    (connection.js), never from the settings meant to produce it. Until then its state says it is
    being read; the script shows the state drawn beside it, Sent or Enforced, or Absent.
    """,
    example=connection.RESPONSE_CHECK,
)

POLICY_SETTING = Part(
    purpose=Purpose.FORMS,
    name="",
    partial=Partial.POLICY_SETTING,
    about="One agent's rule for one action: its select, its words where it cannot change, or why it has none.",
    rules="""
    A rule is read and changed where it sits, in its agent's column of the rules table
    (`capability_policy.table`): a select in the rule's tone for whoever may save the rules, else the
    chosen words in that tone, and past the agent's grant the reason, muted, on one line.
    """,
    example=tags.POLICY_TABLE,
    states=tags.POLICY_TABLE_STATES,
)

CHANGE = Part(
    purpose=Purpose.VALUES,
    name="",
    partial=Partial.CHANGE,
    about="One value changed: what it was, an arrow, what it is.",
    classes=("change", "change-arrow", "change-to"),
    rules="""
    **A change is one primitive.** A value and the one it changes into (a running version and the
    newer release, an installed package and the version that fixes it) is `{% include
    "partials/_change.html" with from=… to=… %}`, with `code=True` for identifiers and `url` to link
    the new value. Old value, arrow and new value share one baseline. A narrow line breaks only between
    the two values, with the arrow kept beside the new one, or on the line before it where the two do
    not fit together, so a value breaks only where it is wider than its line alone. A reader hears
    "1.2.3 to 1.3.0" rather than an arrow.
    """,
    states=records.CHANGE_STATES,
)

CREDENTIAL_FIX = Part(
    purpose=Purpose.PROBLEMS,
    name="",
    partial=Partial.CREDENTIAL_FIX,
    about="What a connection's credential lacks, and the one approved fix in numbered steps.",
    example=tags.CREDENTIAL_FIX,
    rules="""
    **A credential's fix is one notice.** The permissions it lacks, then the steps of the one fix
    `application.connections.credential_mint` approves, a warning notice a connection's row opens
    to; the row's own line says what is missing.
    """,
)

CONNECTION_READ = Part(
    purpose=Purpose.PROBLEMS,
    name="",
    partial=Partial.CONNECTION_READ,
    about="One thing a connection reads: its name, and opened, how its last reading went.",
    rules="""
    A part of a connection's Reads, given the `read` and its `connection`: its name, quiet where its
    credential cannot use it, then on the row's open line its state word in its tone where it was not
    read cleanly, its record count where it was, and why it was not read. A reading whose records join
    no subject (`ObservationSpec.joins`) is shown on no other page, so its `newest` record follows the
    count: its title, what it says and when (`newest_at`).
    """,
    example=records.CONNECTION_READ,
    states=records.CONNECTION_READ_STATES,
)
CONNECTION_ABILITY = Part(
    purpose=Purpose.PROBLEMS,
    name="",
    partial=Partial.CONNECTION_ABILITY,
    about="One thing a connection's credential lets HQ do, quiet where HQ cannot use it.",
    rules="""
    A part of a connection's row, given the `state` and its `connection`: the ability's name, and its
    permission note in its tone where it differs from its neighbors or cannot be used.
    """,
)

PARTS = (
    FIELD,
    POLICY_SETTING,
    RESPONSE_CHECK,
    Part(
        purpose=Purpose.FORMS,
        name="",
        partial="django/forms/widgets/choice_cards.html",
        about="A choice of one, each option a card saying what it does.",
        classes=("choice-card", "choice-card-what", "choice-cards"),
        example=forms.CHOICE_CARDS,
        rules="""
        **A choice that has a consequence says it.** A field whose few answers each change something
        different declares `ChoiceCards(described=...)` (`hq/platform/application/forms.py`). Each answer
        is a card of its radio, with its few words as the radio's name and what choosing it does as its
        description. The whole card is pressable. It draws through the form's own loop, so no page writes
        its markup. *Catalog:* `form/choice-cards`.
        """,
    ),
    Part(
        purpose=Purpose.FORMS,
        name="",
        partial="django/forms/widgets/suffixed.html",
        about="A text input with its unit after it.",
        classes=("input-suffix",),
        example=forms.SUFFIXED,
        rules="""
        A number with a unit declares `SuffixedInput(suffix=...)`, the unit beside the box. It draws
        through the form's own loop, so no page writes its markup.
        """,
    ),
    TABLE_HEADING,
    ROW_GROUP,
    ROW_ACTIONS,
    ROW_SELECT,
    ROW_TOGGLE,
    CHART,
    CADENCE,
    CADENCE_MARK,
    MONTH_GRID,
    WEEK_PLAN,
    ASK,
    PAGE_ACTION,
    WRITE_GAP,
    APPROVAL_CARD,
    PAGE_HEAD,
    MODAL,
    READING_AGE,
    WORK_QUEUE,
    ORIGIN_PANEL,
    INSIGHT_FACTS,
    OPERATOR_STEPS,
    ICON_LINKS,
    _part(
        "activity_calendar",
        "One month of plan against execution, from `hq_sdk.ui.ActivityCalendar`.",
        *("activity-calendar", "calendar-controls", "calendar-date", "calendar-day", "calendar-dot"),
        *("calendar-legend", "calendar-marks", "calendar-period", "calendar-weekday"),
        "is-filler",
        purpose=Purpose.FIGURES,
        draws=(CHART, MONTH_GRID, WEEK_PLAN),
        public=True,
        example=charts.ACTIVITY_CALENDAR,
        states=charts.ACTIVITY_CALENDAR_STATES,
    ),
    _part(
        "allocation",
        "Parts of one whole as one bar, from `hq_sdk.ui.AllocationBar`.",
        purpose=Purpose.FIGURES,
        public_classes=("allocation",),
        draws=(CHART,),
        public=True,
        example=records.ALLOCATION,
        states=records.ALLOCATION_STATES,
    ),
    _part(
        "cadence_matrix",
        "Several cadences over the same periods, from `hq_sdk.ui.CadenceMatrix`.",
        purpose=Purpose.FIGURES,
        draws=(CADENCE, CADENCE_MARK),
        public=True,
        example=charts.CADENCE_MATRIX,
    ),
    _part(
        "calendar_nav",
        "A calendar's way to the month before and after, and back to today.",
        "calendar-nav",
        "calendar-now",
        purpose=Purpose.FIGURES,
    ),
    _part(
        "calendar_sources",
        "The calendar's sources, each a toggle with its color swatch.",
        purpose=Purpose.FIGURES,
        draws=(CHART, MONTH_GRID),
        rules="""
        A `{% list %}` of the sources, each a menu row's `{% button %}` with `post` and `pressed`, its box
        in its series color, or its swatch beside its name for a reader who may not choose.
        """,
        example=records.CALENDAR_SOURCES,
    ),
    CHANGE,
    CONNECTION_ABILITY,
    CONNECTION_READ,
    CREDENTIAL_FIX,
    _part(
        "chart_tabs",
        "Up to four charts of one thing in the space of one.",
        *("chart-panel", "chart-panel-*", "chart-tab", "chart-tab-input", "chart-tablist", "chart-tabs"),
        purpose=Purpose.FIGURES,
        public=True,
        example=charts.CHART_TABS,
    ),
    _part(
        "command_center",
        "Search across HQ, its results grouped, each a place to go or a command to run.",
        *("command-center-arrow", "command-center-copy", "command-center-destination", "command-center-empty"),
        *("command-center-enter-hint", "command-center-evidence", "command-center-footer"),
        *("command-center-group-label", "command-center-loading", "command-center-more", "command-center-option"),
        *("command-center-options", "command-center-palette", "command-center-query", "command-center-results"),
        "command-center-title",
        purpose=Purpose.FRAME,
        states=pages.COMMAND_CENTER_STATES,
    ),
    _part(
        "connection_loading",
        "The connection dialog while its checks run.",
        *("conn-live", "conn-pending", "conn-pulse", "conn-samples"),
        purpose=Purpose.FRAME,
    ),
    _part(
        "connection_peering",
        "The connection page's peering of you, the link and HQ.",
        *("conn-carriage", "conn-carriage-*", "conn-headline", "conn-link", "conn-link-*", "conn-link-line"),
        *("conn-peer", "conn-peer-name", "conn-peering", "conn-peering-frame", "conn-row-note"),
        "conn-sub",
        purpose=Purpose.FIGURES,
        rules="""
        **A connection is its two ends and the link between them.** It draws You, the link and HQ side by
        side, the link in its network's color and the verdict's. It stacks the three in one column when
        its own box is too narrow for them, wherever it is drawn. Its `#carriage` is a fact's value: which
        network the link rides over, with a lookup of the address a link across the internet comes from.
        The dialog's shell before the panel arrives (`partials/_connection_loading.html`) is the panel's
        own box.
        """,
        example=connection.CONNECTION_PEERING,
        states=connection.CONNECTION_PEERING_STATES,
    ),
    _part(
        "demo_about",
        "The About dialog's body on a saved copy of HQ: what it is, the pages to try, what built it.",
        purpose=Purpose.FRAME,
        draws=(MODAL,),
        example=pages.DEMO_ABOUT,
    ),
    _part(
        "demo_foot",
        "A saved copy's foot, which opens its About dialog.",
        "demo-about",
        "demo-about-dot",
        "demo-foot",
        purpose=Purpose.FRAME,
        example=pages.DEMO_FOOT,
    ),
    _part(
        "document_picture",
        "A picture of a document (a scan, a photo of a receipt), held in a page's shape before it arrives.",
        "document-picture",
        purpose=Purpose.VALUES,
        public=True,
        example=records.DOCUMENT_PICTURE,
        states=records.DOCUMENT_PICTURE_STATES,
    ),
    _part(
        "figure_drawing",
        "What a figure looks like beside its value: dots for a part of a whole, a line for a direction.",
        *("is-latest", "figure-trend", "figure-trend-dot", "figure-trend-hit"),
        purpose=Purpose.FIGURES,
        draws=(CHART,),
    ),
    DOTS,
    _part(
        "dropzone",
        "A file field that also accepts a drop.",
        *("dropzone", "dropzone-files", "dropzone-hint", "dropzone-title"),
        purpose=Purpose.FORMS,
        draws=(FIELD,),
        public=True,
        example=forms.DROPZONE,
        states=forms.DROPZONE_STATES,
    ),
    _part(
        "empty_state",
        "The one empty state: what is missing, then what would fill it.",
        "empty",
        "empty-cta",
        purpose=Purpose.VALUES,
        public=True,
        rules="""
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
        """,
        example=records.EMPTY_STATE,
        states=records.EMPTY_STATE_STATES,
    ),
    _part(
        "error_page",
        "An error page's body: its code, what went wrong and the way on.",
        *("error-page", "error-page-body", "error-page-code"),
        purpose=Purpose.FRAME,
        draws=(PAGE_HEAD,),
        rules="""
        `{% include "partials/_error_page.html" with code="404" title="Page not found" body="..."
        search=user.is_authenticated only %}` is the whole of what 403, 404 and 500 show. It stands
        outside the page frame and so titles itself: the status over the title, what happened and what to
        do, and the one way back to the dashboard. `request_id` names the id the log line for the failure
        carries, linked to `error_url`, the page of the error HQ kept under it, for a reader who may open
        it, and `search` offers the search field.
        """,
        example=pages.ERROR_PAGE,
        states=pages.ERROR_PAGE_STATES,
    ),
    _part(
        "example_connection",
        "The mark of a saved copy's example connection.",
        "example-connection",
        purpose=Purpose.FRAME,
        rules="""
        **A saved copy never says "you" about another reader.** Anything that describes the reader's own
        connection includes this part. On a live HQ it renders nothing; on a saved copy
        (`SEVERINO_RENDERED_COPY`, set only in code by whatever renders the copy, as the demo does) it
        marks the line as an example connection, not the reader's. *Gate:*
        `tools/demo_check.py` on the built demo.
        """,
        example=connection.EXAMPLE_CONNECTION,
        states=connection.EXAMPLE_CONNECTION_STATES,
    ),
    _part(
        "form",
        "A form that writes: its token, its errors, its fields or its table, and its closing row.",
        "is-question",
        purpose=Purpose.FORMS,
        public_classes=("form",),
        public=True,
        rules="""
        **A form's fields take as many columns as fit.** Fields flow in reading order across as many
        columns as hold a field of 18rem, so a wide frame gains columns rather than stretching each input,
        and a phone's is one. A textarea, a group of choices, a field marked wide, errors, a command's
        confirmation and the actions take the row. A group of checkboxes reads across. A field marked
        `starts_pair` (a range's start) begins a row and the field after it ends the pair there, so the
        two read across together and a third column never splits them. A command's form is this grid too:
        `.form` is the one form layout. *Catalog:* `form/page-pairs`.

        **Every form a page is about is drawn one way.** A page that is a record's form or a command's is
        the frame `form_page.html`: one card spanning its column holding this one partial. It draws the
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
        the way back, never the template, and a record's form page is the frame with nothing of its own
        (`form_fields`, `form_note` from the view). A form whose verb can't be pressed because its
        connection can't make the change passes `gap`; the closing row draws the verb unusable and what it
        needs beside it. A form a script or test finds names its `data-` attributes as `hooks`. A form
        answered in another region's place gives that region's id as `in_place`. *Catalog:*
        `form/write-gap`. *Gate:* the `form` shape of `hand_drawn.SHAPES`, which holds every form that
        writes to the form part.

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
        """,
        example=forms.FORM,
    ),
    _part(
        "form_actions",
        "A form's closing row: its one verb, Cancel, and what saving does.",
        "form-actions-note",
        purpose=Purpose.FORMS,
        rules="""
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
        """,
        public=True,
        example=forms.FORM_ACTIONS,
        states={
            "in-place": forms.FORM_ACTIONS_IN_PLACE,
            "bar": forms.FORM_ACTIONS_BAR,
            "bar-changed": forms.FORM_ACTIONS_BAR_CHANGED,
        },
    ),
    _part(
        "form_errors",
        "What was wrong with a submitted form as a whole, above its fields.",
        purpose=Purpose.FORMS,
        public=True,
        example=forms.FORM_ERRORS,
    ),
    _part(
        "icon",
        "One of the host's icons, by `name`, the height of the text beside it.",
        "icon",
        purpose=Purpose.VALUES,
        public=True,
        example=records.ICON,
    ),
    _part(
        "identity",
        "An account's picture, name and handle.",
        *("identity", "identity-name", "identity-picture", "identity-words"),
        purpose=Purpose.VALUES,
        public=True,
        rules="""
        **An account is named by this part.** It draws its picture (a `data:` URI or an HQ path, never
        another host's address) and its name, with a state beside it drawn by `{% status %}`. Its handle
        leads to it, then a line in its own words. In a card followed by a band of counts (`{% facts
        layout="band" %}`), the two share one line once the card holds the identity beside four counts
        across, as the Starred page heads with your GitHub profile, and the band takes the line below when
        narrower.
        """,
        example=connection.IDENTITY,
        states=connection.IDENTITY_STATES,
    ),
    _part(
        "insight_grid",
        "Readings that need interpreting, each with its next step.",
        *("insight-action", "insight-body", "insight-card", "insight-grid", "insight-head", "insight-title"),
        "insight-value",
        purpose=Purpose.RECORDS,
        example=records.INSIGHT_GRID,
        public=True,
        states=records.INSIGHT_GRID_STATES,
    ),
    _part(
        "job_progress",
        "A running job and what it is doing.",
        *("job-bar", "job-note", "job-progress", "job-progress-head"),
        purpose=Purpose.CONTROLS,
        public=True,
        example=pages.JOB_PROGRESS,
        states=pages.JOB_PROGRESS_STATES,
    ),
    _part(
        "linked_text",
        "Free text written by hand, with the names HQ knows in it as links.",
        "linked-text",
        purpose=Purpose.VALUES,
        rules="""
        Every free text written by hand (a record's notes, a message sent through the contact form) is this
        part, over the text's runs that `application.where_it_runs.named_links` finds: each name a link as
        every mention is, and its line breaks kept.
        """,
        example=records.LINKED_TEXT,
    ),
    _part(
        "messages",
        "What the last action said, each message in its tone.",
        "messages",
        purpose=Purpose.FRAME,
        rules="""
        A page's messages stand over the page in the window's corner, each line a toast that leaves after a while
        unless it is an error. The component catalog draws each line in place (`_messages.html#lines`), every tone
        visible where its entry stands, as it draws Search's results outside their dialog, so the
        toast's corner and its shadow are the page's alone.
        """,
        example=pages.MESSAGES,
    ),
    _part(
        "page_navigation",
        "A page's map of its sections.",
        "page-nav",
        "page-nav-list",
        purpose=Purpose.FRAME,
        example=pages.PAGE_NAVIGATION,
        states=pages.PAGE_NAVIGATION_STATES,
    ),
    _part(
        "pagination",
        "A long list's way to its other pages.",
        "pagination",
        purpose=Purpose.FRAME,
        example=records.PAGINATION,
        states=records.PAGINATION_STATES,
    ),
    _part(
        "problems",
        "The open problems and the work about what a page shows, as the queue's own rows in one card.",
        "problems-here",
        purpose=Purpose.PROBLEMS,
        rules="""
        **The page's cut of the queue.** A thing's page draws the rows Needs you holds about it from this
        part, in one card, drawn as the dashboard's card draws the queue, each row saying how it stands
        by its own mark. On a page made of parts a part's rows sit in that part's card
        (`partials/_problems.html#rest`); one whose part the page does not draw stays in the problems'
        card. The status at the top counts them by urgency ("1
        urgent · 1 needs attention") and links to the first, and a figure in the summary band takes the
        tone of its part's problems.
        """,
        example=records.PROBLEMS,
        states=records.PROBLEMS_STATES,
    ),
    _part(
        "record_list",
        "A compact list of records, from `hq_sdk.ui.ListRow`.",
        *("cat-*", "cat-dot", "list-rows", "row-chips", "row-snippet", "whole-rows"),
        purpose=Purpose.RECORDS,
        public_classes=("row-empty", "row-main", "row-meta"),
        public=True,
        rules="""
        A row of a record list (`.list-rows`) reads as one line: its meta follows its name a gap after,
        never at the row's far side across an empty middle. What can be done to the record ends its line:
        `ListRow.actions`, each a `PageAction`, drawn as compact controls, a POST through `{% button %}`,
        a glyph named aloud by its `title`, and a refused one saying why (`refusal`). A row that names
        a thing HQ links (a related record, a project) is named by its `EntityLink`, in place of a
        `RowTitle`, and draws it as every mention of a thing is drawn. Its `state` is a `Badge`, words in
        their tone, so state is never color alone. A project's row gives its
        `category`, drawn as that category's color (`--cat-*`) before the title, its name in `detail`. A
        search hit gives its `snippet`, where the record matched, as runs of the record's own text each
        with whether it is the match: a line of its own under the row, two lines at most, the match
        marked. It is quoted as the record holds it, so it is the one field not held to words. Search
        draws every group of results this way, the count in its filter bar, a way to each group in the
        page navigation over them, and the hint before a search as a notice. A row's `chips` are the words
        a place is known by besides its name (a machine's state, the abilities a search matched), each a
        chip (`{% status chip=True %}`) after its line. A list of places to go, as search draws the
        machines, pages and commands it found, is included `with whole_rows=True`. Each row is its title's
        link, stretched over the row, so the row is one target and its markup stays a link around a name.
        """,
        example=records.RECORD_LIST,
        states=records.RECORD_LIST_STATES,
    ),
    _part(
        "relationships",
        "What a thing is related to, a group per kind of relation.",
        "relation-source",
        purpose=Purpose.RECORDS,
        example=records.RELATIONSHIPS,
    ),
    _part(
        "row_field",
        "One field of a form whose fields stand one to a row of a table, in its row.",
        purpose=Purpose.RECORDS,
        draws=(FIELD,),
        public=True,
        example=forms.ROW_FIELD,
    ),
    _part(
        "page_sections",
        "The bands a detail page grows from what HQ knows, each a section of a table, a history or readouts.",
        purpose=Purpose.FRAME,
        rules="""
        A band on a detail page (`ServiceSection`) is drawn by this part, never by a page's own markup, so a
        page grows a band because a resolver produced one: a function and a registry entry, not an edit to
        a template. Its table is `{% data_table %}`; a band of audit events (`history`) is
        `{% history_table %}`; each readout a fold under it. A band whose rows are the latest of more links
        to the rest from its heading (`more_url`), and a folded one's heading is its toggle, its count
        saying what is behind it. A page draws the bands that take a flow's whole row (`spans_row=True`)
        ahead of its short ones (`spans_row=False`), so its flow paints in the order it reads. A band
        that `follows` a read set is a live region of its page, drawn again as a change to that set
        commits; a band of runs follows `run` while one it shows has yet to end, so a run started from
        the page moves from Waiting to its end in place.
        """,
        example=pages.PAGE_SECTIONS,
    ),
    _part(
        "row_fold",
        "The fold that opens a row to its whole record.",
        "row-fold",
        purpose=Purpose.RECORDS,
        example=records.ROW_FOLD,
    ),
    _part(
        "share_list",
        "Ranked shares, each a bar against the largest.",
        "bar-label",
        "bar-list",
        "bar-row",
        "bar-value",
        purpose=Purpose.FIGURES,
        draws=(METER,),
        public=True,
        rules="""
        A ranked list of shares, as the pages and sources of a site's traffic are: each row its label and
        figure on one line over a bar of its size against the largest row's, so a long tail still reads
        apart. The bar is `partials/_meter.html`'s, and a label past its line is cut, whole on hover.
        """,
        example=charts.SHARE_LIST,
    ),
    _part(
        "site_header",
        "The header every page opens with: the brand, the places, the search and the user's menu.",
        *("action-badge", "brand", "demo-flag", "global-search", "nav-group", "nav-group-button", "nav-group-label"),
        *("nav-group-panel", "primary-nav", "search-key", "search-label", "site-header", "skip-link"),
        *("menu-identity", "menu-identity-picture", "menu-identity-when", "menu-identity-who", "menu-item"),
        *("menu-item-note", "menu-item-split", "menu-item-status", "menu-places", "menu-setting", "menu-settings"),
        *("menu-theme", "menu-theme-label", "menu-theme-option", "menu-theme-options", "role-mark"),
        *("user-avatar", "user-menu", "user-menu-panel", "user-name"),
        purpose=Purpose.FRAME,
        pieces=("partials/_user_menu.html",),
        rules="""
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
        """,
        example=pages.SITE_HEADER,
        states=pages.SITE_HEADER_STATES,
    ),
    _part(
        "sweep_freshness",
        "How fresh each reading is, the stale and the unreachable marked.",
        "sweep",
        purpose=Purpose.FIGURES,
        example=records.SWEEP_FRESHNESS,
        states=records.SWEEP_FRESHNESS_STATES,
    ),
    _part(
        "table_toolbar",
        "A list's toolbar: its filters, its sort, its columns and what is selected.",
        *("table-filter-menu", "table-filter-options", "table-selection", "table-sort", "table-fields", "table-toggle"),
        purpose=Purpose.RECORDS,
        rules="""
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
        """,
        states=records.TABLE_TOOLBAR_STATES,
    ),
    _part(
        "timeline",
        "Chronological linked events, from `hq_sdk.ui.Timeline`.",
        *("timeline-*", "timeline-copy", "timeline-item", "timeline-list"),
        purpose=Purpose.RECORDS,
        public=True,
        example=records.TIMELINE,
        states=records.TIMELINE_STATES,
    ),
    _part("tip", "The tip a chart's point shows when pointed at.", "chart-tip", purpose=Purpose.FIGURES),
    _part(
        "toggle_set",
        "A set of toggles that filter what a view shows.",
        "toggle-set",
        purpose=Purpose.RECORDS,
        public=True,
        rules="""
        No chip walls: a set of on-or-off choices is this part, checkboxes in a row of their own words
        under one hidden legend, named (`name=`) when Filter sends them and unnamed when the page's script
        narrows what it already holds.
        """,
        example=forms.TOGGLE_SET,
    ),
    TOPOLOGY_MAP,
    _part(
        "visit_refresh",
        "Whether what a page shows is fresh, and the control that reads it again.",
        *("ask-quiet", "strut", "visit-slot", "visit-status"),
        purpose=Purpose.FRAME,
        draws=(ASK,),
        rules="""
        **A page about one thing asks for that thing's readings.** A machine's page, a service's page and
        a record's page name which page they are as `page_visit` (`visit_refresh.page_visit`). They do so
        only where a controller will read what it asks for (`cadence.WorkerStanding.takes_reads`): one
        whose heartbeat says it reports to this HQ, and is not silent. Where none will, the page draws no
        ask and no note, so it never promises a refresh that cannot come. `page.html` draws the ask, and
        its note ends the head's first line, in room of its own; a line whose longest word or date leaves
        it none hides it. Nobody pressed the ask, so its note says nothing while the readings are under
        way or once they land, which the page drawn again shows: it says only a failure, and the offer of
        a newer reading it could not draw in place. An unseen strut of that offer, word for word, sizes
        its slot (`asks.NEWER_READING` and `SHOW_NEWER`, which the script writes from the page), so the
        trail beside it never moves whatever the note says. Only a failure's sentence is cut, whole in its
        title. The dashboard names itself only when a reading its queue is drawn from is due
        (`visit_refresh.PAGES`), and the connection panel only when the tailnet, container or posture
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
        """,
        states=pages.VISIT_REFRESH_STATES,
    ),
    METER,
)
