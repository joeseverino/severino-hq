"""Probes of text drawn over or against other text: overlapping lines, and
a word off the line it stands in."""

from hq.platform.core.tests.browser.selectors import SELECTORS
from tools.browser.probes import Check, Plant
from tools.browser.probes.describe import DESCRIBE, PAINTED_PART, TEXT_SHOWN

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


# A run of words set above or below the baseline of the line it shares with
# other words. A box set in a line (an inline-block, an item of an inline flex
# or grid) stands on the line it is set in, so runs are grouped by the block
# their line is laid out in, and the runs of one line by their glyph boxes
# sharing most of their height. A cell of a table laid out as a flex row (a
# control cell's narrow line) is one such block, its items standing side by
# side on one line whatever boxes each lays its words out in. A run's baseline is its glyph box's foot,
# read from a text range, less its face's descent. The line's baseline is the
# one most characters set in the block's own run of words stand on, or, where
# every run is in a box of its own, the one most characters stand on. A run
# with no letter or digit is a mark (an arrow, a star), centered in its box.
WORDS_OFF_THEIR_LINE = (
    "(floating) => {"
    + DESCRIBE
    + PAINTED_PART
    + TEXT_SHOWN
    + r"""
  const range = document.createRange();
  const measure = document.createElement('canvas').getContext('2d');
  // A face's ascent and descent per pixel of its size, read at a size large
  // enough that the canvas's whole pixels lose nothing. An engine that lays
  // a line out on whole-pixel metrics draws a glyph box of their rounded sum.
  const faces = new Map();
  const descent = (style, rect) => {
    const face = [style.fontStyle, style.fontWeight, style.fontFamily].join(' ');
    if (!faces.has(face)) {
      measure.font = `${style.fontStyle} ${style.fontWeight} 1000px ${style.fontFamily}`;
      const m = measure.measureText('x');
      faces.set(face, [m.fontBoundingBoxAscent / 1000, m.fontBoundingBoxDescent / 1000]);
    }
    const size = parseFloat(style.fontSize);
    const [up, down] = faces.get(face).map((share) => share * size);
    const whole = Math.round(up) + Math.round(down);
    return Math.abs(rect.height - whole) < Math.abs(rect.height - up - down) ? Math.round(down) : down;
  };
  const WORD = /[\p{L}\p{N}]/u;
  const ATOMIC = /^inline(-block|-flex|-grid|-table)?$|^contents$|^-webkit-inline-box$/;
  const lineBox = (el) => {
    for (;;) {
      const parent = el.parentElement;
      if (!parent) return el;
      if (!ATOMIC.test(getComputedStyle(el).display) && !/^inline-(flex|grid)$/.test(getComputedStyle(parent).display)) return el;
      el = parent;
    }
  };
  // The row of a cell laid out as a flex row its block stands in, if any.
  const rowOf = (block) => {
    const cell = block.closest('td, th');
    for (let up = block.parentElement; cell && up && cell.contains(up); up = up.parentElement) {
      const style = getComputedStyle(up);
      if (/^(inline-)?flex$/.test(style.display) && style.flexDirection.startsWith('row')) return up;
    }
    return null;
  };
  const runs = new Map();
  const walker = document.createTreeWalker(document.querySelector('main'), NodeFilter.SHOW_TEXT);
  for (let node = walker.nextNode(); node; node = walker.nextNode()) {
    const first = node.data.search(/\S/);
    if (first < 0 || !textShown(node)) continue;
    const el = node.parentElement;
    const style = getComputedStyle(el);
    range.setStart(node, first);
    range.setEnd(node, node.data.trimEnd().length);
    const block = lineBox(el);
    let flat = true;
    for (let up = el; up !== block; up = up.parentElement) if (!/^(inline|contents)$/.test(getComputedStyle(up).display)) flat = false;
    const group = rowOf(block) ?? block;
    const layer = layerOf(el, floating);
    for (const rect of range.getClientRects()) {
      if (rect.width < 1 || !painted(el, rect)) continue;
      if (!runs.has(group)) runs.set(group, []);
      runs.get(group).push({node, el, layer, flat, rect, baseline: rect.bottom - descent(style, rect), size: node.data.trim().length});
    }
  }
  const found = [];
  for (const list of runs.values()) {
    list.sort((a, b) => a.rect.top - b.rect.top);
    const lines = [];
    for (const run of list) {
      const line = lines.find((l) => l[0].layer === run.layer && l.some((o) =>
        Math.min(o.rect.bottom, run.rect.bottom) - Math.max(o.rect.top, run.rect.top) > Math.min(o.rect.height, run.rect.height) / 2));
      if (line) line.push(run); else lines.push([run]);
    }
    for (const line of lines) {
      if (line.length < 2) continue;
      const flat = line.filter((run) => run.flat);
      const weight = new Map();
      for (const run of flat.length ? flat : line) {
        const at = Math.round(run.baseline * 2) / 2;
        weight.set(at, (weight.get(at) ?? 0) + run.size);
      }
      const held = [...weight].sort((a, b) => b[1] - a[1])[0][0];
      const anchor = (flat.length ? flat : line).find((run) => Math.round(run.baseline * 2) / 2 === held);
      for (const run of line) {
        const off = run.baseline - anchor.baseline;
        if (Math.abs(off) <= 0.5 || !WORD.test(run.node.data)) continue;
        found.push(`"${run.node.data.trim().slice(0, 30)}" (${describe(run.el)}) ${off > 0 ? 'below' : 'above'} the line of "${anchor.node.data.trim().slice(0, 30)}" (${describe(anchor.el)}) by ${Math.abs(off).toFixed(1)}px`);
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
    "words off their line": Check(
        (WORDS_OFF_THEIR_LINE, SELECTORS["floating"]),
        reader_sees="a word set above or below the line of words it stands in",
        # A box set by its top on a line shorter than its own drops its words
        # below their neighbors'; code in another face and a smaller size,
        # and a pill, on their line's baseline, stand level with it.
        plants=(
            Plant(
                '<p style="line-height: 19.5px">2.45.5 · <span style="display: inline-block; line-height: 24px; '
                'vertical-align: top">example locked</span> · built</p>'
                "<p>Example set with <code>example_code</code> and "
                '<span class="pill tone-good">Example done</span> beside it</p>',
                finds=('"example locked"',),
            ),
        ),
    ),
}
