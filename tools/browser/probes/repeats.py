"""Probes of what a page says twice: a value drawn in two places of its main
region, where the part that owns it says it once and the others leave it out."""

from hq.platform.core.tests.browser.selectors import SELECTORS
from tools.browser.probes import Check, Example, Plant, Role
from tools.browser.probes.describe import DESCRIBE, TEXT_SHOWN

# A value is a phrase a reader takes as one fact (the words between two dots
# of a line, holding a digit: "Up 12 days", an address) or a name inside one
# that holds a letter and a digit (a commit, a machine). A bare count ("3
# checks") is each part's own tally, never a fact restated. A table's column, a
# heading or label, a control and code shown whole lay a value out rather
# than say it again, so none of them is read.
VALUES_DRAWN_TWICE = (
    "(unseen) => {"
    + DESCRIBE
    + TEXT_SHOWN
    + r"""
  const main = document.querySelector('main');
  if (!main) return [];
  const APART = `table, h1, h2, h3, h4, h5, h6, dt, th, label, legend, button, select, nav, pre, [aria-hidden=true], ${unseen}`;
  const COUNT = /^\d[\d,.]*\s+\D+$/;
  const NAME = /^(?=.*\p{L})(?=.*\d)[\p{L}\d][\p{L}\d.:_\/-]{4,}$/u;
  // The element that carries a run of words: past the boxes a value is cut
  // into where it may break (application/line_breaks.py's).
  const carrier = (node) => {
    let el = node.parentElement;
    while (el !== main && el.matches('.token, .whole, .part, .joined, .seam, .mark')) el = el.parentElement;
    return el;
  };
  // Each run of words, by the element that carries it: text an element
  // inside parts, so "Runs <code>abc1234</code>" is two runs.
  const runs = [];
  let last = null;
  const walker = document.createTreeWalker(main, NodeFilter.SHOW_TEXT);
  for (let node = walker.nextNode(); node; node = walker.nextNode()) {
    const el = carrier(node);
    if (el === last) runs[runs.length - 1][1] += node.data;
    else runs.push([el, node.data, node]);
    last = el;
  }
  const places = new Map();
  for (const [el, words, node] of runs) {
    if (!words.trim() || el.closest(APART) || !textShown(node)) continue;
    for (const part of words.split('·')) {
      const phrase = part.replace(/[›→↗]/g, '').replace(/\s+/g, ' ').trim();
      if (phrase.length < 4 || !/\d/.test(phrase)) continue;
      const values = new Set(COUNT.test(phrase) ? [] : [phrase]);
      for (const word of phrase.split(' ')) {
        const name = word.replace(/^[("“]+|[)"”.,:;]+$/g, '');
        if (NAME.test(name)) values.add(name);
      }
      for (const value of values) places.set(value, (places.get(value) ?? new Set()).add(el));
    }
  }
  return [...places].filter(([, at]) => at.size > 1).map(
    ([value, at]) => `"${value}" drawn ${at.size} times: ${[...at].slice(0, 4).map(describe).join(', ')}`,
  );
}"""
)


# The survey checks these probes answer (`probes/__init__.py`).
CHECKS = {
    "values drawn twice": Check(
        (VALUES_DRAWN_TWICE, SELECTORS["unseen"]),
        role=Role.REPORT,
        reader_sees="one fact said again in another part of the page",
        plants=(
            Plant(
                "<p>Runs <code>abc1234</code></p><ul><li><code>abc1234</code></li><li>Up 12 days</li></ul>"
                "<p>Container example · Up 12 days</p><p>example-host-01: a problem</p><p>On example-host-01</p>",
                finds=('"abc1234" drawn 2 times', '"Up 12 days" drawn 2 times', '"example-host-01" drawn 2 times'),
            ),
        ),
        clear=(
            Example(
                "<table><tr><td>Done 12</td></tr><tr><td>Done 12</td></tr></table>"
                "<p>3 checks</p><p>3 checks</p><dl><dt>Port 8080</dt><dd>Port 8080</dd></dl>"
                "<h2>Release 2</h2><p>Release 2 is out</p><p>Example once 42</p>"
            ),
        ),
    ),
}
