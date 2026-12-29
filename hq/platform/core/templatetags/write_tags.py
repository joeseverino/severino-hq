"""The tags a write form is drawn through: ``write_token``, ``row_editor``,
``own_ids`` and ``asks_one_question`` (each Part's rules).

``{% write_token %}`` replaces ``{% csrf_token %}``, adding a retry key fresh
for this drawing of the form, so the form sent twice acts once.
"""

import copy
from typing import Annotated, Any

from django import template
from django.forms import BaseForm
from django.forms.widgets import Input, Select
from django.middleware.csrf import get_token
from django.template import Context
from django.utils.safestring import SafeString
from django.utils.text import slugify

from hq.platform.application.describe import Describe
from hq.platform.application.printable import format_html
from hq.platform.application.url_query import with_query
from hq.platform.core.part_examples import tags
from hq.platform.core.template_parts import Part, Purpose, answers, slotted
from hq.platform.core.templatetags.part_tags import drawn_ids
from hq.platform.core.templatetags.value_tags import _request
lazy from hq.platform.application.web_writes import DRAWN_FIELD, RETRY_KEY_FIELD, drawn_holding, new_key

register = template.Library()

# The query parameter that names the row whose editor is open.
ROW_EDIT = "edit"


def write_token(context: Context, form: BaseForm | None = None) -> SafeString:
    """The CSRF token and the retry key: a new one, or ``form``'s own ``retry_key`` where it sends a kept press on."""

    return format_html(
        '<input type="hidden" name="csrfmiddlewaretoken" value="{}"><input type="hidden" name="{}" value="{}">',
        csrf_token(context),
        RETRY_KEY_FIELD,
        getattr(form, "retry_key", "") or new_key(),
    )


def csrf_token(context: Context) -> str:
    """The CSRF token of the request a form is drawn for, read from the request
    itself, which an ``{% include ... only %}`` keeps where it drops the
    context's variables. A form drawn for no request could never be sent, so it
    is never drawn."""

    request = _request(context)
    if request is None:
        raise template.TemplateSyntaxError("A form that writes is drawn for a request, which this context has none of.")
    return get_token(request)


@register.filter
def says_drawn(form: BaseForm | None) -> SafeString | str:
    """What a form sends back of how it was drawn, so a field left blank clears only a value its reader saw."""

    held = drawn_holding(form) if form else ()
    return format_html('<input type="hidden" name="{}" value="{}">', DRAWN_FIELD, " ".join(held)) if held else ""


# A control that takes a line of words or one choice; a box to tick, a set of
# options, a file or anything drawn as several controls takes a form's row.
_NOT_ONE_LINE = frozenset({"checkbox", "file", "hidden"})


@register.filter
def asks_one_question(form: BaseForm | None) -> bool:
    """One visible field, and that field one line: a text, number or date
    input, or a single choice."""

    fields = form.visible_fields() if form else []
    if len(fields) != 1:
        return False
    widget = fields[0].field.widget
    if isinstance(widget, Select):
        return not widget.allow_multiple_selected
    return isinstance(widget, Input) and widget.input_type not in _NOT_ONE_LINE


def _with_ids[F: BaseForm](form: F, auto_id: str) -> F:
    """``form`` drawn with its ids written as ``auto_id`` says, its errors
    naming them too."""

    drawn = copy.copy(form)
    drawn.auto_id = auto_id
    # A copy shares the bound fields its form already drew, with their ids
    # and values; Django offers no public way to draw them afresh, and
    # django-stubs declares none of the form's state set here.
    private: Any = drawn
    private._bound_fields_cache = {}
    if form.is_bound:
        # Each field's errors carry the id they were found under, which
        # their list is drawn with and the control's aria-describedby names.
        private._errors = copy.copy(form.errors)
        for name in drawn.fields.keys() & private._errors.keys():
            private._errors[name] = private._errors[name].copy()
            private._errors[name].field_id = drawn[name].auto_id
    return drawn


@answers(register, takes_context=True)
def own_ids[F: BaseForm](context: Context, form: F | None) -> F | None:
    """``{% own_ids form as form %}``: ``form`` with ids no other part on this page drew: its own where they
    are free, else numbered past them (``id_ended_on-2``), so a label's
    ``for`` names its own control when a page draws two forms that share a
    field's name."""

    if not form or "%s" not in str(form.auto_id or ""):
        return form
    drawn = drawn_ids(context)
    auto_id, number = str(form.auto_id), 1
    while {auto_id % field.html_name for field in form} & drawn:
        number += 1
        auto_id = f"{form.auto_id}-{number}"
    drawn.update(auto_id % field.html_name for field in form)
    return form if number == 1 else _with_ids(form, auto_id)


def row_editor(
    context: Context,
    form: Annotated[Any, Describe("The one form the view declares for the table's editors.")],
    key: Annotated[Any, Describe("The row's key, which its ids and the address that opens it carry.")],
    *,
    label: Annotated[str, Describe("The words of the way in.")],
    action: Annotated[str, Describe("Where the editor posts.")],
    verb: Annotated[str, Describe("Its button's words.")],
    **initial: Annotated[Any, Describe("The row's values, each by its field's name.")],
) -> dict[str, Any]:
    """The way into a row's editor, and the editor itself where the page's address opens it (``?edit=<key>``).

    ``form`` is drawn for the open row alone, with its ``initial`` values
    unless bound; its ids carry the row's ``key``. ``label``, ``action`` and
    ``verb`` name the way in, where it posts, and its button.
    """

    unknown = sorted(set(initial) - set(form.fields))
    if unknown:
        raise template.TemplateSyntaxError(f"row_editor sets only the form's own fields, not {', '.join(unknown)}.")
    request = context["request"]
    slug = slugify(str(key))
    asked = request.GET.copy()
    is_open = asked.get(ROW_EDIT) == str(key)
    asked.pop(ROW_EDIT, None)
    close_url = with_query(request.path, asked)
    asked[ROW_EDIT] = str(key)
    drawn = None
    if is_open:
        drawn = _with_ids(form, f"row-{slug}-%s")
        drawn.initial = {**form.initial, **initial}
    return {
        "label": label,
        "slug": slug,
        "open": is_open,
        "open_url": with_query(request.path, asked, fragment=f"row-{slug}"),
        "close_url": close_url,
        "form": drawn,
        "action": action,
        "verb": verb,
    }


slotted(
    Part(
        purpose=Purpose.FORMS,
        name="write_token",
        about="What every write form carries in place of `{% csrf_token %}`, so the form sent twice acts once.",
        function=write_token,
        example='<form method="post">{% write_token %}...</form>',
    ),
    library=register,
)
slotted(
    Part(
        purpose=Purpose.RECORDS,
        name="row_editor",
        rules="""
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
        """,
        about="The way into a row's editor, and the editor itself under the row where the page's address opens it.",
        partial="partials/_row_editor.html",
        function=row_editor,
        example=tags.ROW_EDITOR,
        states=tags.ROW_EDITOR_STATES,
    ),
    library=register,
)
