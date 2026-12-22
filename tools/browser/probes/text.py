"""Probes of running text: a phrase broken beside room for it, and a name cut short."""

from hq.platform.core.tests.browser.selectors import SELECTORS
from tools.browser.probes import Check, Example, Plant
from tools.browser.probes.describe import CUTS, DESCRIBE, TEXT_SHOWN

# Text in a box that is never cut, by any box up to and including that one
# (`CUTS`), marked or not: a name in a sentence. `runs` narrows which text in
# the box counts.
CUT_DECISIONS = (
    "([boxes, runs, unseen]) => {"
    + DESCRIBE
    + CUTS
    + r"""
  const found = [];
  for (const el of document.querySelectorAll(`main ${boxes}`)) {
    if (!el.checkVisibility()) continue;
    for (const {node, boxes: by} of cutsIn(el, unseen)) {
      if (node.parentElement.closest(runs)) found.push(`${describe(by.at(-1))} "${by.at(-1).textContent.trim().slice(0, 40)}" is cut short`);
    }
  }
  return [...new Set(found)];
}"""
)


# What is an identifier rather than a word, left to break where it must.
IDENTIFIER = "code, kbd, samp, time, [data-entity]"


# A phrase of words set whole in an inline block (a quiet control, a label, a
# count with its noun), or in a section aside's link of any box (its link
# onward, a block or a flex item), keeps them on one line until it is wider
# than its whole line. Found: one broken across lines while its line holds it whole, and one
# exactly as wide as its words while its line has room, which WebKit can lay
# out a fraction of a pixel wider than it measured them and break the last
# word off: such a phrase is held to its line (`nowrap`), or takes the room it
# is given. An aside's link has its section head's line, since a phone's
# aside is sized by what it holds and gives it no room. An identifier (a
# name, code) breaks where it must, one holding a block lays itself out, and
# a table's cells share their room by their columns (tables.css).
PHRASES_BROKEN_WITH_ROOM = (
    "([unseen, identifier]) => {"
    + DESCRIBE
    + TEXT_SHOWN
    + """
  const found = [];
  const atomic = ['inline-block', 'inline-flex', 'inline-grid'];
  const flowing = ['inline', 'contents', 'none'];
  const range = document.createRange();
  // The line it lays out in: its nearest box that is not inline, inside its
  // padding and border, and for an aside's link its section's head.
  const inside = (home) => {
    const css = getComputedStyle(home);
    return home.getBoundingClientRect().width - parseFloat(css.paddingLeft) - parseFloat(css.paddingRight)
      - parseFloat(css.borderLeftWidth) - parseFloat(css.borderRightWidth);
  };
  const lineOf = (el, onward) => {
    let home = (onward && el.closest('.section-head')) || el.parentElement;
    while (home.parentElement && flowing.includes(getComputedStyle(home).display)) home = home.parentElement;
    return inside(home);
  };
  const lines = (el) => {
    range.selectNodeContents(el);
    const rects = [...range.getClientRects()].filter((r) => r.width > 0 && r.height > 0).sort((a, b) => a.top - b.top);
    let count = 0;
    let bottom = -Infinity;
    for (const r of rects) if ((r.top + r.bottom) / 2 > bottom) { count += 1; bottom = r.bottom; }
    return count;
  };
  // As wide as its words on one line: its max-content, its border box.
  const widest = (el) => {
    const held = el.getAttribute('style');
    for (const property of ['inline-size', 'min-inline-size', 'max-inline-size']) el.style.removeProperty(property);
    el.style.setProperty('flex', 'none', 'important');
    el.style.setProperty('inline-size', 'max-content', 'important');
    el.style.setProperty('min-inline-size', '0', 'important');
    el.style.setProperty('max-inline-size', 'none', 'important');
    const width = el.getBoundingClientRect().width;
    if (held === null) el.removeAttribute('style');
    else el.setAttribute('style', held);
    return width;
  };
  for (const el of document.querySelectorAll('body *')) {
    const css = getComputedStyle(el);
    const onward = el.matches('.section-aside a[href]');
    const boxed = atomic.includes(css.display) || (onward && !flowing.includes(css.display));
    if (!boxed || el.closest(unseen) || !el.checkVisibility({visibilityProperty: true})) continue;
    if (css.textWrapMode === 'nowrap' || css.whiteSpace.startsWith('nowrap') || css.whiteSpace === 'pre') continue;
    const words = el.textContent.trim().replace(/\\s+/g, ' ');
    if (!/\\S[ \\t\\n]+\\S/.test(el.textContent.trim()) || el.closest('td, th') || el.matches(identifier)) continue;
    if ([...el.querySelectorAll('*')].some((inner) => {
      const style = getComputedStyle(inner);
      return !flowing.includes(style.display) && !['absolute', 'fixed'].includes(style.position);
    })) continue;
    const walker = document.createTreeWalker(el, NodeFilter.SHOW_TEXT);
    let shown = false;
    for (let node = walker.nextNode(); node && !shown; node = walker.nextNode()) shown = !!node.data.trim() && textShown(node);
    if (!shown) continue;
    const width = el.getBoundingClientRect().width;
    const most = widest(el);
    // A line no wider than its words: it is as wide as it may be.
    if (most > lineOf(el, onward) - 1) continue;
    const said = `${describe(el)} "${words.slice(0, 40)}"`;
    if (lines(el) > 1) found.push(`${said} breaks though its line holds it whole`);
    else if (width < most + 0.5) found.push(`${said} is exactly as wide as its words`);
  }
  return found;
}"""
)


# The survey checks these probes answer (`probes/__init__.py`).
CHECKS = {
    "phrases broken with room": Check(
        (PHRASES_BROKEN_WITH_ROOM, [SELECTORS["unseen"], IDENTIFIER]),
        reader_sees="a short phrase (a link's words, a name, a state) broken across lines beside room for it whole",
        # Two words in an inline block of a wide line: one held exactly to
        # their width, one narrower than they are, both found; and on a phone
        # a section's link onward held to its longest word, beside the
        # room its heading leaves. The link
        # onward as a section draws it passes, and so does a phrase wider
        # than its whole line, broken at its words.
        plants=(
            Plant(
                '<p style="inline-size: 20rem"><span class="example-exact" style="display: inline-block">'
                'Example words</span> <span class="example-narrow" style="display: inline-block; inline-size: 4ch">'
                "Example words</span></p>",
                finds=("example-exact", "example-narrow"),
            ),
            Plant(
                '<header class="section-head"><h2>Example</h2><div class="section-aside">'
                '<a class="btn quiet" href="/example/" style="inline-size: min-content">'
                "Example onward</a></div></header>",
                width=390,
                finds=("Example onward",),
            ),
        ),
        clear=(
            Example(
                '{% load part_tags %}{% section "Example" more_label="View example" more_url="/example/" %}'
                "<p>Example body.</p>{% endsection %}"
                '<p style="inline-size: 6ch"><a class="btn quiet" href="/example/">Example words wider</a></p>',
                width=390,
            ),
        ),
    ),
    "cut code in text": Check(
        (CUT_DECISIONS, [SELECTORS["running_text"], SELECTORS["code"], SELECTORS["unseen"]]),
        reader_sees="a name in a sentence cut off",
    ),
}
