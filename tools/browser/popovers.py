"""The scripts a gate shows a page's popovers with: each kind a page holds, one
shown as a reader shows it, then set aside or hidden again."""

# Each popover's kind: its classes and the table and column it sits in. Popovers
# of one kind are drawn by one partial in one place, so one of them stands for
# all, and a pass over them costs a run per kind rather than per record.
POPOVER_KINDS = """() => {
  const tables = [...document.querySelectorAll('table')];
  return [...document.querySelectorAll('[popover]')].map((popover) => {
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
  const popover = document.querySelectorAll('[popover]')[place];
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
SET_ASIDE = "() => [...document.querySelectorAll('[popover]')].find((p) => p.lookPutBack)?.hidePopover()"


# The popover at a place hidden, and what was opened to show it closed again.
HIDE_POPOVER = """(place) => {
  const popover = document.querySelectorAll('[popover]')[place];
  if (popover.matches(':popover-open')) popover.hidePopover();
  popover.lookPutBack?.();
  delete popover.lookPutBack;
}"""
