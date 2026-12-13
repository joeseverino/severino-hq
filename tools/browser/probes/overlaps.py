"""Probes of text drawn over or against other text: overlapping lines, lines
that touch, and a chip whose words run past its paint."""

from hq.platform.core.tests.browser.selectors import SELECTORS
from tools.browser.probes import Check, Plant, Role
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


# Two runs of text set side by side on one line with no space drawn between
# them and less than a space's width between their glyphs, each as much of it
# as is painted: a heading and the status beside it in a flex row, where the
# space between them in the markup is dropped, read as one word. Runs in one
# block's line with nothing between their glyphs, or set a fraction of a
# pixel into each other (a search match marked inside its word), are one word
# the markup wrote across elements, as is a name `breakable` split at its
# seams (`identifier`);
# a run that ends opening, or starts closing, a phrase or a figure (a bracket,
# a comma, a dash) is set against its neighbor on purpose. A line is held only
# against lines in its own layer, as overlapping text holds it.
TOUCHING_TEXT = (
    "([floating, identifier]) => {"
    + DESCRIBE
    + PAINTED_PART
    + r"""
  const range = document.createRange();
  const blockOf = (el) => {
    while (el.parentElement && ['inline', 'contents'].includes(getComputedStyle(el).display)) el = el.parentElement;
    return el;
  };
  // A space as the element draws one, in the face the page loaded: no rule
  // of the page sizes the mark, and out of flow no grid or flex stretches it.
  const spaces = new Map();
  const space = (el) => {
    const style = getComputedStyle(el);
    const face = [style.fontStyle, style.fontWeight, style.fontSize, style.fontFamily, style.wordSpacing, style.letterSpacing].join(' ');
    if (!spaces.has(face)) {
      const mark = document.createElement('span');
      mark.style.cssText = 'all:unset;position:absolute;white-space:pre';
      mark.textContent = ' ';
      el.append(mark);
      spaces.set(face, mark.getBoundingClientRect().width);
      mark.remove();
    }
    return spaces.get(face);
  };
  // Whether a space is drawn between two runs, the second after the first:
  // the end of the one, the start of the other, or a node between them.
  const spaced = (node, from, to) => {
    if (from >= to) return false;
    range.setStart(node, from);
    range.setEnd(node, to);
    return [...range.getClientRects()].some((r) => r.width > 0.5);
  };
  const spacedBetween = (a, b) => {
    if (spaced(a.node, a.at, a.node.length) || spaced(b.node, 0, b.at)) return true;
    if (!(a.node.compareDocumentPosition(b.node) & Node.DOCUMENT_POSITION_FOLLOWING)) return false;
    const between = document.createTreeWalker(document.body, NodeFilter.SHOW_TEXT);
    between.currentNode = a.node;
    for (let node = between.nextNode(); node && node !== b.node; node = between.nextNode()) {
      if (node.data.trim()) return false;
      if (spaced(node, 0, node.length)) return true;
    }
    return false;
  };
  const ends = [];
  const starts = [];
  const walker = document.createTreeWalker(document.querySelector('main'), NodeFilter.SHOW_TEXT);
  for (let node = walker.nextNode(); node; node = walker.nextNode()) {
    const first = node.data.search(/\S/);
    if (first < 0) continue;
    const last = node.data.trimEnd().length;
    range.setStart(node, first);
    range.setEnd(node, last);
    const lines = [...range.getClientRects()].map((line) => painted(node.parentElement, line)).filter((r) => r && r.width > 1 && r.height > 2);
    if (!lines.length) continue;
    const el = node.parentElement;
    const run = {node, el, block: blockOf(el), layer: layerOf(el, floating), token: el.closest(identifier)};
    ends.push({...run, rect: lines.at(-1), ch: node.data[last - 1], at: last});
    starts.push({...run, rect: lines[0], ch: node.data[first], at: first});
  }
  starts.sort((a, b) => a.rect.top - b.rect.top);
  // A run on a's line starts at most the tallest run's height above it.
  const tallest = starts.reduce((most, b) => Math.max(most, b.rect.height), 0);
  const OPENS = /[\p{Ps}\p{Pi}\p{Pd}\p{Pc}\/]/u;
  const CLOSES = /[\p{Pe}\p{Pf}\p{Po}\p{Pd}\p{Pc}\/]/u;
  const found = [];
  for (const a of ends) {
    if (OPENS.test(a.ch)) continue;
    let low = 0, high = starts.length;
    while (low < high) {
      const mid = (low + high) >> 1;
      if (starts[mid].rect.top < a.rect.top - tallest) low = mid + 1; else high = mid;
    }
    for (let j = low; j < starts.length && starts[j].rect.top < a.rect.bottom; j++) {
      const b = starts[j];
      if (b.node === a.node || b.layer !== a.layer || CLOSES.test(b.ch)) continue;
      if (a.token && a.token === b.token) continue;
      const shared = Math.min(a.rect.bottom, b.rect.bottom) - Math.max(a.rect.top, b.rect.top);
      if (shared <= Math.min(a.rect.height, b.rect.height) / 2) continue;
      const gap = b.rect.left - a.rect.right;
      if (gap <= -2 || gap >= Math.min(space(a.el), space(b.el)) - 0.5) continue;
      if (a.block === b.block && gap <= 0.5) continue;
      if (spacedBetween(a, b)) continue;
      found.push(`"${a.node.data.trim().slice(-30)}" (${describe(a.el)}) touches "${b.node.data.trim().slice(0, 30)}" (${describe(b.el)}), ${gap.toFixed(1)}px apart`);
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


# A chip (an identifier, a tag, or any box set in a line, or in a row of
# them, that paints a background or an edge of its own) draws all its text on
# what it paints, its own box and the boxes inside it that paint (a cell's
# identifier, a grid around its token, paints only through them, tables.css),
# and a word of it laid out past them reads as a stray line beneath the chip. What a
# box cuts away is not drawn, so a chip cut short draws nothing past itself.
CHIPS_PAST_THEIR_PAINT = (
    "([chips, unseen]) => {"
    + DESCRIBE
    + PAINTED_PART
    + TEXT_SHOWN
    + r"""
  const range = document.createRange();
  const shown = (color) => !/^(transparent|rgba\(.*,\s*0\)|color\(.*\/\s*0\))$/.test(color);
  const paints = (el) => {
    const style = getComputedStyle(el);
    return shown(style.backgroundColor) || style.backgroundImage !== 'none'
      || ['Top', 'Right', 'Bottom', 'Left'].some((side) => parseFloat(style[`border${side}Width`]) > 0
        && style[`border${side}Style`] !== 'none' && shown(style[`border${side}Color`]));
  };
  const inLine = (el) => getComputedStyle(el).display.startsWith('inline')
    || /^inline-(flex|grid)$/.test(getComputedStyle(el.parentElement).display);
  const rects = (el) => [...el.getClientRects()].filter((r) => r.width && r.height);
  const found = [];
  // A chip inside one already found is the same chip's text.
  const off = [];
  for (const chip of document.querySelectorAll('main *')) {
    if (off.some((outer) => outer.contains(chip))) continue;
    if (!(chip.matches(chips) || (inLine(chip) && paints(chip))) || chip.closest(unseen) || !chip.checkVisibility()) continue;
    // What it paints: its own box and the boxes inside it that paint.
    const boxes = [chip, ...chip.querySelectorAll('*')].filter(paints).flatMap(rects);
    if (!boxes.length) continue;
    const within = (r) => boxes.some((b) => r.left >= b.left - 1 && r.right <= b.right + 1 && r.top >= b.top - 1 && r.bottom <= b.bottom + 1);
    const walker = document.createTreeWalker(chip, NodeFilter.SHOW_TEXT);
    for (let node = walker.nextNode(); node; node = walker.nextNode()) {
      const first = node.data.search(/\S/);
      if (first < 0 || node.parentElement.closest(unseen) || !textShown(node)) continue;
      range.setStart(node, first);
      range.setEnd(node, node.data.trimEnd().length);
      const drawn = [...range.getClientRects()].map((r) => painted(node.parentElement, r)).filter((r) => r && r.width > 1);
      if (drawn.every(within)) continue;
      found.push(`${describe(chip)} "${chip.textContent.trim().slice(0, 40)}" draws "${node.data.trim().slice(0, 30)}" off its chip`);
      if (off.at(-1) !== chip) off.push(chip);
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
        role=Role.GATE,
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
    "touching text": Check(
        (TOUCHING_TEXT, [SELECTORS["floating"], SELECTORS["identifier"]]),
        role=Role.REPORT,
        reader_sees="two runs of text touching, read as one word",
        # A heading and its status as items of a flex row lose the space
        # between them in the markup and read as one word; the same pair with
        # a space drawn between them, and a name ``breakable`` split into
        # boxes at its seams, are each one run of words. Two marks each
        # centered in a button of its own, a gap between the buttons, stand
        # apart.
        plants=(
            Plant(
                "{% load value_tags %}<style>.example-seams .token > * { display: inline-block; }"
                ".example-buttons :is(a, span) { display: grid; place-items: center; inline-size: 28px; "
                "block-size: 28px; font-size: 20px; }</style>"
                '<div style="display: flex; align-items: baseline"><h2 style="margin: 0">Example heading</h2> '
                "<span>Example touching</span></div>"
                '<div><h2 style="display: inline-block; margin: 0">Example spaced</h2> '
                '<span style="display: inline-block">Example status</span></div>'
                '<p class="example-seams">{{ host|breakable }}</p>'
                '<nav class="example-buttons" style="display: flex; gap: 4px"><a href="#">x</a><a href="#">y</a></nav>',
                values={"host": "status.example-host-name.example.com"},
                finds=('"Example heading"',),
            ),
        ),
    ),
    "words off their line": Check(
        (WORDS_OFF_THEIR_LINE, SELECTORS["floating"]),
        role=Role.GATE,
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
    "chips off their paint": Check(
        (CHIPS_PAST_THEIR_PAINT, [SELECTORS["chip"], SELECTORS["unseen"]]),
        role=Role.REPORT,
        reader_sees="a chip's words spilling off the box it paints",
        plants=(
            Plant(
                '{% load value_tags %}<p><code style="display: inline-block; inline-size: 4ch; block-size: 1lh; '
                'background: #eee">{{ words|breakable }}</code></p>',
                values={"words": "Example overrun"},
                finds=("code",),
            ),
        ),
    ),
}
