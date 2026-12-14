"""The pages and answers FragmentBrowserTests walks: each probe a page of its
own, drawn with the parts and scripts HQ draws it with."""

import re
import threading
from datetime import UTC, datetime
from urllib.parse import parse_qsl

from django import forms
from django.template import RequestContext, Template
from django.template.loader import render_to_string
from django.test import RequestFactory

from hq.platform.application.asks import DONE, QUEUED, Ask, Standing
from hq.platform.application.pages import PageAction, PageVisit
from hq.platform.application.visit_refresh import FOLLOWS
from hq.platform.core import ahead
from hq.platform.core.models import UpstreamReading
from hq.platform.core.outside_requests import connections_of_its_own
from hq.platform.core.tests.browser.answers import sent
from hq.platform.core.tests.browser.serving import NONCE

# fragment.js and ask.js, each through the part that draws the frames it
# clones, as base.html loads them.
_FRAGMENT_JS = render_to_string("scripts/fragment.html", {"csp_nonce": NONCE})
_ASK_JS = render_to_string("scripts/ask.html", {"csp_nonce": NONCE})

# A live region that names its parts, a disclosure and a menu, a
# placeholder behind a closed disclosure, and one whose address answers a
# whole page. The page hears what commits from the change it was drawn after
# (``_STREAM``, filled in as it is answered).
_FRAGMENT_PROBE = f"""<!doctype html><html><head><title>Probe</title>
{_FRAGMENT_JS}
</head><body data-live="{{_STREAM}}"><main>
<section data-fragment="/probe-strip/" data-fragment-live="estate">
<details data-fragment-part="first"><summary>First</summary>as drawn</details>
<div data-fragment-part="second" data-menu><button popovertarget="second-panel">Second</button><div id="second-panel" popover>as drawn</div></div>
</section>
<details data-probe="fold"><summary>More</summary>
<div data-fragment="/probe-slot/" data-fragment-load data-fragment-failure="Could not be read.">waiting</div>
</details>
<div data-fragment="/probe-page/" data-fragment-load data-fragment-failure="Could not be read.">waiting</div>
</main></body></html>"""

_PROBE_STRIP = """<section data-fragment="/probe-strip/">
<details data-fragment-part="first"><summary>First</summary>as drawn</details>
<div data-fragment-part="second" data-menu><button popovertarget="second-panel">Second</button><div id="second-panel" popover>read again</div></div>
</section>"""

# A form answered in place whose submitting button shares a field's name,
# between that field and another.
_FORM_PROBE = f"""<!doctype html><html><head><title>Probe</title>
{_FRAGMENT_JS}
</head><body><main>
<form action="/probe-sent/" data-fragment-target="sent">
<input name="key" value="field">
<button name="key" value="button">Send</button>
<input name="note" value="last">
</form>
<div id="sent" data-fragment="/probe-sent/">waiting</div>
</main></body></html>"""

# One write form per kind of answer, each drawn with the tag every write form
# carries its retry key from, answered in place.
_KEYED_ANSWERS = ("ok", "refused", "broken", "lost")


def _keyed_probe():
    form = (
        '{% load write_tags %}<form method="post" action="/probe-keyed/{answer}/" data-fragment-target="sent">'
        '{% write_token %}<button data-probe="{answer}">Send</button></form>'
    )
    forms = "".join(
        Template(form.replace("{answer}", answer)).render(RequestContext(RequestFactory().get("/probe/"), {}))
        for answer in _KEYED_ANSWERS
    )
    return f"""<!doctype html><html><head><title>Probe</title>
{_FRAGMENT_JS}
</head><body><main>
{forms}
<div id="sent" data-fragment="/probe-sent/">waiting</div>
</main></body></html>"""


# A region that asks to add its answers to history, which nothing restores.
_PUSH_PROBE = f"""<!doctype html><html><head><title>Probe</title>
{_FRAGMENT_JS}
</head><body><main>
<div id="pushed" data-fragment data-fragment-links data-fragment-history="push">
<a data-probe="push" href="/probe-push/?turn=2">Next</a>
</div>
</main></body></html>"""


def _turns_page(turn, read):
    """A live board around a region its own links turn in place, beside a
    form the reader may be filling in, as HQ draws it after ``read``: each
    field holds that read's value."""

    fields = "".join(f'<input name="{name}" value="{read}">' for name in ("note", "other", "fresh"))
    return f"""<!doctype html><html><head><title>Probe</title>
{_FRAGMENT_JS}
</head><body data-live="/live/"><main>
<section id="board" data-fragment data-fragment-live="estate">
<p data-probe="read">{read}</p>
<div id="turns" data-fragment data-fragment-links data-fragment-history="replace">
<p data-probe="turn">Turn {turn}</p><a data-probe="next" href="/probe-turns/?turn={turn + 1}">Next</a>
</div>
<form method="post" action="/probe-note/">{fields}
<select name="kind"><option value="a" selected>A</option><option value="b">B</option></select></form>
</section>
</main></body></html>"""


# What the board shows: its read, its turn and its fields, the keyboard's
# place and selection in them, where the note stands and the page's scroll.
_BOARD = """() => {
  const field = (name) => document.querySelector(`[name="${name}"]`);
  const at = document.activeElement;
  return {
    read: document.querySelector('[data-probe=read]').textContent,
    turn: document.querySelector('[data-probe=turn]').textContent,
    address: location.search,
    values: ['note', 'other', 'fresh', 'kind'].map((name) => field(name).value),
    focus: at.name || null,
    selection: [at.selectionStart ?? null, at.selectionEnd ?? null],
    top: field('note').getBoundingClientRect().top,
    scroll: scrollY,
    busy: document.querySelectorAll('[aria-busy]').length,
  };
}"""


def _stored():
    """A reading stored and taken back, each committed, and the keeper's pass
    that finds them, from a thread of its own: Django refuses this one the
    database while Playwright's loop runs."""

    def store():
        with connections_of_its_own():
            keeper = ahead.Keeper()
            keeper.turn()
            UpstreamReading.objects.create(key="example.live", value={}, observed_at=datetime.now(UTC))
            UpstreamReading.objects.filter(key="example.live").delete()
            keeper.turn()

    writer = threading.Thread(target=store)
    writer.start()
    writer.join()


# The probes whose answer never changes, by their address.
_FIXED = {
    "/probe-slot/": "<p>read when opened</p>",
    "/probe-page/": _FRAGMENT_PROBE,
    "/probe-form/": _FORM_PROBE,
    "/probe-sent/": '<div id="sent" data-fragment="/probe-sent/">sent</div>',
    "/probe-push/": _PUSH_PROBE,
}


def _dialog_probe():
    """The shared modal holding back a placeholder until it opens, opened by
    the platform's own command so no script of HQ's opens it."""

    slot = Template('<div data-fragment="/probe-slot/" data-fragment-load>waiting</div>')
    dialog = Template('{% include "partials/_modal.html" with id="probe" title="Probe" body_template=slot %}').render(
        RequestContext(RequestFactory().get("/probe/"), {"slot": slot})
    )
    return f"""<!doctype html><html><head><title>Probe</title>
{_FRAGMENT_JS}
</head><body><main>
<button type="button" data-probe="open" command="show-modal" commandfor="modal-probe">Open</button>
{dialog}
</main></body></html>"""


# A dialog's panel, fetched from its own address when the dialog opens: first
# as last read, with the ask a page about one thing draws; then, once that
# read has landed, as it is now and with nothing left to ask.
_PANEL = '<div data-probe="panel" data-fragment="/probe-panel/">{ask}<p>{said}</p></div>'


def _asking_dialog_probe():
    ask = Template(
        '{% include "partials/_visit_refresh.html" with subject="page" name="example" refresh="[data-probe=panel]" %}'
    ).render(RequestContext(RequestFactory().get("/probe/")))
    slot = Template('<div data-fragment="/probe-panel/" data-fragment-load>waiting</div>')
    dialog = Template('{% include "partials/_modal.html" with id="probe" title="Probe" body_template=slot %}').render(
        RequestContext(RequestFactory().get("/probe/"), {"slot": slot})
    )
    return (
        f"""<!doctype html><html><head><title>Probe</title>
{_FRAGMENT_JS}
{_ASK_JS}
</head><body data-live="/live/"><main>
<button type="button" data-probe="open" command="show-modal" commandfor="modal-probe">Open</button>
{dialog}
</main></body></html>""",
        _PANEL.format(ask=ask, said="as last read"),
        _PANEL.format(ask="", said="as it is now"),
    )


# A page about one thing: the content draws its ask, and the page's own head
# its note, first as last read and then as it is now.
_ASKING_HEAD = """<main class="content" id="content">
{head}
<p data-probe="said">{said}</p>
{control}
</main>"""


def _asking_head_probe():
    visit = PageVisit("page", "example")
    head = render_to_string(
        "partials/_page_head.html",
        {"page": {"title": "Probe"}, "page_visit": visit},
        request=RequestFactory().get("/probe/"),
    )
    control = Template('{% include "partials/_visit_refresh.html" with visit=visit %}').render(
        RequestContext(RequestFactory().get("/probe/"), {"visit": visit})
    )
    scripts = f"""<!doctype html><html><head><title>Probe</title>
{_FRAGMENT_JS}
{_ASK_JS}
</head><body data-live="/live/">"""
    return [
        scripts + _ASKING_HEAD.format(head=head, said=said, control=control) + "</body></html>"
        for said in ("as last read", "as it is now")
    ]


def _visit_control(standing, **named):
    """The control a visit's view answers, its readings standing as ``standing``."""

    return render_to_string(
        "partials/_visit_refresh.html",
        {**named, "visit_standing": standing, "visit_follows": FOLLOWS},
        request=RequestFactory().get("/probe/"),
    )


def _followed_dialog_probe(*, in_main):
    """A dialog whose panel, fetched from its own address, holds a press
    following its work, as a search's or a connection's row draws one: the
    page's own address never draws it. The dialog is in the page's main or
    after it, as a page's and the frame's are."""

    ask = Ask("Example read", "/example/read/", _VISIT_LIVE, follows="estate", title="Reads the example again.")
    panel = Template('{% include "partials/_ask.html" with ask=ask %}').render(
        RequestContext(RequestFactory().get("/probe/"), {"ask": ask})
    )
    slot = Template('<div data-fragment="/probe-followed-panel/" data-fragment-load>waiting</div>')
    dialog = Template('{% include "partials/_modal.html" with id="probe" title="Probe" body_template=slot %}').render(
        RequestContext(RequestFactory().get("/probe/"), {"slot": slot})
    )
    opener = '<button type="button" data-probe="open" command="show-modal" commandfor="modal-probe">Open</button>'
    main = f'<main class="content" id="content">{opener}{dialog if in_main else ""}</main>'
    page = f"""<!doctype html><html><head><title>Probe</title>
{_FRAGMENT_JS}
{_ASK_JS}
</head><body data-live="/live/">{main}{"" if in_main else dialog}</body></html>"""
    return page, f'<div data-fragment="/probe-followed-panel/">{panel}</div>'


# The readings a page asked for, under way, then landed.
_VISIT_LIVE = Standing(QUEUED, "Waiting for a fresh reading.")
_VISIT_DONE = Standing(DONE, "Refreshed just now.")


_PROBE_STATE = """(failure) => ({
  first: document.querySelector('[data-fragment-part="first"]').kept === true,
  firstOpen: document.querySelector('[data-fragment-part="first"]').open,
  second: document.querySelector('[data-fragment-part="second"]').textContent,
  secondOpen: document.querySelector('[data-fragment-part="second"] [popover]').matches(':popover-open'),
  live: document.querySelector('[data-fragment-live]') !== null,
  slot: document.querySelector('[data-probe="fold"]').textContent,
  page: [...document.querySelectorAll(failure)].map((line) => line.textContent),
  titles: document.querySelectorAll('main title, main main').length,
})"""


# Rows a page lets the reader reorder and delete, each by its own
# posting button, drawn in a real page's frame: base.html's content, its one post
# form and its scripts. Between enough lines that the rows are reached by
# scrolling; above them a region drawn in parts, as the dashboard's glance
# is, so the content a press is answered in holds another region's parts;
# beside them a region of its own with a press of its own, one with no id
# whose press is the content's, a press
# answered with no page and one the server fails, and a link and a form of
# the page's own.
_ROWS = """{% load action_tags notice_tags %}{% if said %}<ul class="messages"><li class="msg">{{ said }}</li></ul>{% endif %}
{% if held %}<ul class="messages"><li>{% notice tone="error" %}{{ held }}{% endnotice %}</li></ul>{% endif %}
<p data-probe="other">{{ other }}</p>
<div id="probe-strip" data-fragment="/probe-strip/"><p data-fragment-part="first">An example part of another region.</p></div>
{% for line in lines %}<p>An example line {{ line }}.</p>{% endfor %}
<ul class="list-rows" data-probe="rows">{% for row in rows %}<li data-row="{{ row.key }}"><span>Example {{ row.key }}</span>
{% if not forloop.first %}{% button "\u2191" offer=row.up look="glyph" title="Move up" %}{% endif %}
{% if not forloop.last %}{% button "\u2193" offer=row.down look="glyph" title="Move down" %}{% endif %}
{% button "\u00d7" offer=row.delete look="glyph" title="Delete" %}
</li>{% endfor %}</ul>
<div id="probe-aside" data-fragment><span data-probe="aside">{{ aside }}</span>
{% button "Mark" offer=presses.mark %}</div>
<div data-fragment>{% button "Loose" offer=presses.loose %}</div>
{% button "Quiet" offer=presses.quiet %}
{% button "Broken" offer=presses.broken %}
{% button "Refused" offer=presses.refused %}
{% button "Declined" offer=presses.declined %}
<table><tbody><tr id="probe-card"><td>Example card</td><td>{% button "Held" offer=presses.held %}</td></tr></tbody></table>
<a data-probe="link" href="/probe-rows/?again=1">Again</a>
<form method="post" action="/probe-rows/plain/"><button data-probe="plain">Send</button></form>
{% for line in lines %}<p>An example line after {{ line }}.</p>{% endfor %}"""
_MAIN = re.compile(r"(<main\b[^>]*>).*?(</main>)", re.DOTALL)

# Why the server refused a press: drawn among the messages of the page it
# sent the press on to, and as the whole answer to one it answered itself.
_REFUSED = "Example refused: its connection only reads."
_DECLINED = "Example declined: it needs a connection that manages."
# Refused, and sent back to the page it was pressed on, which says why among its messages.
_HELD = "Example held: another run holds it."
# Another page, saying the refusal among its messages. Read again, it would
# not: a message is said once.
_ELSEWHERE = """<!doctype html><html><head><title>Elsewhere</title></head><body>
<main class="content" id="elsewhere"><ul class="messages"><li>{% notice tone="error" %}{{ refused }}{% endnotice %}</li></ul></main>
</body></html>"""

# What each press leaves of the rows.
_PRESSED = {("ABC", "C", "up"): "ACB", ("ABC", "B", "up"): "BAC", ("ABC", "B", "delete"): "AC"}

# The rows in the order the page shows them, and the page's messages: the
# list base.html draws first in the content.
_ROWS_SHOWN = "() => [...document.querySelectorAll('[data-row]')].map((row) => row.dataset.row).join('')"
_SAID = "() => [...document.querySelectorAll('main > ul:first-child > li')].map((line) => line.textContent.trim())"

# Where the keyboard is: which posting button, by where it posts and what it says.
_FOCUS = "() => [document.activeElement.getAttribute('formaction'), document.activeElement.value]"
_REACHED = "(b) => { b.scrollIntoView({block: 'center', behavior: 'instant'}); b.focus({preventScroll: true}); return scrollY; }"
# Whether the refusal among the page's messages is on screen, uncovered.
_SEEN = """() => {
  const line = document.querySelector('main > ul:first-child [role=alert]');
  const box = line.getBoundingClientRect();
  return line.contains(document.elementFromPoint(box.x + box.width / 2, box.y + box.height / 2));
}"""


def _posted(request):
    """A post's fields, sent by a form (urlencoded) or by a script (multipart)."""

    body = request.post_data or ""
    if "multipart/form-data" in (request.headers.get("content-type") or ""):
        return dict(re.findall(r'name="([^"]+)"\r\n\r\n([^\r]*)', body))
    return dict(parse_qsl(body))


def offer_of(url, value=""):
    """A press as an offer carries it, for a page drawn without HQ's commands."""

    return PageAction._built(label=value, url=url, method="post", sends={"action": value})


def _row(key):
    url = f"/probe-rows/{key}/"
    return {"key": key, **{way: offer_of(url, way) for way in ("up", "down", "delete")}}


def _rows_pages(frame):
    """The rows page in each state a press leaves it, in ``frame``'s page."""

    # Each press of the page's own, by what it sends, at where it posts.
    where = {
        "mark": "aside",
        "loose": "loose",
        "quiet": "quiet",
        "broken": "broken",
        "refused": "refused",
        "declined": "declined",
        "held": "held",
    }
    presses = {sent: offer_of(f"/probe-rows/{path}/", sent) for sent, path in where.items()}

    def draw(order, **values):
        content = Template(_ROWS).render(
            RequestContext(
                RequestFactory().get("/probe/"),
                {
                    "rows": [_row(key) for key in order],
                    "presses": presses,
                    "lines": range(40),
                    "other": "An example part beside the rows.",
                    "aside": "Not marked",
                    **values,
                },
            )
        )
        return sent(_MAIN.sub(lambda m: m[1] + content + m[2], str(frame), count=1), frame.headers)

    pages = {
        order: draw(order, said="Example moved." if order != "ABC" else "") for order in ("ABC", *_PRESSED.values())
    }
    pages["marked"] = draw("ABC", aside="Marked", other="An example part drawn again elsewhere.")
    pages["held"] = draw("ABC", held=_HELD)
    return pages


# A form answered in place in the region it stands in, as `_form.html` draws
# one: refused with a sentence, then saved, its region saying so in a status.
NOTED_REFUSED = "Example refused: that note is taken."


class _NoteForm(forms.Form):
    note = forms.CharField(label="Note")


def noted_page(saved=""):
    form = Template(
        '{% include "partials/_form.html" with form=form verb="Save" action="/probe-noted/save/" in_place=True only %}'
    ).render(RequestContext(RequestFactory().get("/probe-noted/"), {"form": _NoteForm(initial={"note": saved})}))
    return f"""<!doctype html><html><head><meta charset="utf-8"><title>Probe</title>
{_FRAGMENT_JS}
</head><body><main>
<div id="noted" data-fragment="/probe-noted/"><p role="status" data-probe="saved">{f"Saved {saved}." if saved else ""}</p>
{form}</div>
</main></body></html>"""


# What the reader is told and where: the form's own line, the announcer,
# the keyboard, the field and whether the form is still sending.
NOTED = """() => ({
  line: document.querySelector('[data-fragment-status]')?.textContent.trim() ?? null,
  heard: document.querySelector('[data-announcer]').textContent,
  focus: document.activeElement.textContent.trim(),
  note: document.querySelector('[name=note]').value,
  busy: document.querySelectorAll('[aria-busy]').length,
})"""
