"""Probes that bring a page to a known state: loaded, drawn, still, and put back as it was."""

from tools.browser.probes import Check, Plant

STYLESHEETS = """() => {
  const links = [...document.querySelectorAll('link[rel="stylesheet"]')];
  const loaded = [...document.styleSheets].filter((sheet) => sheet.href);
  return {links: links.length,
          empty: loaded.filter((sheet) => !sheet.cssRules.length).map((s) => s.href),
          loaded: loaded.length};
}"""

# Every style rule's selector the browser kept, nested rules included. A rule
# whose selector does not parse is dropped whole and silently: the stylesheet
# still loads and nothing reports it.
KEPT_SELECTORS = """(directory) => {
  const sheets = [...document.styleSheets].filter((s) => s.href && new URL(s.href).pathname.includes(directory));
  const found = [];
  const walk = (rules) => {
    for (const rule of rules) {
      if (rule.selectorText !== undefined) found.push(rule.selectorText);
      if (rule.cssRules) walk(rule.cssRules);
    }
  };
  sheets.forEach((sheet) => walk(sheet.cssRules));
  return found;
}"""

# The `@supports` conditions given that the engine says it lacks.
UNSUPPORTED = "(conditions) => conditions.filter((condition) => !CSS.supports(condition))"

# A frame has been drawn and nothing is moving.
SETTLE = "() => new Promise((done) => requestAnimationFrame(() => requestAnimationFrame(done)))"

# Every animation on the page, a specimen's shadow root (the Design page) included.
_MOTIONS = """[document, ...[...document.querySelectorAll('*')].flatMap((el) => el.shadowRoot ?? [])]
  .flatMap((root) => root.getAnimations())"""

# An endless animation never ends, and one on a timeline other than the
# document's (scroll() or view()) moves only as the reader scrolls, so
# neither is waited for.
STILL = f"""() => {_MOTIONS}
  .every((motion) => motion.playState !== 'running' || motion.timeline !== document.timeline
    || motion.effect?.getComputedTiming().iterations === Infinity)"""

# Every face the page asked for has arrived (see _LATE_FACE).
FONTS_READY = "() => document.fonts.ready.then(() => document.fonts.status)"


# Colors transition between palettes, so contrast is measured after the
# transition ends. A color finished on a box starts the transition of what
# inherits it (WebKit), so they are finished until none is left. One on a
# scroll timeline has no end to be brought to.
FINISH_TRANSITIONS = f"""() => {{
  const moving = () => {_MOTIONS}
    .filter((motion) => motion.timeline === document.timeline && motion.playState !== 'finished');
  for (let left = moving(); left.length; left = moving()) {{
    left.forEach((motion) => {{ try {{ motion.finish(); }} catch {{ motion.cancel(); }} }});
  }}
}}"""


def settled(source):
    """``source``, a probe of the colors a page paints, run once every
    transition on the page has finished, so it reads the colors the page
    settles on and never one caught mid-change (a button's fill fading
    while its ink is already drawn). Finished rather than waited for, since
    a page without script runs no frame to wait on."""

    return f"async (arg) => {{ ({FINISH_TRANSITIONS})(); return ({source})(arg); }}"


# Press every one of these a reader can see: one drawn but not offered is not.
PRESS_EVERY_SHOWN = "(controls) => controls.forEach((control) => control.checkVisibility({visibilityProperty: true}) && control.click())"

# What a vendored script draws is not HQ's markup, so the layout rules judge
# the page with it taken out of the box HQ wrote for it, and an empty block as
# tall in its place: the box keeps its own rules and the page its height. The
# script's own tests hold what it draws. Put back by `PUT_BACK`.
STAND_IN = """(selector) => {
  window.hqStandIns = [...document.querySelectorAll(selector)].map((box) => {
    const stand = document.createElement('div');
    stand.style.blockSize = `${box.getBoundingClientRect().height}px`;
    const drawn = document.createDocumentFragment();
    drawn.append(...box.childNodes);
    box.append(stand);
    return [box, stand, drawn];
  });
}"""

PUT_BACK = """() => (window.hqStandIns || []).forEach(([box, stand, drawn]) => {
  stand.remove();
  box.append(drawn);
})"""

# A probe measures some things on a copy it puts in place and takes away
# again (a pill's one-line twin, a field's edge, a stand-in). A page script
# that answers a change in its tree would reshape the page as it is read:
# tables.js fits a region again when what it holds changes. Every page's
# MutationObserver is made deaf while a trip of probes runs (`hushed`), so the
# probes judge the page as a reader has it. The probes still see their own
# changes, since only the page's observers miss the records.
_HUSH = "Symbol.for('hq.probing')"

DEAF_WHILE_PROBED = f"""(() => {{
  const Heard = window.MutationObserver;
  window.MutationObserver = class MutationObserver extends Heard {{
    constructor(callback) {{
      super((records, observer) => {{ if (!globalThis[{_HUSH}]) callback.call(observer, records, observer); }});
    }}
  }};
}})();"""


def hushed(trip):
    """``trip``, an async function of its args, run with the page's observers
    deaf. The records its probes make are delivered in the microtask after
    each change, so one more turn before the hush lifts lets the last go by."""

    return f"""async (args) => {{
  globalThis[{_HUSH}] = true;
  try {{ return await ({trip})(args); }}
  finally {{ await null; globalThis[{_HUSH}] = false; }}
}}"""


def _unloaded(sheets):
    """What kept a page from its styles: no sheet linked, a sheet that never
    loaded, a sheet that loaded with no rules."""

    found = [] if sheets["links"] else ["no stylesheet linked"]
    if sheets["loaded"] != sheets["links"]:
        found.append(f"{sheets['loaded']} of {sheets['links']} stylesheets loaded")
    return found + [f"{href} loaded empty" for href in sheets["empty"]]


# The survey checks these probes answer (`probes/__init__.py`).
CHECKS = {
    "stylesheets": Check(
        STYLESHEETS,
        findings=_unloaded,
        reader_sees="a page drawn without its styles",
        # Disabled, it is never asked for, as one that failed never arrives.
        plants=(Plant('<link rel="stylesheet" href="/example.css" disabled>', finds=("stylesheets loaded",)),),
    )
}
