"""The shared parts no tag draws, which a template includes by path, each
declared once as a ``Part``. A tag's part is declared where its tag is
registered; the template contract reads both (``template_contract.parts``)."""

from hq.platform.application.pieces import Partial
from hq.platform.core.included_actions import ASK, PAGE_ACTION, RUN_EVIDENCE
from hq.platform.core.included_notifications import (
    ICON_LINKS,
    INSIGHT_FACTS,
    NOTIFICATIONS,
    OPERATOR_STEPS,
    ORIGIN_PANEL,
)
from hq.platform.core.part_examples import charts, connection, forms, graph, pages, records, tags
from hq.platform.core.template_parts import Part, Purpose, included as _part
from hq.platform.core.templatetags.table_tags import ROW_ACTIONS, ROW_GROUP, ROW_SELECT, ROW_TOGGLE, TABLE_HEADING

FIELD = Part(
    purpose=Purpose.FORMS,
    name="",
    partial="django/forms/field.html",
    about="A form field as every form draws it: its label, its control, its help and its errors.",
    pieces=("django/forms/widgets/clearable_file_input.html",),
    example=forms.FIELD,
    rules="""
    A field is the view's Django form field, so its label, help, errors and required mark come with it.
    One posted with a button outside the form names that form in its widget's `form` attribute.
    """,
)
CHART = _part(
    "chart",
    "A measure over time from `hq_sdk.ui.line_chart`, or quantities that add up from "
    "`hq_sdk.ui.stacked_bar_chart`, or a spatial path from `hq_sdk.ui.PathChart`.",
    purpose=Purpose.FIGURES,
    pieces=("partials/_chart_legend.html", "partials/_chart_path.html"),
    rules="""
    A chart is a series, a `PathChart` (paths, markers, an optional scale and its named bands) or
    another drawing in the same frame. It makes no outside request.

    - Every drawing's legend is `partials/_chart_legend.html`, given the drawing, which says its keys
      (`legend_keys`, each a `drawings.LegendKey`).
    - A value axis is `chart_numbers.Axis`: round steps, each tick with its unit's sign ($40k, 80%), and
      the unit's words once over the axis.
    - A crowded axis thins its labels. The table under the chart names every one.
    """,
    example=charts.CHART,
    states=charts.CHART_STATES,
)
CADENCE = _part(
    "cadence",
    "Whether a thing happened, period by period, from `hq_sdk.ui.Cadence`.",
    purpose=Purpose.FIGURES,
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
    purpose=Purpose.FIGURES,
    draws=(CHART,),
    example=records.MONTH_GRID,
    states=records.MONTH_GRID_STATES,
)
WEEK_PLAN = _part(
    "week_plan",
    "Which days of the week a thing is scheduled for, from `hq_sdk.ui.WeekPlan`.",
    purpose=Purpose.FIGURES,
    draws=(CHART,),
    example=charts.WEEK_PLAN,
)
PAGE_HEAD = _part(
    "page_head",
    "A page's head: its trail, its title, its facts and its actions, the overflow of them in a menu.",
    purpose=Purpose.FRAME,
    rules="""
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
    """,
    example=pages.PAGE_HEAD,
    states=pages.PAGE_HEAD_STATES,
)
MODAL = _part(
    "modal",
    "A dialog: its title, what it is for, the body a template names, and its close.",
    purpose=Purpose.FRAME,
    pieces=("partials/_about.html",),
    example=pages.MODAL,
    rules="""
    The shared dialog, opened with `command="show-modal"` and no script.

    - Long reference text (a reading's method, a server's instructions) opens in it from the info button
      of `partials/_about.html`. Content the page's job depends on stays on the page.
    - That button goes in a section's body or a head's aside, never in a fold's summary, where a screen
      reader loses it.
    - `popover=True` opens the part in place, as an urgency's origin does.
    - It is a form's width. `size="wide"` makes it a page in a dialog, as the connection panel is.
    """,
    states=pages.MODAL_STATES,
)
READING_AGE = Part(
    purpose=Purpose.VALUES,
    name="",
    partial=Partial.READING_AGE,
    about="When a reading was taken, `at` the moment, in the one wording every page uses; `unread` why there is none.",
    rules="""
    The age of what was read is this part, over the reading's `Freshness`. A reading on time says
    nothing.

    - Past its kind's limit (`application.freshness`) it leads with "Out of date", or "Could not be
      read" where a try failed (`tried`), then says when it was last read.
    - A kind whose moment is the fact, as a heartbeat is, declares `ReadCadence.heartbeat` and is said
      while current too.
    - `at`, the moment alone, is for a "Last read" column or band. How often a kind is read is said only
      there.
    """,
    example=pages.READING_AGE,
    states=pages.READING_AGE_STATES,
)
TOPOLOGY_MAP = _part(
    "topology_map",
    "The map of how things connect, laid out and filtered by its own script, each node's edges stated from it.",
    purpose=Purpose.FIGURES,
    pieces=("partials/_relation_list.html",),
    rules="""
    A graph is drawn by this part from what the map's view (`drawn`) hands it: the filter bar, a lane of
    cards for each declared kind, and one panel beside the lanes for the selected node. A lane is named
    for its kind, never "records". A page's own list of what a record relates to is
    `page_relations.relations` instead.
    """,
    example=graph.TOPOLOGY_MAP,
    states=graph.TOPOLOGY_MAP_STATES,
)

DOTS = Part(
    purpose=Purpose.FIGURES,
    name="",
    partial=Partial.DOTS,
    about="The things a figure counts as a row of dots, each in the tone it stands in.",
    rules="""
    A run of dots, one for each part of a whole, beside a fact's value or in a table's cell. The figure
    beside it says the whole.

    - A filled dot takes its thing's own `tone`: green healthy, amber needs attention, red a serious
      problem, gray where nothing checks it. An empty ring (`filled=False`) is a machine that is away or
      not monitored, or a run that failed.
    - Beside a value it fills two rows at most, keeping those that need a reader first (`Dots.drawn`). A
      history (`ordered=True`, oldest first) keeps its latest. A table's cell draws every one.
    """,
    example=records.DOTS,
    states=records.DOTS_STATES,
)
METER = Part(
    purpose=Purpose.FIGURES,
    name="",
    partial=Partial.METER,
    about="A proportion as a bar, or as a segment for each of what it counts.",
    rules="""
    A share of a whole, or of the largest of several, is this part, given its `value` and its `max`. No
    template writes a width. Given `marks` (each with a `tone`, and a `group`), it draws a segment for
    each in its tone instead, and `label` says them aloud.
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
    (connection.js), never from the settings meant to produce it. Until then its state says it is being
    read.
    """,
    example=connection.RESPONSE_CHECK,
)

POLICY_SETTING = Part(
    purpose=Purpose.FORMS,
    name="",
    partial=Partial.POLICY_SETTING,
    about="One agent's rule for one action: its select, its words where it cannot change, or why it has none.",
    example=tags.POLICY_TABLE,
    states=tags.POLICY_TABLE_STATES,
)

CHANGE = Part(
    purpose=Purpose.VALUES,
    name="",
    partial=Partial.CHANGE,
    about="One value changed: what it was, an arrow, what it is.",
    rules="""
    A value and the one it changes into is `{% include "partials/_change.html" with from=… to=… %}`,
    with `code=True` for identifiers and `url` to link the new value. A reader hears "1.2.3 to 1.3.0".
    """,
    example=records.CHANGE,
    states=records.CHANGE_STATES,
)

CREDENTIAL_FIX = Part(
    purpose=Purpose.PROBLEMS,
    name="",
    partial=Partial.CREDENTIAL_FIX,
    about="What a connection's credential lacks, and the one approved fix in numbered steps.",
    example=tags.CREDENTIAL_FIX,
)

CONNECTION_READ = Part(
    purpose=Purpose.PROBLEMS,
    name="",
    partial=Partial.CONNECTION_READ,
    about="One thing a connection reads: its name, and opened, how its last reading went.",
    rules="""
    Given the `read` and its `connection`, a reading's name, and on the open line its record count, or
    why it was not read. One whose records join no subject (`ObservationSpec.joins_by`) is shown on no
    other page, so its `newest` record follows the count.
    """,
    example=records.CONNECTION_READ,
    states=records.CONNECTION_READ_STATES,
)
CONNECTION_ABILITY = Part(
    purpose=Purpose.PROBLEMS,
    name="",
    partial=Partial.CONNECTION_ABILITY,
    about="One thing a connection's credential lets HQ do, quiet where HQ cannot use it.",
    example=records.CONNECTION_ABILITY,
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
        example=forms.CHOICE_CARDS,
        rules="""
        A field whose few answers each change something different declares `ChoiceCards(described=...)`
        (`hq/platform/application/forms.py`). Each answer is a card, its few words and then what choosing it
        does.
        """,
    ),
    Part(
        purpose=Purpose.FORMS,
        name="",
        partial="django/forms/widgets/open_select.html",
        about="A list of what HQ knows, whose last option opens a box for an answer of the person's own.",
        example=forms.OPEN_SELECT,
        states=forms.OPEN_SELECT_STATES,
        rules="""
        A field that may hold a value HQ does not know offers `OTHER` (`hq/platform/application/forms.py`)
        as its last choice, labeled for what the person writes ("Another address"). The field's value is
        what the box then holds.
        """,
    ),
    Part(
        purpose=Purpose.FORMS,
        name="",
        partial="django/forms/widgets/suffixed.html",
        about="A text input with its unit after it.",
        example=forms.SUFFIXED,
        rules="""
        A number with a unit declares `SuffixedInput(suffix=...)`.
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
    RUN_EVIDENCE,
    PAGE_HEAD,
    MODAL,
    READING_AGE,
    NOTIFICATIONS,
    ORIGIN_PANEL,
    INSIGHT_FACTS,
    OPERATOR_STEPS,
    ICON_LINKS,
    _part(
        "activity_calendar",
        "One month of plan against execution, from `hq_sdk.ui.ActivityCalendar`.",
        purpose=Purpose.FIGURES,
        draws=(CHART, MONTH_GRID, WEEK_PLAN),
        example=charts.ACTIVITY_CALENDAR,
        states=charts.ACTIVITY_CALENDAR_STATES,
    ),
    _part(
        "allocation",
        "Parts of one whole as one bar, from `hq_sdk.ui.AllocationBar`.",
        purpose=Purpose.FIGURES,
        draws=(CHART,),
        example=records.ALLOCATION,
        states=records.ALLOCATION_STATES,
    ),
    _part(
        "calendar_nav",
        "A calendar's way to the month before and after, and back to today.",
        purpose=Purpose.FIGURES,
    ),
    _part(
        "calendar_sources",
        "The calendar's sources, each a toggle with its color swatch.",
        purpose=Purpose.FIGURES,
        draws=(CHART, MONTH_GRID),
        example=records.CALENDAR_SOURCES,
    ),
    _part(
        "link_chips",
        "Places to go, a chip each, from `outward_links`.",
        purpose=Purpose.RECORDS,
        example=records.LINK_CHIPS,
    ),
    CHANGE,
    CONNECTION_ABILITY,
    CONNECTION_READ,
    CREDENTIAL_FIX,
    _part(
        "chart_tabs",
        "Up to four charts of one thing in the space of one.",
        purpose=Purpose.FIGURES,
        example=charts.CHART_TABS,
    ),
    _part(
        "command_center",
        "Search across HQ, its results grouped, each a place to go or a command to run.",
        purpose=Purpose.FRAME,
        states=pages.COMMAND_CENTER_STATES,
    ),
    _part(
        "connection_loading",
        "The connection dialog while its checks run.",
        purpose=Purpose.FRAME,
    ),
    _part(
        "connection_peering",
        "Your device, HQ, and the link between them.",
        purpose=Purpose.FIGURES,
        example=connection.CONNECTION_PEERING,
        states=connection.CONNECTION_PEERING_STATES,
    ),
    _part(
        "demo_about",
        "The About dialog's body on an HQ of example data, saved or running: what it is, the pages to try, who made it.",
        purpose=Purpose.FRAME,
        draws=(MODAL,),
        example=pages.DEMO_ABOUT,
        states=pages.DEMO_ABOUT_STATES,
    ),
    _part(
        "demo_foot",
        "The foot of an HQ of example data, saved or running, which says so and opens its About dialog.",
        purpose=Purpose.FRAME,
        example=pages.DEMO_FOOT,
        states=pages.DEMO_FOOT_STATES,
    ),
    _part(
        "document_picture",
        "A picture of a document (a scan, a photo of a receipt), held in a page's shape before it arrives.",
        purpose=Purpose.VALUES,
        example=records.DOCUMENT_PICTURE,
        states=records.DOCUMENT_PICTURE_STATES,
    ),
    _part(
        "figure_drawing",
        "What a figure looks like beside its value: dots for a part of a whole, a line for a direction.",
        purpose=Purpose.FIGURES,
        draws=(CHART,),
    ),
    DOTS,
    _part(
        "dropzone",
        "A file field that also accepts a drop.",
        purpose=Purpose.FORMS,
        draws=(FIELD,),
        example=forms.DROPZONE,
        states=forms.DROPZONE_STATES,
    ),
    _part(
        "empty_state",
        "The one empty state: what is missing, then what would fill it.",
        purpose=Purpose.VALUES,
        rules="""
        A panel with nothing to show is not drawn. A page or a list with nothing says so with this part.

        - `message` is the fact alone, one sentence ("No playbooks adopted yet."), never how-to. `why`, the
          action and the page's controls say what would fill it.
        - An empty list says whether its own search or filters emptied it, and offers the way back. Controls
          that only make sense over data wait for the data.
        - An absence with a reason (not read yet, cannot be read) is `absent=`, an `absence.Absent` the view
          hands over.
        - `inline=True` is an absence where a value would stand: its words, quiet, with no frame.
        """,
        example=records.EMPTY_STATE,
        states=records.EMPTY_STATE_STATES,
    ),
    _part(
        "error_page",
        "An error page's body: its code, what went wrong and the way on.",
        purpose=Purpose.FRAME,
        draws=(PAGE_HEAD,),
        rules="""
        `{% include "partials/_error_page.html" with code="404" title="Page not found" body="..."
        search=user.is_authenticated only %}` is the whole of what 403, 404 and 500 show, outside the page
        frame. `body` says what happened and what to do. `request_id` names the log line's id, linked to
        `error_url` for a reader who may open it. `search` offers the search field.
        """,
        example=pages.ERROR_PAGE,
        states=pages.ERROR_PAGE_STATES,
    ),
    _part(
        "example_connection",
        "The label on a saved demo's made-up connection.",
        purpose=Purpose.FRAME,
        rules="""
        Anything that describes the reader's own connection includes this part. On a live HQ it draws
        nothing. On a saved copy (`SEVERINO_RENDERED_COPY`) it marks the line as an example connection, not
        the reader's. *Gate:* `tools/demo_check.py`.
        """,
        example=connection.EXAMPLE_CONNECTION,
        states=connection.EXAMPLE_CONNECTION_STATES,
    ),
    _part(
        "form",
        "A form that writes: its token, its errors, its fields or its table, and its closing row.",
        purpose=Purpose.FORMS,
        rules="""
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
        """,
        example=forms.FORM,
    ),
    _part(
        "form_actions",
        "A form's closing row: its one verb, Cancel, and what saving does.",
        purpose=Purpose.FORMS,
        rules="""
        A press leaves the closing row in place: the button shows it is busy and keeps its words, and a
        repeat press sends nothing while the first is out. A form with `bar=True` draws its verb as primary
        only once something is edited. A form that is the page keeps it primary from the first draw.
        """,
        example=forms.FORM_ACTIONS,
        states={
            "in-place": forms.FORM_ACTIONS_IN_PLACE,
            "bar": forms.FORM_ACTIONS_BAR,
            "bar-changed": forms.FORM_ACTIONS_BAR_CHANGED,
        },
    ),
    _part(
        "form_errors",
        "What was wrong with a submitted form that no field in sight says, above its fields.",
        purpose=Purpose.FORMS,
        rules="""
        An error on a field the form hides is said here, under the field's label.
        """,
        example=forms.FORM_ERRORS,
        states=forms.FORM_ERRORS_STATES,
    ),
    _part(
        "icon",
        "One of the host's icons, by `name`, the height of the text beside it.",
        purpose=Purpose.VALUES,
        example=records.ICON,
    ),
    _part(
        "identity",
        "An account's picture, name and handle.",
        purpose=Purpose.VALUES,
        rules="""
        An account is named by this part: its picture (a `data:` URI or an HQ path, never another host's
        address), its name, a state beside it drawn by `{% status %}`, its handle as a link, then a line in
        its own words.
        """,
        example=connection.IDENTITY,
        states=connection.IDENTITY_STATES,
    ),
    _part(
        "insight_grid",
        "Readings that need interpreting, each with its next step.",
        purpose=Purpose.RECORDS,
        example=records.INSIGHT_GRID,
        states=records.INSIGHT_GRID_STATES,
    ),
    _part(
        "job_progress",
        "A running job and what it is doing.",
        purpose=Purpose.CONTROLS,
        example=pages.JOB_PROGRESS,
        states=pages.JOB_PROGRESS_STATES,
    ),
    _part(
        "linked_text",
        "Free text written by hand, with the names HQ knows in it as links.",
        purpose=Purpose.VALUES,
        rules="""
        Free text written by hand (a record's notes, a contact message) is this part, over the runs
        `application.where_it_runs.named_links` finds. Each name it mentions is a link, and its line breaks
        are kept.
        """,
        example=records.LINKED_TEXT,
    ),
    _part(
        "messages",
        "What the last action said, each message in its tone.",
        purpose=Purpose.FRAME,
        example=pages.MESSAGES,
    ),
    _part(
        "page_navigation",
        "A page's map of its sections.",
        purpose=Purpose.FRAME,
        example=pages.PAGE_NAVIGATION,
        states=pages.PAGE_NAVIGATION_STATES,
    ),
    _part(
        "pagination",
        "A long list's way to its other pages.",
        purpose=Purpose.FRAME,
        example=records.PAGINATION,
        states=records.PAGINATION_STATES,
    ),
    _part(
        "problems",
        "The open problems and the work about what a page shows, as notification rows in one card.",
        purpose=Purpose.PROBLEMS,
        rules="""
        A thing's page draws the rows Notifications holds about it from this part, in one card. On a page
        made of parts, a part's rows sit in that part's card (`partials/_problems.html#rest`), and one whose
        part the page does not draw stays here.
        """,
        example=records.PROBLEMS,
        states=records.PROBLEMS_STATES,
    ),
    _part(
        "row_field",
        "One field of a form whose fields stand one to a row of a table, in its row.",
        purpose=Purpose.RECORDS,
        draws=(FIELD,),
        example=forms.ROW_FIELD,
    ),
    _part(
        "row_fold",
        "The fold that opens a row to its whole record.",
        purpose=Purpose.RECORDS,
        example=records.ROW_FOLD,
    ),
    _part(
        "site_header",
        "The header every page opens with: the brand, the places, the search and the user's menu.",
        purpose=Purpose.FRAME,
        pieces=("partials/_user_menu.html",),
        rules="""
        The site's one header. When room runs out the search field folds to a button, then the sections move
        behind the menu toggle.

        - A section is a disclosure, and opening one closes any other.
        - The user menu says whose session it is first (picture, name, what the account may do, how long ago
          they signed in), then what can be set, then its links. HQ keeps the picture, and no page loads it
          from the provider.
        """,
        example=pages.SITE_HEADER,
        states=pages.SITE_HEADER_STATES,
    ),
    _part(
        "table_toolbar",
        "A list's toolbar: its filters, its sort, its columns and what is selected.",
        purpose=Purpose.RECORDS,
        rules="""
        A list's filters, each a button that opens its panel.

        - A filter whose values grow with the records (a subject, a delivery id) is a `typed` `ListFilter`:
          one search field, matched whole.
        - A list that declares its span (`ListSpan`) gets one more, a date-time field for each bound,
          `since` and `before`, in HQ's time zone.
        - A script or a check finds a field by the name it is sent as, `q` for the search, never by its type
          or whether it shows.
        """,
        states=records.TABLE_TOOLBAR_STATES,
    ),
    _part("tip", "The tip a chart's point shows when pointed at.", purpose=Purpose.FIGURES),
    _part(
        "toggle_set",
        "A set of toggles that filter what a view shows.",
        purpose=Purpose.RECORDS,
        rules="""
        A set of on-or-off choices is this part, never a wall of chips. It is named (`name=`) when Filter
        sends it, and unnamed when the page's script narrows what it already holds.
        """,
        example=forms.TOGGLE_SET,
    ),
    TOPOLOGY_MAP,
    _part(
        "visit_refresh",
        "Whether what a page shows is fresh, and the control that reads it again.",
        purpose=Purpose.FRAME,
        draws=(ASK,),
        rules="""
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
        """,
        states=pages.VISIT_REFRESH_STATES,
    ),
    METER,
)
