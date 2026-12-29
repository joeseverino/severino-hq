"""How a gate shows a page's popovers and judges one: each kind a page holds,
one shown as a reader shows it, then set aside or hidden again."""

from typing import Any

from hq.platform.core.verdicts import signature
from tools.browser.probes.settle import FINISH_TRANSITIONS

# Each popover's kind: its classes and the table and column it sits in. Popovers
# of one kind are drawn by one partial in one place, so one of them stands for
# all, and a pass over them costs a run per kind rather than per record.
POPOVER_KINDS = """() => {
  const tables = [...document.querySelectorAll('table')];
  return [...document.querySelectorAll('[popover]:not([role=tooltip])')].map((popover) => {
    const table = popover.closest('table');
    return [popover.className, tables.indexOf(table), popover.closest('td, th')?.cellIndex ?? -1].join(' ');
  });
}"""


# The popover at a place in the page shown as a reader shows it: the folds and
# popovers that hold its opener opened, the opener brought to the middle of the
# view, then the popover. A popover hung from an anchor is placed against what
# the view leaves room for beside its opener, so one shown with its opener off
# screen has no room on either side and is drawn where no reader sees it.
# What names it in a finding and its shot, and whether it hangs from an anchor;
# nothing for one no reader can show, its opener drawn nowhere.
SHOW_POPOVER = """(place) => {
  const popover = document.querySelectorAll('[popover]:not([role=tooltip])')[place];
  const id = popover.id && CSS.escape(popover.id);
  const opener = id && document.querySelector(
    `[popovertarget="${id}"]:not([popovertargetaction=hide]), [commandfor="${id}"]:is([command=show-popover], [command=toggle-popover])`
  );
  const held = [];
  for (let up = opener?.parentElement; up; up = up.parentElement) {
    if (up.matches('details:not([open]), [popover]:not(:popover-open)')) held.unshift(up);
  }
  const was = {held: [], x: scrollX, y: scrollY};
  const putBack = () => {
    was.held.reverse().forEach((up) => {
      if (up.matches('details')) up.open = false;
      else if (up.matches(':popover-open')) up.hidePopover();
    });
    scrollTo(was.x, was.y);
  };
  try {
    held.forEach((up) => {
      if (up.matches('details')) up.open = true;
      else up.showPopover();
      was.held.push(up);
    });
    if (opener && !opener.getClientRects().length) throw new Error('its opener is drawn nowhere');
    opener?.scrollIntoView({block: 'center', inline: 'nearest'});
    popover.showPopover();
  } catch {
    putBack();
    return null;
  }
  popover.lookPutBack = putBack;
  const placed = getComputedStyle(popover);
  const hung = ![undefined, 'auto', 'none', 'normal'].includes(placed.positionAnchor)
    || ![undefined, 'none', 'normal'].includes(placed.positionArea);
  return [popover.id ? `#${popover.id}` : `popover ${place + 1}`, popover.id || `${place + 1}`, hung];
}"""


# The popover SHOW_POPOVER showed hidden alone, the view and what was opened
# to show it left as they stand, so the page beneath reads as it did with the
# popover shown.
SET_ASIDE = (
    "() => [...document.querySelectorAll('[popover]:not([role=tooltip])')].find((p) => p.lookPutBack)?.hidePopover()"
)


# The popover at a place hidden, and what was opened to show it closed again.
HIDE_POPOVER = """(place) => {
  const popover = document.querySelectorAll('[popover]:not([role=tooltip])')[place];
  if (popover.matches(':popover-open')) popover.hidePopover();
  popover.lookPutBack?.();
  delete popover.lookPutBack;
}"""


class ShowsPopovers:
    """A gate's popovers, each kind shown in turn and judged by what it adds
    to the page beneath it."""

    page: Any

    def each_popover_kind(self, *, anchored=False):
        """Each kind of popover on the page shown on its own in turn, as a
        reader shows one: what names it in a finding and in a shot, and how
        many more of its kind it stands for. Shown all at once they would lie
        over one another, which no reader sees, and where each lands would
        hang on which drew last. ``anchored``, only those hung from an anchor
        in the page (a menu's panel, a filter's choices): a centered one, a
        modal, covers the page by design and is held by the dialog checks."""

        kinds = self.page.evaluate(POPOVER_KINDS)
        judged = set()
        for place, kind in enumerate(kinds):
            if kind in judged:
                continue
            shown = self.page.evaluate(SHOW_POPOVER, place)
            try:
                if shown is None or (anchored and not shown[2]):
                    continue
                judged.add(kind)
                yield tuple(shown[:2]), kinds.count(kind) - 1
            finally:
                if shown is not None:
                    self.page.evaluate(HIDE_POPOVER, place)

    def added_by_each_popover(self, read, *, anchored=False):
        """What ``read`` finds, by check, with one popover of each kind shown
        (``each_popover_kind``), past what it finds with that popover alone
        set aside, the view left where its opener brought it: a sticky bar
        there lies over what scrolled beneath it, which is the page's and
        judged at the top."""

        found = {}
        for (label, _slug), _alike in self.each_popover_kind(anchored=anchored):
            # Finished rather than waited for: a page without script runs no frame.
            self.page.evaluate(FINISH_TRANSITIONS)
            # The page beneath is read only to take from what was found shown.
            if not any((shown := read()).values()):
                continue
            self.page.evaluate(SET_ASIDE)
            beneath = {signature(check, line) for check, lines in read().items() for line in lines}
            for check, lines in shown.items():
                if added := [line for line in lines if signature(check, line) not in beneath]:
                    found[f"{check}, with {label} shown"] = added
        return found
