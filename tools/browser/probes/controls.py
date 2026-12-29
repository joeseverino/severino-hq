"""Probes of controls drawn as controls: their words shown, named and whole, and a refused one's reason."""

from hq.platform.core.part_examples.pages import ASK_STATES
from hq.platform.core.tests.browser.selectors import SELECTORS
from tools.browser.probes import Check, Example, Plant
from tools.browser.probes.describe import DESCRIBE
from tools.browser.widths import PHONE_SCREEN

# A select's chosen value, which the engine draws so no range reads it, wider
# in its face than the box it is drawn in: a value cut from sight.
CHOICES_CUT_SHORT = (
    "([choice, vendored]) => {"
    + DESCRIBE
    + r"""
  const drawn = [];
  for (const el of document.querySelectorAll(choice)) {
    if (!el.checkVisibility() || el.closest(vendored) || el.multiple || el.size > 1) continue;
    const value = (el.selectedOptions[0]?.label ?? '').trim();
    if (!value) continue;
    const style = getComputedStyle(el);
    // What a line of its value takes in its face, measured off the page's flow.
    const line = document.createElement('span');
    line.textContent = value;
    for (const name of ['fontFamily', 'fontSize', 'fontStyle', 'fontWeight', 'fontStretch', 'fontVariant',
      'fontFeatureSettings', 'letterSpacing', 'wordSpacing', 'textTransform']) line.style[name] = style[name];
    Object.assign(line.style, {position: 'fixed', insetBlockStart: '0', insetInlineStart: '0', visibility: 'hidden', whiteSpace: 'pre'});
    drawn.push([el, value, line, el.clientWidth - parseFloat(style.paddingLeft) - parseFloat(style.paddingRight)]);
  }
  // Every line is placed before any is read, so the page is laid out once for them all.
  document.body.append(...drawn.map(([, , line]) => line));
  const found = drawn.map(([el, value, line, room]) => [el, value, line.getBoundingClientRect().width, room])
    .filter(([, , needs, room]) => needs > room + 1)
    .map(([el, value, needs, room]) => `${describe(el)} "${value.replace(/\s+/g, ' ').slice(0, 40)}" needs ${needs.toFixed(1)}px for its line, has ${room.toFixed(1)}px (${Math.round(box(el).width)}px wide)`);
  drawn.forEach(([, , line]) => line.remove());
  return found;
}"""
)


# A field a finger presses whose text WebKit on an iPhone zooms the page to
# read as it takes focus: any under 16px (`--field-least`, base.css). Only a
# touch screen draws one.
FIELDS_THAT_ZOOM = (
    "(vendored) => {"
    + DESCRIBE
    + """
  if (!matchMedia('(pointer: coarse)').matches) return [];
  const drawn = 'checkbox radio hidden submit button reset file image range color'.split(' ');
  return [...document.querySelectorAll('input, select, textarea')]
    .filter((el) => !drawn.includes(el.type) && el.checkVisibility() && !el.closest(vendored))
    .map((el) => [el, parseFloat(getComputedStyle(el).fontSize)])
    .filter(([, size]) => size < 16)
    .map(([el, size]) => `${describe(el)} is drawn at ${size}px`);
}"""
)


# A link's or a button's name says every word it shows: a letter, a digit
# or a bracket drawn in it but hidden from assistive technology drops out
# of what a reader hears ("(done" for "(done)"). The sentence's mark after
# its last word is the sentence's, a decoration hidden so (a dot, an arrow,
# a glyph) is no word, and a control whose name is given whole in words kept
# from sight, or in an attribute, says its shown words another way.
NAMES_SHORT_OF_THEIR_WORDS = (
    "([selector, unseen]) => {"
    + DESCRIBE
    + r"""
  const found = [];
  const said = /[\p{L}\p{N}()\[\]{}]/u;
  for (const el of document.querySelectorAll(selector)) {
    if (!el.checkVisibility() || el.matches('[aria-label], [aria-labelledby]') || el.querySelector(unseen)) continue;
    for (const hidden of el.querySelectorAll('[aria-hidden="true"]')) {
      if (!said.test(hidden.textContent) || !hidden.checkVisibility({visibilityProperty: true})) continue;
      found.push(`${describe(el)} hides "${hidden.textContent.trim()}" from its name`);
    }
  }
  return [...new Set(found)];
}"""
)


# A refused press a reader sees, whose reason the reader neither sees nor
# opens: each words that describe it (`aria-describedby`) are hidden, or kept
# for a screen reader alone (a box a pixel wide), and no control the reader
# sees opens them as a popover. Seen is drawn, visible, and in no box (a
# `display: contents` one aside) a pixel or less across.
REASONS_UNSEEN = (
    "(selector) => {"
    + DESCRIBE
    + """
  const seen = (el) => {
    if (!el.checkVisibility({visibilityProperty: true})) return false;
    for (let up = el; up && up !== document.body; up = up.parentElement) {
      if (getComputedStyle(up).display === 'contents') continue;
      const r = up.getBoundingClientRect();
      if (r.width <= 1 || r.height <= 1) return false;
    }
    return true;
  };
  const opens = (why) => [...document.querySelectorAll('[popovertarget]')]
    .some((control) => control.getAttribute('popovertarget') === why.id && seen(control));
  return [...document.querySelectorAll(selector)].filter(seen).filter((press) => !(press.getAttribute('aria-describedby') || '').split(/\\s+/)
    .map((id) => id && document.getElementById(id))
    .some((why) => why && why.textContent.trim() && (seen(why) || opens(why))))
    .map((press) => `${describe(press)} "${press.textContent.trim()}" is refused with no reason a reader sees or opens`);
}"""
)

# A refused press in a table's cell whose reason is kept for a screen reader alone.
_REASON_HEARD_ALONE = (
    '<table class="data-table"><tbody><tr><td class="row-actions"><span class="ask is-refused" data-ask>'
    '<span class="btn" role="button" aria-disabled="true" aria-describedby="example-why" tabindex="0">'
    'Example approve</span><span class="ask-said visually-hidden">'
    '<span id="example-why">Its example checks fail.</span></span>'
    "</span></td></tr></tbody></table>"
)

# The survey checks these probes answer (`probes/__init__.py`).
CHECKS = {
    "names short of their words": Check(
        (NAMES_SHORT_OF_THEIR_WORDS, ["a[href], button", SELECTORS["unseen"]]),
        reader_sees="a link or a button whose name leaves out a word or mark it shows",
        plants=(
            Plant(
                '<p><a href="/example/">Example run (done<span aria-hidden="true">)</span></a></p>',
                finds=('hides ")"',),
            ),
        ),
        clear=(
            Example(
                '<p><a href="/example/">Example run<span aria-hidden="true">&nbsp;·</span> 2 days ago'
                '<span aria-hidden="true">&nbsp;&rarr;</span></a>'
                ' <a href="/example/"><span aria-hidden="true">12</span>'
                '<span class="visually-hidden">Friday, 12 June</span></a></p>'
            ),
        ),
    ),
    "refused presses saying why": Check(
        (REASONS_UNSEEN, SELECTORS["refused_press"]),
        reader_sees="a grayed button with no word of why, and nothing to press that says it",
        plants=(Plant(_REASON_HEARD_ALONE, finds=('"Example approve"',)),),
        clear=tuple(
            Example(ASK_STATES[state].template, width=width, values=ASK_STATES[state].given())
            for state in ("in-a-row-refused", "in-the-head-refused")
            for width in (PHONE_SCREEN[0], 1360)
        ),
    ),
    "fields that zoom": Check(
        (FIELDS_THAT_ZOOM, SELECTORS["vendored"]),
        reader_sees="an iPhone zooming the page as a field is tapped",
        plants=(
            Plant(
                '<input aria-label="Example small" class="example-small" style="font-size: 15px">'
                '<input aria-label="Example field">',
                touch=True,
                finds=("input.example-small is drawn at 15px",),
            ),
        ),
        clear=(Example('<input aria-label="Example small" style="font-size: 15px">'),),
    ),
    "choices cut short": Check(
        (CHOICES_CUT_SHORT, [SELECTORS["choice"], SELECTORS["vendored"]]),
        reader_sees="a select's choice cut short",
        plants=(
            Plant(
                '<select aria-label="Example choice" style="inline-size: 5rem"><option>Example choice cut short</option></select> '
                '<select aria-label="Example whole"><option>Example whole</option></select>',
                finds=('"Example choice cut short"',),
            ),
        ),
    ),
}
