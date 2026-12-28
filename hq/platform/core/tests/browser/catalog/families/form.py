"""The catalog's forms: a form page, its lookups, filter bars, choices and drop zones."""

from typing import Any

from django import forms

from hq.platform.application.page_body import Form
from hq.platform.core.part_examples.forms import TOGGLES, ExampleChoices, ExampleFiles, ExampleForm
from hq.platform.core.template_parts import Example
from hq.platform.core.tests.browser.selectors import SELECTORS

# Each form not drawn as one question, or drawn otherwise than its width
# calls for: its button on the control's line in a form of 30rem or more
# inside its padding, under the control in one narrower (forms.css).
_ONE_QUESTION = """({forms, question, control: controls, button: buttons}) => [...document.querySelectorAll(forms)].filter((form) => {
  if (!form.matches(question)) return true;
  const control = form.querySelector(controls).getBoundingClientRect();
  const button = form.querySelector(buttons).getBoundingClientRect();
  const style = getComputedStyle(form);
  const width = form.clientWidth - parseFloat(style.paddingLeft) - parseFloat(style.paddingRight);
  const roomy = width >= 30 * parseFloat(getComputedStyle(document.documentElement).fontSize);
  return roomy ? !(button.top < control.bottom && button.bottom > control.top) : button.top < control.bottom;
}).map((form) => form.outerHTML.slice(0, 120))"""


_QUESTION_PARTS = {
    "forms": "main form",
    "question": SELECTORS["one_question"],
    "control": SELECTORS["question_control"],
    "button": SELECTORS["question_button"],
}


class _ExampleRange(forms.Form):
    """A form of pairs (``starts_pair``): each range's start and end on a row
    of their own, whatever columns the form has, and a field after them."""

    starts_on = forms.DateField(label="Example start", widget=forms.DateInput(attrs={"type": "date"}))
    ends_on = forms.DateField(
        label="Example end", required=False, widget=forms.DateInput(attrs={"type": "date"}), help_text="An example end."
    )
    starts_at = forms.TimeField(label="Example from", required=False, widget=forms.TimeInput(attrs={"type": "time"}))
    ends_at = forms.TimeField(label="Example to", required=False, widget=forms.TimeInput(attrs={"type": "time"}))
    place = forms.CharField(label="Example place", required=False)

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        # An option field.html reads, which Django's Field does not declare.
        fields: dict[str, Any] = dict(self.fields)
        for name in ("starts_on", "starts_at"):
            fields[name].starts_pair = True


class _ExampleBoxes(forms.Form):
    """Every way a form draws a box beside words: a choice of several, one in
    named groups, one alone with words that wrap, and one that confirms."""

    machines = forms.MultipleChoiceField(
        label="Example machines",
        widget=forms.CheckboxSelectMultiple,
        choices=(
            ("one", "example-one"),
            ("two", "An example machine whose name is long enough to wrap beside its box on a phone"),
        ),
    )
    days = forms.MultipleChoiceField(
        label="Example days",
        widget=forms.CheckboxSelectMultiple,
        choices=(("Week", (("mon", "Monday"), ("tue", "Tuesday"))), ("Weekend", (("sat", "Saturday"),))),
    )
    preview = forms.BooleanField(label="Example preview", required=False, help_text="An example of what it does.")
    confirm = forms.BooleanField(label="An example of what a person says they understand before it runs.")

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        # An option field.html reads, which Django's Field does not declare.
        confirm: Any = self.fields["confirm"]
        confirm.confirms = True


class _NoFields(forms.Form):
    """A command that takes nothing."""


class _ExampleLookup(forms.Form):
    name = forms.CharField(label="Example hostname", required=False)


class _ExampleNaming(forms.Form):
    name = forms.CharField(
        label="Example group", help_text="An example of what a group is named for, long enough to wrap on a phone."
    )


ENTRIES = {
    # A page that is one form, with fields and what saving does, and one with
    # no fields, which is its closing row alone; a form that asks
    # (partials/_form.html method="get"), one question on its button's line,
    # once more with its help and an error under them; a new option of either
    # comes with an entry here.
    "form/page": Example(
        "{% page_sections sections %}",
        lambda: {
            "sections": (
                Form(
                    ExampleForm(),
                    "Add example",
                    cancel="#",
                    note="An example note on what saving does, long enough to wrap on a phone.",
                ),
            )
        },
    ),
    "form/page-fieldless": Example(
        "{% page_sections sections %}", lambda: {"sections": (Form(_NoFields(), "Run example", cancel="#"),)}
    ),
    "form/page-pairs": Example(
        "{% page_sections sections %}", lambda: {"sections": (Form(_ExampleRange(), "Add example", cancel="#"),)}
    ),
    "form/boxes": Example(
        "{% page_sections sections %}",
        lambda: {"sections": (Form(_ExampleBoxes(initial={"machines": ["two"]}), "Run example", cancel="#"),)},
    ),
    # A form whose answers each say what choosing them does (`ChoiceCards`), one
    # card a choice, and a number with its unit after the box
    # (`SuffixedInput`), sent with the number past its limit.
    "form/choice-cards": Example(
        '{% section "Example policy" %}{% include "partials/_form.html" with form=form verb="Save example" '
        "only %}{% endsection %}",
        {"form": ExampleChoices(data={"answer": "refuse", "share": "150"})},
    ),
    "form/lookup": Example(
        '{% section "Example lookup" %}{% include "partials/_form.html" with method="get" form=form verb="Look up" '
        "only %}{% endsection %}",
        {"form": _ExampleLookup()},
        premise=(_ONE_QUESTION, _QUESTION_PARTS),
    ),
    "form/lookup-help": Example(
        '{% section "Example group" %}{% include "partials/_form.html" with form=form verb="Add example group" '
        "only %}{% endsection %}",
        {"form": _ExampleNaming(data={})},
        premise=(_ONE_QUESTION, _QUESTION_PARTS),
    ),
    # The filter bar ({% filter_bar %}) narrowed, with its way back, its
    # count and a fact about what shows; holding a part back, with the one
    # link that shows it, its choices folded under the id it is given; with one choice and nothing narrowed; and with
    # labeled choices asking another page, its verb its own.
    "form/filter-bar": Example(
        '{% filter_bar search="Filter example records" query="example" keep=kept autofocus=True filtered=True '
        'clear="#" shown=3 total=12 %}'
        "{% choices %}"
        '{% select "state" states chosen="on" label="Example state" every="example state" %}'
        '{% select "kind" kinds label="Example kind" every="example kind" %}'
        "{% summary %}1 needs a look.{% endfilter_bar %}",
        {
            "states": (("on", "Online"), ("off", "Offline")),
            "kinds": (("host", "Example host"),),
            "kept": {"about": "example.host"},
        },
    ),
    "form/filter-bar-more": Example(
        '{% filter_bar search="Find an example" id="example-more" shown=93 total=170 more="#" %}{% choices %}'
        '{% select "view" views label="Example view" %}{% endfilter_bar %}',
        {
            "views": (("", "Example main view"), ("everything", "Everything")),
        },
    ),
    # A bar with no search, narrowed by one choice, its way back beside the
    # button that sends it: a phone's bar holds the choice whole, and the
    # choice and the two buttons too wide for one line part only between
    # them.
    "form/filter-bar-chosen": Example(
        '{% filter_bar filtered=True clear="#" shown=1 total=9 %}'
        '{% select "rule" rules chosen="missing" label="Example rule" every="example rule" %}{% endfilter_bar %}',
        {"rules": (("missing", "Example token missing scopes"), ("expiring", "Example token expiring"))},
    ),
    "form/filter-bar-one": Example(
        '{% filter_bar %}{% select "year" years chosen=2026 label="Example year" submit_on_change=True %}'
        "{% endfilter_bar %}",
        {"years": (2026, 2025)},
    ),
    "form/filter-bar-labeled": Example(
        '{% filter_bar verb="Check" action="#" css="example" data_example="example" %}'
        '{% control_label "From" control="example-from" %}'
        '{% select "from" from_hosts id="example-from" %}'
        '{% control_label "To" control="example-to" %}'
        '{% select "to" to_hosts id="example-to" %}'
        "{% endfilter_bar %}",
        {"from_hosts": ("example-host-01",), "to_hosts": ("example-host-02",)},
    ),
    # A set of toggles in a filter bar, some on and some off, enough of them
    # to wrap in a narrow bar, and a control a script shows only once it has
    # something to act on.
    "form/filter-bar-toggles": Example(
        '{% filter_bar search="Find an example" shown=12 total=12 %}{% choices %}'
        '{% include "partials/_toggle_set.html" with legend="Example kinds" set="kind" name="kind" toggles=toggles only %}'
        '<button class="btn ghost compact" type="button" hidden>Example clear</button>'
        "{% endfilter_bar %}",
        {"toggles": TOGGLES},
    ),
    # A list's table toolbar with several toggles and a sort, as a list page
    # draws it: its controls wrap in a narrow bar, and the button that sends
    # them stays beside the last of them.
    "form/filter-bar-sorted": Example(
        '{% include "partials/_table_toolbar.html" %}',
        {
            "table": {
                "query": "",
                "search_placeholder": "Search example projects",
                "filters": (),
                "toggles": tuple(
                    {"name": f"example_{number}", "label": f"Example toggle {number}", "selected": number == 1}
                    for number in range(1, 5)
                ),
                "sorts": ({"value": "name", "label": "Name"}, {"value": "updated", "label": "Last updated"}),
                "sort_choices": (("name", "Name"), ("updated", "Last updated")),
                "selected_sort": "name",
                "active_count": 0,
            }
        },
    ),
    # A file field that takes a drop: as it is first drawn, and sent with
    # nothing in it.
    "form/dropzone": Example(
        '{% section "Example import" %}{{ form.exports.as_field_group }}{% endsection %}',
        {"form": ExampleFiles()},
    ),
    "form/dropzone-errors": Example(
        '{% section "Example import 2" %}{{ form.exports.as_field_group }}{% endsection %}',
        {"form": ExampleFiles(data={})},
    ),
}
