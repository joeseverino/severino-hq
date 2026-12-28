"""The form parts' examples: a field of each kind, a form, its errors and its actions."""

from dataclasses import dataclass
from typing import NoReturn, override

from django import forms

from hq.platform.application.forms import (
    OTHER,
    ChoiceCards,
    FileField,
    MultipleFileField,
    OpenChoiceField,
    SuffixedInput,
)
from hq.platform.core.template_parts import Example


class ExampleForm(forms.Form):
    name = forms.CharField(label="Example name", help_text="An example of what the name is for.")
    notes = forms.CharField(label="Example notes", required=False, widget=forms.Textarea)


_EXAMPLE_ANSWERS = (
    ("refuse", "Refuse it", "Every example nobody listed is refused, which is what the example policy needs to work."),
    ("mark", "Mark it as suspicious", "Receivers usually accept it and flag it."),
    ("allow", "Allow it", "Every example passes."),
)


class ExampleChoices(forms.Form):
    answer = forms.ChoiceField(
        label="Every other example",
        choices=[(value, label) for value, label, _ in _EXAMPLE_ANSWERS],
        widget=ChoiceCards(described={value: what for value, _, what in _EXAMPLE_ANSWERS}),
        help_text="What happens to an example the list above leaves out.",
    )
    share = forms.IntegerField(
        label="Apply it to", min_value=0, max_value=100, widget=SuffixedInput(suffix="%"), help_text="Of every example."
    )


class ExampleOpen(forms.Form):
    """A choice of what is known, or an answer of the person's own."""

    place = OpenChoiceField(
        label="Example place", choices=[("192.0.2.10", "example-01 at 192.0.2.10"), (OTHER, "Another address")]
    )


class ExampleFiles(forms.Form):
    exports = MultipleFileField(
        label="Example exports", help_text="An example of the files it takes.", max_bytes=32 * 1024 * 1024, max_files=8
    )


@dataclass(frozen=True)
class _StoredFile:
    """A file a record already holds, as a model's file field hands it to its form."""

    name: str
    url: str


class ExampleStored(forms.Form):
    """A record's file, held already: one it may let go of, and one it must keep."""

    may_clear = FileField(label="Example receipt", max_bytes=1024 * 1024, required=False)
    kept = FileField(label="Example receipt", max_bytes=1024 * 1024)

    def __init__(self) -> None:
        stored = _StoredFile("example-receipt.pdf", "#example-receipt")
        super().__init__(initial={"may_clear": stored, "kept": stored})


class _ExampleWhole(forms.Form):
    """A form refused as a whole, its error above its fields."""

    name = forms.CharField(label="Example name", required=False)

    @override
    def clean(self) -> NoReturn:
        raise forms.ValidationError("An example of what was wrong with the form as a whole.")


class _ExampleHidden(forms.Form):
    """A form refused for a field it does not show."""

    name = forms.CharField(label="Example name", required=False)
    kept = forms.CharField(label="Example kept", widget=forms.HiddenInput())


# A set of toggles, some on and some off, enough of them to wrap in a narrow bar.
TOGGLES = [
    {"value": f"example-{number}", "label": f"Example kind {number}", "checked": number % 3 != 0}
    for number in range(1, 7)
]

FIELD = Example("{{ field.as_field_group }}", context=lambda: {"field": ExampleForm()["name"]})
CHOICE_CARDS = Example("{{ field.as_field_group }}", context=lambda: {"field": ExampleChoices()["answer"]})
SUFFIXED = Example("{{ field.as_field_group }}", context=lambda: {"field": ExampleChoices()["share"]})
OPEN_SELECT = Example("{{ field.as_field_group }}", context=lambda: {"field": ExampleOpen()["place"]})
OPEN_SELECT_STATES = {
    # The person's own answer, in the box its option opens.
    "other": Example(
        "{{ field.as_field_group }}", context=lambda: {"field": ExampleOpen(initial={"place": "192.0.2.99"})["place"]}
    ),
}
DROPZONE = Example(context=lambda: {"field": ExampleFiles()["exports"]})
_STORED = "{{{{ form.{field}.as_field_group }}}}"
DROPZONE_STATES = {
    # A file it holds, which the form may clear: the file's link and the box
    # that clears it each take their own press, the rest of the zone the picker's.
    "stored": Example(_STORED.format(field="may_clear"), lambda: {"form": ExampleStored()}),
    # A file it holds and must keep: its link alone, with no box to clear it.
    "stored-required": Example(_STORED.format(field="kept"), lambda: {"form": ExampleStored()}),
}
ROW_FIELD = Example(context=lambda: {"field": ExampleForm()["name"]})
FORM = Example(context=lambda: {"form": ExampleForm(), "verb": "Save example", "cancel_url": "#"})
FORM_ACTIONS = Example(context={"verb": "Save example", "cancel_url": "#", "note": "Saving changes the example."})
# Answered in place: its Cancel answered there, and the line its refusal is said on.
FORM_ACTIONS_IN_PLACE = Example(
    '{% include "partials/_form_actions.html" with verb="Save example" cancel_url="#" in_place=True only %}'
)
# Pinned once its form has changed (``bar``): quiet while nothing is, primary once something is.
FORM_ACTIONS_BAR = Example(
    '<form>{% include "partials/_form_actions.html" with verb="Save example" bar=True only %}</form>'
)
FORM_ACTIONS_BAR_CHANGED = Example(
    '<form data-changed>{% include "partials/_form_actions.html" with verb="Save example" bar=True only %}</form>'
)
FILTER_BAR = Example(
    '{% filter_bar search="Filter by name" query=q filtered=narrowed clear=every_url %}'
    '{% choices %}{% select "kind" kinds label="Kind" every="kind" %}{% endfilter_bar %}',
    context={"kinds": (("host", "Example host"),), "every_url": "#"},
)
FORM_ERRORS = Example(context=lambda: {"form": _ExampleWhole(data={})})
FORM_ERRORS_STATES = {
    "hidden": Example('{% include "partials/_form_errors.html" %}', lambda: {"form": _ExampleHidden(data={})})
}
TOGGLE_SET = Example(context={"legend": "Example kinds", "set": "kind", "name": "kind", "toggles": TOGGLES})
