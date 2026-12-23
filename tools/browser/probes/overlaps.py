"""Probes of text drawn over or against other text: overlapping lines, and
a word off the line it stands in."""

from hq.platform.core.tests.browser.selectors import SELECTORS
from tools.browser.probes import Check, Plant
from tools.browser.probes.describe import DESCRIBE, PAINTED_PART

# Two lines of text drawn over each other, each as much of it as is painted.
# A layer that floats over the page (`floating`: an open menu, a dialog) covers
# the page's text on purpose, so a line is held only against lines in its own
# layer.
OVERLAPPING_TEXT = (
    "(floating) => {"
    + DESCRIBE
    + PAINTED_PART
    + """
  const rects = [];
  const range = document.createRange();
  const walker = document.createTreeWalker(document.querySelector('main'), NodeFilter.SHOW_TEXT);
  for (let node = walker.nextNode(); node; node = walker.nextNode()) {
    if (!node.data.trim()) continue;
    range.selectNodeContents(node);
    for (const line of range.getClientRects()) {
      const r = painted(node.parentElement, line);
      if (r && r.width > 2 && r.height > 2) rects.push([node, r, layerOf(node.parentElement, floating)]);
    }
  }
  rects.sort((a, b) => a[1].top - b[1].top);
  const found = [];
  for (let i = 0; i < rects.length; i++) {
    const [one, a, layer] = rects[i];
    for (let j = i + 1; j < rects.length && rects[j][1].top < a.bottom - 2; j++) {
      const [other, b, its] = rects[j];
      if (one === other || layer !== its) continue;
      const x = Math.min(a.right, b.right) - Math.max(a.left, b.left);
      const y = Math.min(a.bottom, b.bottom) - Math.max(a.top, b.top);
      if (x > 2 && y > 2) {
        found.push(`"${one.data.trim().slice(0, 30)}" (${describe(one.parentElement)}) over "${other.data.trim().slice(0, 30)}" (${describe(other.parentElement)})`);
      }
    }
  }
  return [...new Set(found)];
}"""
)


# Lines laid over one another in the page, in an open menu's one panel, and
# under the panel.
_LINE = '<p style="position: fixed; top: {}; left: 40px; margin: 0">example {}</p>'


_LINES_OVER_ONE_ANOTHER = (
    _LINE.format("300px", "covered")
    + '<div data-menu><div popover="manual">'
    + "".join(
        _LINE.format(top, words) for top, words in (("300px", "covering"), ("400px", "first"), ("400px", "second"))
    )
    + "</div></div>"
    + _LINE.format("500px", "clashed")
    + _LINE.format("500px", "under")
)


# The survey checks these probes answer (`probes/__init__.py`).
CHECKS = {
    "overlapping text": Check(
        (OVERLAPPING_TEXT, SELECTORS["floating"]),
        reader_sees="lines of text drawn over each other",
        # An open menu's panel covers the page's text on purpose; two lines
        # drawn over each other in the page, or in the one panel, still
        # overlap.
        plants=(
            Plant(
                _LINES_OVER_ONE_ANOTHER,
                setup="() => document.querySelector('main [popover]').showPopover()",
                finds=('"example clashed"', '"example first"'),
            ),
        ),
    ),
}
