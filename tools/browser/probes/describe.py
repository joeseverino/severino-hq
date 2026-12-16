"""The script every in-page probe is built on: how an element is named, measured and seen."""

# In-page probes. Each returns a list of findings; empty is the pass.
DESCRIBE = """
const describe = (el) => el.tagName.toLowerCase()
  + (el.id ? '#' + el.id : '')
  + (typeof el.className === 'string' && el.className.trim()
     ? '.' + el.className.trim().split(/\\s+/).join('.') : '');
const box = (el) => { const r = el.getBoundingClientRect();
  return {top: r.top, bottom: r.bottom, left: r.left, right: r.right,
          width: r.width, height: r.height}; };
// Whether a table stands in a narrow box: its region narrower than the 36rem
// its container query names (tables.css).
const narrowBox = (table) => {
  const region = table && table.closest('.table-scroll');
  return !!region && region.clientWidth < 36 * parseFloat(getComputedStyle(document.documentElement).fontSize);
};
const scrolls = (el) => ['auto', 'scroll'].includes(getComputedStyle(el).overflowX);
const inFlow = (parent) => {
  const found = [];
  const walk = (el) => {
    for (const child of el.children) {
      const style = getComputedStyle(child);
      if (style.display === 'contents') { walk(child); continue; }
      if (style.display === 'none' || ['absolute', 'fixed'].includes(style.position)) continue;
      const r = box(child);
      if (r.width < 2 || r.height < 2) continue;
      found.push([child, style, r]);
    }
  };
  walk(parent);
  return found;
};
// The layer an element lies in: the nearest box around it that `floating`
// names and the stylesheet lifts out of flow, or null for the page.
const layerOf = (el, floating) => {
  for (let up = el.closest(floating); up; up = up.parentElement?.closest(floating)) {
    if (['absolute', 'fixed'].includes(getComputedStyle(up).position)) return up;
  }
  return null;
};
"""

# The part of a rect held by `el` that a reader sees: cut by `el` and every
# box above it that clips what it holds (overflow, `clip-path`), and null when
# nothing is left or one of them is not drawn at all. An absolutely placed box
# escapes the overflow of every box up to the one it is placed against;
# `clip-path` cuts all a box paints. A `display: contents` box has no box to
# clip with. A box that skips its content (`content-visibility: hidden`, a
# part hidden until found) draws none of what it holds, though a layout query
# still places it, so nothing in it or under it is seen. A rect `el` draws
# around itself (`own`, a ring) is past its own overflow, which clips only
# what it holds.
PAINTED_PART = r"""
const painted = (el, rect, own = false) => {
  let shown = el;
  while (shown.parentElement && getComputedStyle(shown).display === 'contents') shown = shown.parentElement;
  if (!shown.checkVisibility({opacityProperty: true, visibilityProperty: true})) return null;
  let {left, top, right, bottom} = rect;
  const cut = (r) => {
    left = Math.max(left, r.left); right = Math.min(right, r.right);
    top = Math.max(top, r.top); bottom = Math.min(bottom, r.bottom);
  };
  const length = (value, size) => (value.endsWith('%') ? (parseFloat(value) / 100) * size : parseFloat(value)) || 0;
  let placed = null;
  for (let up = el; up && up !== document.documentElement; up = up.parentElement) {
    const style = getComputedStyle(up);
    if (style.contentVisibility === 'hidden') return null;
    if (style.display === 'contents') continue;
    const b = up.getBoundingClientRect();
    const transformed = style.transform !== 'none';
    const holds = placed === null
      || (placed === 'absolute' && (style.position !== 'static' || transformed))
      || (placed === 'fixed' && transformed);
    if (holds) placed = null;
    // Overflow clips what a box holds, and a run of inline text holds nothing.
    if (holds && style.display !== 'inline' && !(own && up === el)) {
      const inner = {left: b.left + up.clientLeft, top: b.top + up.clientTop};
      if (style.overflowX !== 'visible') cut({left: inner.left, right: inner.left + up.clientWidth, top: -Infinity, bottom: Infinity});
      if (style.overflowY !== 'visible') cut({top: inner.top, bottom: inner.top + up.clientHeight, left: -Infinity, right: Infinity});
    }
    if (style.clipPath !== 'none') {
      const inset = /^inset\(([^)]*?)(?:\s+round\b[^)]*)?\)$/.exec(style.clipPath);
      const [t, r = t, bo = t, l = r] = inset ? inset[1].trim().split(/\s+/) : ['0px'];
      cut({left: b.left + length(l, b.width), right: b.right - length(r, b.width),
           top: b.top + length(t, b.height), bottom: b.bottom - length(bo, b.height)});
    }
    if (placed === null && ['absolute', 'fixed'].includes(style.position)) placed = style.position;
    if (right - left <= 0 || bottom - top <= 0) return null;
  }
  return {left, top, right, bottom, width: right - left, height: bottom - top};
};
// The part of the page what `el` holds can be drawn in, read once for all of
// it (each character of a text), and whether a rect meets it: what painted()
// keeps of that rect.
const drawable = (el) => painted(el, {left: -Infinity, top: -Infinity, right: Infinity, bottom: Infinity});
const meets = (r, part) => Boolean(part) && Math.min(r.right, part.right) > Math.max(r.left, part.left) && Math.min(r.bottom, part.bottom) > Math.max(r.top, part.top);
"""

# Whether a text node is drawn: as far as the box it lays out in is.
# `checkVisibility()` is false on a box with no box of its own (`display:
# contents`, as every part of a cell's identifier is), so asked of the text's
# own parent it would skip the text inside one.
TEXT_SHOWN = r"""
const textShown = (node) => {
  let box = node.parentElement;
  while (box.parentElement && getComputedStyle(box).display === 'contents') box = box.parentElement;
  return box.checkVisibility({visibilityProperty: true}) && getComputedStyle(node.parentElement).visibility === 'visible';
};
"""

# Where text is cut: each run of text under `root` drawn past the edge of a
# box that clips what it holds (`overflow: hidden` or `clip`), any box from
# the text up to and including `root` (a cell, a card's box). Measured on the
# text itself (`Range.getClientRects()`, which a layout places whole whatever
# clips it), so a run inside an inline element and one clipped by its cell or
# by a box around a chip are cut as surely as one clipped by its own box. A
# box that scrolls is not cutting: a reader scrolls it. `boxes` are the boxes
# that cut it, innermost first. A cut is `marked` when the reader can see it
# is one: the innermost box that cuts it draws an ellipsis at the cut (its
# `text-overflow` lands only in its own lines, so not past a chip or any box
# between) or clamps its lines (`-webkit-line-clamp` on a `-webkit-box`), and
# no box around that draws no mark of its own cuts that box in turn.
# Text kept from sight on purpose (`unseen`, a decoration hidden from
# assistive technology) is never cut. tables.js's `cutsIn` reads cut the same
# way, to mark a row and title what it cuts.
CUTS = (
    TEXT_SHOWN
    + r"""
const cutRange = document.createRange();
// The boxes a line clamp takes hold in: a `-webkit-box` or
// `-webkit-inline-box`, which Chromium computes, clamped, to be a `flow-root`
// or an `inline-block`.
const CLAMPS = /^(-webkit-box|-webkit-inline-box|flow-root|inline-block)$/;
const cutsIn = (root, unseen) => {
  const found = [];
  const clips = (value) => value === 'hidden' || value === 'clip';
  const past = (rects, up, style) => {
    const b = up.getBoundingClientRect();
    const left = b.left + up.clientLeft;
    const top = b.top + up.clientTop;
    return {
      x: clips(style.overflowX) && rects.some((r) => r.left < left - 1 || r.right > left + up.clientWidth + 1),
      y: clips(style.overflowY) && rects.some((r) => r.top < top - 1 || r.bottom > top + up.clientHeight + 1),
    };
  };
  const walker = document.createTreeWalker(root, NodeFilter.SHOW_TEXT);
  for (let node = walker.nextNode(); node; node = walker.nextNode()) {
    if (!node.data.trim() || node.parentElement.closest(`${unseen}, [aria-hidden=true]`) || !textShown(node)) continue;
    cutRange.selectNodeContents(node);
    const rects = [...cutRange.getClientRects()].filter((r) => r.width > 0 && r.height > 0);
    if (!rects.length) continue;
    const boxes = [];
    let marked = true;
    let marker = null;
    let inLine = true;
    for (let up = node.parentElement; up; up = up.parentElement) {
      const style = getComputedStyle(up);
      if (style.display !== 'inline' && style.display !== 'contents') {
        const cut = past(rects, up, style);
        if (cut.x || cut.y) {
          // A run in a line past a clamp is marked by the clamp's ellipsis
          // however wide it is; a run cut at the side, by an ellipsis in
          // its own line.
          const marks = cut.y
            ? CLAMPS.test(style.display) && parseInt(style.webkitLineClamp, 10) > 0
            : inLine && style.textOverflow === 'ellipsis';
          // A box that draws no mark of its own leaves the cut marked only
          // while the mark inside it stays in sight.
          if (marks) marker = up;
          else if (!marker || Object.values(past([marker.getBoundingClientRect()], up, style)).some(Boolean)) marked = false;
          boxes.push(up);
        }
        inLine = false;
      }
      if (up === root) break;
    }
    if (boxes.length) found.push({node, boxes, marked});
  }
  return found;
};
"""
)

# Each character of an element's text with the line it is drawn on, for the
# rules that judge where text breaks. A rule asking whether a part fits its
# line cannot judge a table cell: the column's width is settled after the
# browser chose where the cell's text breaks, so the line it measures is the
# break's outcome.
LINES = (
    TEXT_SHOWN
    + r"""
const range = document.createRange();
const charsOf = (node) => {
  if (!textShown(node)) return [];
  const out = [];
  for (let i = 0; i < node.length; i++) {
    range.setStart(node, i);
    range.setEnd(node, i + 1);
    const rect = [...range.getClientRects()].find((r) => r.width);
    out.push({ch: node.data[i], top: rect ? Math.round(rect.top) : null, bottom: rect ? rect.bottom : 0, node, at: i});
  }
  return out;
};
const chars = (root) => {
  const out = [];
  const walker = document.createTreeWalker(root, NodeFilter.SHOW_TEXT);
  for (let node = walker.nextNode(); node; node = walker.nextNode()) out.push(...charsOf(node));
  return out;
};
const broke = (list, i) => list[i].top !== null && list[i - 1].top !== null && list[i].top > list[i - 1].top + 1;
"""
)
