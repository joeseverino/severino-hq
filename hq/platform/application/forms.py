"""Form pieces every HQ surface can reuse.

These live in the host because what they solve is a property of the browser and
of Django, not of any one domain. A surface that accepts several files at once
should not have to rediscover that ``FileField`` binds exactly one upload.
"""

import base64
from collections.abc import Callable, Mapping
from typing import Any, NotRequired, TypedDict, override

from django import forms
from django.utils.datastructures import MultiValueDict

lazy from hq.platform.application.printable import format_html, format_html_join

from .labels import human_bytes, lower_first
from .record_errors import Sentence, worded
from .ui import button_classes, counted


class FieldWords(TypedDict):
    """What a field built from a declaration is told of itself, whichever kind it is."""

    label: str
    help_text: str
    required: NotRequired[bool]


class MultipleFileInput(forms.FileInput):
    """A file input that reports every selected file.

    Django gates multiple selection behind this flag rather than the ``multiple``
    attribute, because a widget that renders ``multiple`` while reading a single
    file is worse than one that refuses: it silently drops uploads. Setting the
    flag makes the widget read ``files.getlist`` and add the attribute itself.
    """

    allow_multiple_selected = True


def larger_than(limit: int) -> Sentence:
    """What is said after a file's name when it is over ``limit`` bytes, by the
    page before it sends one and by the field when one arrives."""

    return worded(f"is larger than {human_bytes(limit)}.")


def at_most(count: int) -> str:
    """What is said of a choice of more files than ``count``."""

    return f"Choose at most {counted(count, 'file')}."


class FileField(forms.FileField):  # noqa: TID251 - the one field every form takes a file by
    """A file a person picks, and the largest it takes (``max_bytes``).

    The limit is the form's one declaration of its largest upload. Its input
    carries it, so the page refuses a larger file before sending it (app.js),
    and the field refuses one sent anyway.
    """

    def __init__(self, *, max_bytes: int, **kwargs: Any) -> None:
        self.max_bytes = max_bytes
        super().__init__(**kwargs)

    @override
    def widget_attrs(self, widget: forms.Widget) -> dict[str, Any]:
        return {
            **super().widget_attrs(widget),
            "data-max-bytes": str(self.max_bytes),
            "data-too-large": larger_than(self.max_bytes),
        }

    @override
    def clean(self, data: Any, initial: Any = None) -> Any:
        upload = super().clean(data, initial)
        if upload and upload is not initial and (upload.size or 0) > self.max_bytes:
            raise forms.ValidationError(f"{upload.name} {larger_than(self.max_bytes)}", code="too_large")
        return upload


class MultipleFileField(FileField):
    """A ``FileField`` that validates every selected file, not just one, and
    takes at most ``max_files`` of them.

    ``FileField.clean`` keeps one file of a multiple input and drops the rest
    with no error. This runs the field's own validation over each upload, so
    the caller gets every file or the first failure.
    """

    widget = MultipleFileInput

    def __init__(self, *, max_bytes: int, max_files: int, **kwargs: Any) -> None:
        self.max_files = max_files
        super().__init__(max_bytes=max_bytes, **kwargs)

    @override
    def widget_attrs(self, widget: forms.Widget) -> dict[str, Any]:
        return {
            **super().widget_attrs(widget),
            "data-max-files": str(self.max_files),
            "data-too-many": at_most(self.max_files),
        }

    @override
    def clean(self, data: Any, initial: Any = None) -> list[Any]:
        # Bound before the comprehension: a zero-argument ``super()`` inside one
        # resolves against the comprehension's own scope, not this method's.
        clean_one = super().clean
        if isinstance(data, (list, tuple)):
            uploads = [item for item in data if item not in self.empty_values]
        else:
            uploads = [] if data in self.empty_values else [data]
        if not uploads:
            # Delegate the empty case so a required field raises the same message
            # every other field on the form would.
            clean_one(None, initial)
            return []
        if len(uploads) > self.max_files:
            raise forms.ValidationError(at_most(self.max_files), code="too_many")
        return [clean_one(item, initial) for item in uploads]


class ChoiceCards(forms.RadioSelect):
    """One answer of a few, each a card that says what choosing it does
    (its widget's Part in ``included_parts``).

    ``described`` maps each value to its consequence, which the card's radio
    names as its description, so the answer's name stays its few words.
    """

    template_name = "django/forms/widgets/choice_cards.html"

    def __init__(self, *args, described: dict[str, str], **kwargs):
        super().__init__(*args, **kwargs)
        self.described = described

    @override
    def create_option(self, name, value, label, selected, index, subindex=None, attrs=None):
        option = super().create_option(name, value, label, selected, index, subindex, attrs)
        option["description"] = self.described.get(str(value), "")
        if option["description"] and (own := option["attrs"].get("id")):
            named = option["attrs"].get("aria-describedby", "")
            option["attrs"]["aria-describedby"] = f"{own}_what {named}".strip()
        return option


class SuffixedInput(forms.TextInput):
    """A line of words with its unit after it (a percent sign), drawn beside
    the box and never typed into it."""

    template_name = "django/forms/widgets/suffixed.html"

    def __init__(self, *args, suffix: str, **kwargs):
        super().__init__(*args, **kwargs)
        self.suffix = suffix

    @override
    def get_context(self, name, value, attrs):
        context = super().get_context(name, value, attrs)
        context["widget"]["suffix"] = self.suffix
        return context


# The option that says the answer is none of those offered, whose label names the box it opens.
OTHER = "other"


class OpenSelect(forms.Select):
    """A list whose last option (``OTHER``) opens a box for an answer of the
    person's own, which is read as the field's value (its Part in ``included_parts``)."""

    template_name = "django/forms/widgets/open_select.html"

    @override
    def get_context(self, name, value, attrs):
        named = {str(each["value"]): each["label"] for _, group, _ in self.optgroups(name, []) for each in group}
        own = "" if value is None or str(value) in named else str(value)
        context = super().get_context(name, OTHER if own else value, attrs)
        context["widget"]["other"] = {"name": f"{name}_{OTHER}", "value": own, "label": named[OTHER]}
        return context

    @override
    def value_from_datadict(self, data, files, name):
        chosen = super().value_from_datadict(data, files, name)
        return (data.get(f"{name}_{OTHER}") or "").strip() if chosen == OTHER else chosen


class OpenChoiceField(forms.TypedChoiceField):
    """A choice of what is offered, or a value of the person's own."""

    widget = OpenSelect

    @override
    def valid_value(self, value):
        return True


class ListWidget(forms.Widget):
    """One input per item, with a row to add and a control to remove.

    In a textarea nothing says where one item ends, and editing the middle of
    eight lines is text editing rather than a choice. Rows post under one name
    and are read back with `getlist`, so the field receives a list and no parsing
    rule lives in two places. Without scripting, rows still edit and the spare
    row still adds; only adding and removing more needs JavaScript.
    """

    # Read by a form that refuses a field posted twice: this one posts a row each.
    allow_multiple_selected = True

    # ``{value: note}`` for values HQ can see for itself. A machine's addresses
    # are the case this exists for: half of them are the only record there is
    # (nothing reports a printer's address) and half repeat a reading from the
    # tailnet. Presented identically, the field invites somebody to correct HQ
    # about something HQ is watching, and gives no way to tell which is which.
    notes: Mapping[str, str] = frozendict()

    # Each row is named by the label's own id (``render``), so the label points at no one input.
    @override
    def id_for_label(self, id_):
        return ""

    @override
    def value_from_datadict(self, data, files, name):
        if isinstance(data, MultiValueDict):
            return [item for item in data.getlist(name) if str(item).strip()]
        return data.get(name)

    @override
    def format_value(self, value):
        if isinstance(value, (list, tuple)):
            return [str(item) for item in value if str(item).strip()]
        if value in (None, ""):
            return []
        return [line.strip() for line in str(value).splitlines() if line.strip()]

    def _row(self, name: str, item: str, named: str):
        """One value, editable unless HQ is the one that found it.

        A value carrying a note is one a sweep reports, a fact HQ holds whether
        or not this field does, so it cannot be removed here. It posts as a
        hidden input, so a save keeps what it did not ask about.
        """

        note = self.notes.get(item, "")
        if note:
            return format_html(
                '<div class="name-list-row name-list-row-observed">'
                '<input type="hidden" name="{}" value="{}">'
                '<span class="name-list-observed">{}</span>'
                '<span class="name-list-note">{}</span>'
                "</div>",
                name,
                item,
                item,
                note,
            )
        return format_html(
            '<div class="name-list-row">'
            '<input type="text" name="{}" value="{}" spellcheck="false"'
            ' autocapitalize="off" autocorrect="off"{}>'
            '<button type="button" class="{}" data-name-list-remove'
            ' aria-label="Remove {}">Remove</button>'
            "</div>",
            name,
            item,
            named,
            button_classes("ghost"),
            item,
        )

    @override
    def render(self, name, value, attrs=None, renderer=None):
        # What HQ found first, what only this field records underneath it. The
        # observed one is the address the machine actually answers at on the
        # network everything reaches it over; the typed ones are the exceptions
        # nothing reports. Sorted so read-only rows never sit between inputs
        # and the blank row for adding one stays with the rest.
        values = sorted(self.format_value(value), key=lambda item: item not in self.notes)
        # Each row is named by the field's label (templates/django/forms/field.html
        # gives it the id) and described by what the field describes itself with.
        own = (attrs or {}).get("id")
        named = format_html(
            "{}{}",
            format_html(' aria-labelledby="{}_label"', own) if own else "",
            format_html(' aria-describedby="{}"', attrs["aria-describedby"])
            if attrs and attrs.get("aria-describedby")
            else "",
        )
        rows = format_html_join("", "{}", ((self._row(name, item, named),) for item in values))
        # Always one empty row, so adding an item needs no script and no
        # thinking about where the cursor goes.
        blank = format_html(
            '<div class="name-list-row">'
            '<input type="text" name="{}" value="" spellcheck="false"'
            ' autocapitalize="off" autocorrect="off"{}>'
            "</div>",
            name,
            named,
        )
        # A row added by the script takes its Remove button from the template,
        # so the button primitive's markup is drawn here alone.
        return _drawn_list(rows, blank)


def _drawn_list(rows: Any, blank: Any) -> Any:
    """A list field's ``rows`` and its spare one, with the controls app.js adds and removes them by."""

    return format_html(
        '<div class="name-list" data-name-list>{}{}'
        '<button type="button" class="{} name-list-add" data-name-list-add>'
        "Add another</button>"
        "<template data-name-list-remover>{}</template></div>",
        rows,
        blank,
        button_classes(),
        _remover(),
    )


def _remover() -> Any:
    return format_html(
        '<button type="button" class="{}" data-name-list-remove>Remove</button>', button_classes("ghost")
    )


class RowsWidget(ListWidget):
    """A row of labeled controls per item (``RowsField``). Each posts under
    the field's one name, so a row is read back as its next few values."""

    def __init__(self, parts: tuple[forms.Field, ...]) -> None:
        super().__init__()
        self.parts = parts

    @override
    def value_from_datadict(self, data, files, name):
        if not isinstance(data, MultiValueDict):
            return data.get(name)
        sent, wide = data.getlist(name), len(self.parts)
        spare = [_written(part.initial) for part in self.parts]
        rows = (sent[at : at + wide] for at in range(0, len(sent), wide))
        return [row for row in rows if row != spare]

    @override
    def format_value(self, value):
        return value

    @override
    def render(self, name, value, attrs=None, renderer=None):
        said = {key: each for key, each in (attrs or {}).items() if key == "aria-describedby"}

        def row(values, *, held):
            cells = format_html_join(
                "",
                '<label class="name-list-cell"><span>{}</span>{}</label>',
                (
                    (
                        part.label,
                        part.widget.render(
                            name, each, {**said, **({"required": True} if held and part.required else {})}
                        ),
                    )
                    for part, each in zip(self.parts, values, strict=False)
                ),
            )
            # Beside rows already held, the spare one waits for "Add another" where a script runs.
            spare = " is-spare" if value and not held else ""
            remover = _remover() if held else ""
            return format_html('<div class="name-list-row has-parts{}">{}{}</div>', spare, cells, remover)

        return _drawn_list(
            format_html_join("", "{}", ((row(values, held=True),) for values in value or ())),
            row([_written(part.initial) for part in self.parts], held=False),
        )


def _written(value: Any) -> Any:
    """A part's value as its control holds it."""

    if isinstance(value, bool):
        return "true" if value else "false"
    return ", ".join(map(str, value)) if isinstance(value, (list, tuple)) else "" if value is None else value


# How a typed row is read as its item, and what a row that is not one is told.
_ITEMS: dict[str, tuple[Callable[[str], float], str]] = {
    "integer": (int, "Enter a whole number in each row."),
    "number": (float, "Enter a number in each row."),
    "boolean": (lambda item: {"true": True, "false": False}[item.casefold()], "Enter true or false in each row."),
}


class ListField(forms.Field):
    """A list of JSON primitives of one type, an item to a row."""

    widget: forms.Widget | type[forms.Widget] = ListWidget

    def __init__(self, *args: Any, item_type: str = "string", **kwargs: Any) -> None:
        self.item_type = item_type
        super().__init__(*args, **kwargs)

    @override
    def to_python(self, value: Any) -> list[Any]:
        if isinstance(value, (list, tuple)):
            items = [str(item).strip() for item in value]
        else:
            # Commas as well as newlines: a value written as text is usually
            # arriving from somewhere that comma-separates it, and silently
            # keeping "a.example.com, b.example.com" as one item would be a
            # bad surprise.
            items = (value or "").replace(",", "\n").splitlines()
        items = [item.strip() for item in items if item.strip()]
        if self.item_type not in _ITEMS:
            return items
        read, refusal = _ITEMS[self.item_type]
        try:
            return [read(item) for item in items]
        except (KeyError, ValueError) as exc:
            raise forms.ValidationError(refusal) from exc

    @override
    def validate(self, value: list[Any]) -> None:
        if self.required and not value:
            raise forms.ValidationError(self.error_messages["required"], code="required")


class RowsField(forms.Field):
    """Records of the same few values, or a mapping, an item to a row.

    ``parts`` is each value's control by its name. In a mapping (``KEY``
    among them) that one holds the item's key, and ``WHOLE`` a value that is
    no record. JSON sent whole is taken as it is.
    """

    KEY, WHOLE = "__key", "__whole"

    def __init__(self, parts: Mapping[str, forms.Field], **kwargs: Any) -> None:
        self.parts = parts
        super().__init__(widget=RowsWidget(tuple(parts.values())), **kwargs)

    @override
    def prepare_value(self, value: Any) -> Any:
        if isinstance(value, Mapping):
            value = [
                {self.KEY: key, **(held if isinstance(held, Mapping) else {self.WHOLE: held})}
                for key, held in value.items()
            ]
        return [
            [_written(item.get(name, part.initial)) for name, part in self.parts.items()]
            if isinstance(item, Mapping)
            else item
            for item in value or ()
        ]

    @override
    def to_python(self, value: Any) -> Any:
        if isinstance(value, Mapping):
            return value
        items = [dict(item) if isinstance(item, Mapping) else self._read(item) for item in value or ()]
        if self.KEY not in self.parts:
            return items
        found = {item.pop(self.KEY): item.get(self.WHOLE, item) for item in items}
        if len(found) < len(items):
            raise forms.ValidationError(f"Give each {lower_first(str(self.parts[self.KEY].label))} once.")
        return found

    def _read(self, row: list[str]) -> dict[str, Any]:
        read = {}
        for at, (name, part) in enumerate(self.parts.items()):
            text = row[at] if at < len(row) else ""
            if part.required and not str(text).strip():
                raise forms.ValidationError(f"Enter the {lower_first(str(part.label))} in each row.")
            read[name] = part.clean(text)
        return read


class ReadAt(forms.CharField):
    """When the record a form edits was read, never typed: sent back as the
    call's ``expected_updated_at``, so a save over a change made since is refused."""

    def __init__(self) -> None:
        super().__init__(required=False, widget=forms.HiddenInput())


def mark(
    field: forms.Field,
    *,
    wide: bool = False,
    starts_pair: bool = False,
    confirms: bool = False,
    change_effect: str = "",
    previews: tuple[str, str] | tuple[()] = (),
    when: str = "",
) -> None:
    """What templates/django/forms/field.html draws a field with beyond Django's own: a whole row,
    a range's start, the callout confirming the submission, what changing it does, for the box
    that makes the submission a preview, what the button says without it and with it, or the
    other field's value it is shown ``when`` ("repeat", any; "repeat=weekly"), each named in forms.css."""

    marks = {
        "wide": wide,
        "starts_pair": starts_pair,
        "confirms": confirms,
        "change_effect": change_effect,
        "previews": previews,
        "when": when,
    }
    vars(field).update({name: value for name, value in marks.items() if value})


def file_as_sent(upload: Any) -> dict[str, str]:
    """An uploaded file as a command takes one in JSON: its name, its media
    type, and its bytes base64-encoded (``command_fields.Upload``)."""

    upload.seek(0)
    return {
        "name": upload.name or "",
        "content_type": upload.content_type or "",
        "content": base64.b64encode(upload.read()).decode("ascii"),
    }


class UploadField(FileField):
    """A file a person picks, for a command field that takes a file as JSON.

    A form opened on a record holding a file names it as its initial, which
    the control shows and links (its ``url``), and which keeps the field
    filled: none is sent unless another is picked.
    """

    @override
    def clean(self, data: Any, initial: Any = None) -> dict[str, str] | None:
        upload = super().clean(data, initial)
        return file_as_sent(upload) if upload and upload is not initial else None
