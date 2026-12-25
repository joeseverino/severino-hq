"""The probe that holds a cut line to its ellipsis."""

from tools.browser.probes import Check, Plant
from tools.browser.probes.describe import DESCRIBE

# A line cut with an ellipsis says it was cut, but only where the ellipsis is
# drawn: it stands in for text alone, so a box of its own crossing the cut
# (an inline block) is clipped mid-word with no mark, and reads as the whole
# value.
CUT_WITH_NO_ELLIPSIS = (
    "() => {"
    + DESCRIBE
    + """
  const found = [];
  for (const el of document.querySelectorAll('body *')) {
    const style = getComputedStyle(el);
    if (style.textOverflow !== 'ellipsis' || style.overflowX === 'visible' || el.scrollWidth <= el.clientWidth + 1) continue;
    if (!el.checkVisibility({visibilityProperty: true})) continue;
    const end = el.getBoundingClientRect().left + el.clientLeft + el.clientWidth;
    for (const inner of el.querySelectorAll('*')) {
      if (['inline', 'contents', 'none'].includes(getComputedStyle(inner).display)) continue;
      // What the box draws, past its own edge too when its words run over it.
      const b = inner.getBoundingClientRect();
      const right = Math.max(b.right, b.left + inner.scrollWidth);
      if (b.width < 1 || b.left >= end - 1 || right <= end + 1) continue;
      found.push(`${describe(el)} cuts ${describe(inner)} "${inner.textContent.trim().slice(0, 30)}" with no ellipsis`);
      break;
    }
  }
  return found;
}"""
)


# The survey checks these probes answer (`probes/__init__.py`).
CHECKS = {
    "cut with no ellipsis": Check(
        CUT_WITH_NO_ELLIPSIS,
        reader_sees="a value cut off mid-word with no mark that it goes on",
        plants=(
            Plant(
                '<p style="inline-size: 5rem; overflow: hidden; text-overflow: ellipsis; white-space: nowrap">'
                '<span class="example-value" style="display: inline-block">example value too long</span></p>',
                finds=("span.example-value",),
            ),
        ),
    ),
}
