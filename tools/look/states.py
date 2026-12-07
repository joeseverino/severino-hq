"""Each state a look draws a page in beyond its first load: every popover, tag,
dialog and fold opened, each shot in bands, and what a probe or script read
there kept beside the shot."""

import functools
import json
import re
from collections.abc import Callable
from http import HTTPStatus
from pathlib import Path
from urllib.parse import urlsplit

lazy from playwright.sync_api import Error as BrowserError

from hq.platform.core.stalls import stall_watch
from hq.platform.core.tests.browser.selectors import SELECTORS
from hq.platform.core.tests.test_browser_fixtures import PAGES
from tools.browser.estate import ExampleEstateBrowserTests
from tools.browser.layout import LayoutBrowserTests
from tools.browser.popovers import SET_ASIDE
from tools.browser.shots import TALLEST, extent_of, shoot_page
from tools.browser.survey import (
    BUSY,
    CLOSE_OPENED,
    open_every_fold,
)
from tools.browser.widths import DENSE, ENTRY, LIST, SCRIPTED, SCRIPTED_ENTRY, UNSCRIPTED, Judged
from tools.look.asked import _asked, _shown, this_run
from tools.look.demo import is_demo
from tools.look.posts import is_post, posted
from tools.look.reference import (
    OpenedTag,
    open_tag,
    opened_operation,
    opened_walk,
    served_document,
)
from tools.look.report import (
    Found,
    Measured,
    beside,
    unmatched,
)
from tools.look.tables import COLUMNS, columns_line
from tools.task import is_estate

# The catalog builds its entries from the shared parts' constructors as it is
# imported, so a base whose constructors this tree's catalog does not fit still
# looks at every other page: it is read only for a name nothing else is.
# A composed look's base composes the set its commit can load, picked there.
# A run the gate sent to its second machine is told so.

# dev:look runs perf in its share, and perf declares what it draws.

# Who the estate's pages are asked as, by --as: its owner by default, or the
# viewer the estate holds, whose refusal (a 403, an offer withheld) is looked at.
VIEWER = "viewer"


# The rows a reader opens: the folds first, then each row on its own.
_FOLD_TOGGLES = "main button[data-fold-toggle]"


ROW_TOGGLES = "main button[data-row-toggle]:not([data-fold-toggle])"


_PRESS_SHOWN = "(toggles) => document.querySelectorAll(toggles).forEach((t) => t.checkVisibility() && t.click())"


# The page's extent once it has held still for three polls running: a shot
# and its bands are cut from one reading, so a page still laying itself out
# (a viewer drawing what nears the view) would leave a band outside the image.
# Each shot keeps its own count, by the shot's name.
_EXTENT_HELD = """(shot) => {
  const now = [document.documentElement.scrollWidth, document.documentElement.scrollHeight];
  const held = (window.lookExtent ??= {});
  const last = held[shot] ?? {now: [], runs: 0};
  held[shot] = {now, runs: String(last.now) === String(now) ? last.runs + 1 : 0};
  return held[shot].runs >= 3 && now;
}"""


_EXTENT_POLL = 100


# Every dialog the page declares, by the id after `modal-` (partials/_modal.html).
_DIALOGS = """() => [...document.querySelectorAll('dialog.modal[id^="modal-"]')].map((dialog) => dialog.id.slice(6))"""


# Which of a dialog's openers a reader can press, as its place among them: one
# shown, or one inside closed menus they open first, by their summaries. The
# menus opened are kept to close once the dialog is done; -1 for none.
_REACH = """(openers) => {
  window.lookReached = [];
  const all = [...document.querySelectorAll(openers)];
  const shown = all.findIndex((opener) => opener.checkVisibility());
  if (shown >= 0) return shown;
  for (const [place, opener] of all.entries()) {
    const closed = [];
    for (let menu = opener.closest('details:not([open])'); menu; menu = menu.parentElement.closest('details:not([open])')) {
      closed.unshift(menu);
    }
    const opened = [];
    for (const menu of closed) {
      const summary = menu.querySelector(':scope > summary');
      if (!summary?.checkVisibility()) break;
      summary.click();
      opened.push(summary);
    }
    if (opened.length && opener.checkVisibility()) {
      window.lookReached = opened;
      return place;
    }
    opened.reverse().forEach((summary) => summary.click());
  }
  return -1;
}"""


_LEAVE = "() => window.lookReached.reverse().forEach((summary) => summary.closest('details').open && summary.click())"


# The dialog open, and no region in it waiting on its answer.
_DIALOG_READY = """([id, busy]) => {
  const dialog = document.getElementById(`modal-${id}`);
  return dialog.open && !dialog.querySelector(busy);
}"""


# Where the window is scrolled, and the window put back there.
_WINDOW_AT = "() => [window.scrollX, window.scrollY]"


_WINDOW_TO = "([x, y]) => window.scrollTo(x, y)"


_DIALOG_CLOSED = "(id) => !document.getElementById(`modal-${id}`).open"


# How far a dialog scrolls within itself, and a place to scroll it to.
_DIALOG_EXTENT = (
    "(id) => { const d = document.getElementById(`modal-${id}`); return [d.scrollHeight, d.clientHeight]; }"
)


_DIALOG_SCROLL = "([id, top]) => { document.getElementById(`modal-${id}`).scrollTop = top; }"


def _probed(where: str, width: int, probe: str, outcome) -> str:
    """What ``--probe`` found on one shot: each finding on a line of its own
    under the page, the width and the probe, anything else it returns as
    ``--eval``'s value reads, or what it threw."""

    returned, value = outcome
    head = f"{where} at {width}, {probe}"
    if not returned:
        return f"{head} threw ({(str(value).splitlines() or [''])[0]})"
    if isinstance(value, list) and all(isinstance(line, str) for line in value):
        said = [f"{head}: {len(value) or 'nothing'} found", *value]
    else:
        said = [f"{head} returned:", *json.dumps(value, indent=2, ensure_ascii=False).splitlines()]
    return "\n".join([said[0], *(f"  {line}" for line in said[1:])])


def _evaluated(page: str, width: int, value) -> str:
    """What ``--eval`` returned on one page at one width: text as it is,
    anything else as indented JSON, under the page and width."""

    said = value if isinstance(value, str) else json.dumps(value, indent=2, ensure_ascii=False)
    return f"{page} at {width}:\n" + "\n".join(f"  {line}" for line in said.splitlines() or [""])


def _bands(height: int, band: int) -> list[tuple[int, int]]:
    """Where a page ``height`` tall is cut into bands ``band`` tall, as each
    band's top and height, top to bottom: none for a page one band holds."""

    if height <= band:
        return []
    return [(top, min(band, height - top)) for top in range(0, height, band)]


# A shot file by its name, and the part of the page it holds, as its top and height.
type Band = tuple[str, float, float]


# What stands for an element ``--eval``'s script returned, by its place among
# them, until its box is read once the shot is taken.
_ELEMENT = "dev:look element"


# The script's value with each element in it, at any depth of arrays and
# plain objects, kept in the page and stood for by its place.
_RETURNED = """([value, marker]) => {
  const returned = (window.lookReturned = []);
  const made = new Map();
  const walk = (item) => {
    if (item instanceof Element) return {[marker]: returned.push(item) - 1};
    if (item instanceof NodeList || item instanceof HTMLCollection) item = [...item];
    if (item === null || typeof item !== 'object') return item;
    if (made.has(item)) return made.get(item);
    if (Array.isArray(item)) {
      const out = [];
      made.set(item, out);
      item.forEach((each) => out.push(walk(each)));
      return out;
    }
    if (Object.getPrototypeOf(item) !== Object.prototype) return item;
    const out = {};
    made.set(item, out);
    Object.entries(item).forEach(([key, each]) => { out[key] = walk(each); });
    return out;
  };
  return walk(value);
}"""


# Each element kept, named, with its box from the top of what ``frame``
# scrolls, or the page's without one, and whether a reader sees it at all.
_RETURNED_BOXES = """(frame) => {
  const scroller = frame && document.querySelector(frame);
  const origin = scroller
    ? scroller.getBoundingClientRect().top + scroller.clientTop - scroller.scrollTop
    : -window.scrollY;
  return (window.lookReturned ?? []).map((el) => {
    const box = el.getBoundingClientRect();
    const classes = [...el.classList].slice(0, 2).map((name) => `.${name}`).join('');
    return {
      named: `${el.localName}${el.id ? `#${el.id}` : ''}${classes}`,
      top: box.top - origin,
      bottom: box.bottom - origin,
      shown: el.checkVisibility(),
    };
  });
}"""


# The box of the operation whose id in the viewer ends with ``suffix``
# (`/<METHOD><path>`), from the top of the page, as the returned elements'.
_OPERATION_BOX = """([root, suffix]) => [...document.querySelector(root).querySelectorAll('[id*="/tag/"]')]
  .filter((el) => el.id.endsWith(suffix)).slice(0, 1).map((el) => {
    const box = el.getBoundingClientRect();
    return {top: box.top + window.scrollY, bottom: box.bottom + window.scrollY, shown: el.checkVisibility()};
  })"""


# The part of the page the window shows, as its top and height.
_WINDOW_SHOWS = "() => [window.scrollY, window.innerHeight]"


def _shown_in(box: dict, bands: list[Band]) -> str:
    """Which of the shot files ``bands`` names show ``box``: the one, or the
    first and last of those it spans."""

    if not box["shown"]:
        return "not shown"
    top, bottom = box["top"], max(box["bottom"], box["top"] + 1)
    files = [file for file, at, tall in bands if top < at + tall and bottom > at]
    if not files:
        return "in no shot, outside what they hold"
    return f"in {files[0]}" + (f" to {files[-1]}" if len(files) > 1 else "")


def _placed(value, boxes: Callable[[], list[dict]], bands: list[Band]):
    """``value`` with each element the script returned said as what it is
    and the shot file that shows it, ``boxes`` read from the page only when
    there is one."""

    if isinstance(value, dict):
        if set(value) == {_ELEMENT}:
            box = boxes()[value[_ELEMENT]]
            return f"{box['named']}, {_shown_in(box, bands)}"
        return {key: _placed(item, boxes, bands) for key, item in value.items()}
    if isinstance(value, list):
        return [_placed(item, boxes, bands) for item in value]
    return value


def _address(url: str) -> str:
    """A URL's path and query: where it is on whichever origin."""

    parts = urlsplit(url)
    return parts.path + (f"?{parts.query}" if parts.query else "")


def _slug(name: str) -> str:
    return re.sub(r"[^A-Za-z0-9._-]+", "-", name).strip("-")


def _shot(name: str, width: int, part: str = "") -> Path:
    """Where the shot of ``name`` at ``width`` goes, or of a ``part`` of it
    open, such as ``dialog-<id>`` or ``popover-<id>``."""

    shot = this_run() / f"{_slug(name)}-{width}.png"
    return shot.with_name(f"{shot.stem}.{_slug(part)}.png") if part else shot


def _with(shows: str, bands: int) -> str:
    """What a shot shows, and the bands cut from it beside it."""

    return ", ".join(filter(None, [shows, f"{bands} bands beside it (.band-NN.png)" if bands else ""]))


class States(LayoutBrowserTests, ExampleEstateBrowserTests):
    """The states of a page a look opens and shoots, for ``Look``."""

    # Set by Look as it is asked (`asked_for`) and as each page is looked at.
    # Whether the run takes its screenshots, as ``asked_for`` decides.
    shooting = True
    # The catalog entries asked, judged as the catalog's gate judges them (``judged_as``).
    entries: frozenset[str] = frozenset()
    # The lists asked, filled with the longest values their models hold (``judged_as``).
    lists: tuple[str, ...] = ()
    base: Found | None
    base_measured: Measured
    # The probe --probe names, its source, and the argument --arg gives it.
    probe = probe_source = ""
    probe_arg: object = None
    # Each estate address answered, with its status and any speculation refusal.
    answered: dict[str, tuple[int, str]]
    # What was measured and judged on each page at each width, and each page's answer when it was not drawn.
    measured: Measured
    judged_at: dict[tuple[str, int], None]
    unanswered_pages: dict[str, int | None]
    # Each shot taken of the page this run looks at, with what it shows.
    shots: list[tuple[str, str]]
    # The dialogs --dialog names, and the script --eval runs on each page.
    dialogs: list[str]
    script: str

    def with_each_popover(self, name, width, rule, *, anchored=False) -> list[str]:
        """What ``rule`` finds with one popover of each kind shown
        (``each_popover_kind``), only those hung from an anchor when
        ``anchored``, past what it finds with that popover alone set aside,
        the view where its opener brought it, as the gate judges it
        (``added_by_each_popover``)."""

        found = []
        for (label, slug), alike in self.each_popover_kind(anchored=anchored):
            self.settle()
            named = f"{label} and {alike} like it" if alike else label
            shows = f"with {named} shown"
            self.take_shot(
                name, width, functools.partial(self.shoot_popover, name, width, slug, shows), f"popover-{slug}", shows
            )
            said = self.judged(name, width, rule)
            self.page.evaluate(SET_ASIDE)
            beneath = self.judged(name, width, rule)
            # A finding names what was shown and leaves the path to the shot
            # line beside it, since a base's shots lie elsewhere and a finding
            # is matched with the base's by its words.
            found += [f"with {named} shown: {line}" for line in unmatched(said, beneath)]
        return found

    def with_each_tag_opened(self, name, width, rule, beneath) -> list[str]:
        """The API reference with each of its tags opened in turn, on a page
        of its own (``<page>-<width>.open-<tag>.png``), and what ``rule``
        finds there past what it finds on the page ``beneath``. Its viewer
        opens with buttons rather than ``details``, and the whole of it opened
        is more page than a browser shoots, so a tag is opened at a time, each
        schema where the walk first meets it (``opened_walk``)."""

        found = []
        for opened in opened_walk(served_document(self.page)):
            stall_watch.mark(f"dev:look {name} at {width} with {opened.label} opened")
            self.open(name, width)
            undrawn = open_tag(self.page, opened)
            self.settle()
            shows = f"with {opened.label} opened"
            part = f"open-{opened.name}"
            self.take_shot(name, width, functools.partial(self.screenshot, name, width, part, shows), part, shows)
            said = [f"the viewer drew nothing for {', '.join(undrawn)}"] if undrawn else []
            said += self.judged(name, width, rule) if rule else []
            found += [f"{shows}: {line}" for line in unmatched(said, beneath)]
        return found

    def shoot_popover(self, name, width, popover, shows) -> list[Band]:
        """The window with ``popover`` shown (``<page>-<width>.popover-<id>.png``),
        where it sits, which ``shows`` says; the part of the page it holds."""

        shot = _shot(name, width, f"popover-{popover}")
        self.page.screenshot(path=shot, animations="disabled")
        self.shots.append((_shown(shot), shows))
        top, tall = self.page.evaluate(_WINDOW_SHOWS)
        return [(shot.name, top, tall)]

    def with_each_dialog(self, name, width, rule, beneath) -> list[str]:
        """Each dialog ``--dialog`` names, or every one the page declares for
        ``all``, opened as a reader opens it and shot
        (``<page>-<width>.dialog-<id>.png``), with ``--eval`` run and what
        ``rule`` finds past what it finds on the page ``beneath``."""

        asked = self.dialogs
        if not asked:
            return []
        declared = self.page.evaluate(_DIALOGS)
        found = []
        for dialog in declared if asked == ["all"] else asked:
            if dialog not in declared:
                print(
                    f"{name} at {width}: no dialog {dialog!r}; it declares {', '.join(declared) or 'none'}", flush=True
                )
                continue
            stall_watch.mark(f"dev:look {name} at {width} with #modal-{dialog} open")
            if not self.open_dialog(name, width, dialog):
                continue
            self.take_shot(
                name,
                width,
                functools.partial(self.shoot_dialog, name, width, dialog),
                f"dialog-{dialog}",
                f"with #modal-{dialog} open",
                frame=f"#modal-{dialog}",
            )
            if rule:
                said = self.judged(name, width, rule)
                found += [f"with #modal-{dialog} open: {line}" for line in unmatched(said, beneath)]
            self.close_dialog(dialog)
        return found

    def open_dialog(self, name, width, dialog) -> bool:
        """``dialog`` opened by pressing a control that opens it, after the
        menus that hold it, and its parts loaded; with ``--open``, every
        disclosure in it open too. The page's own wiring opens it, so that is
        looked at as well. Whether it opened."""

        openers = self.css(SELECTORS["dialog_opener"].format(id=dialog))
        place = self.page.evaluate(_REACH, openers)
        if place < 0:
            print(f"{name} at {width}: no control a reader can reach opens dialog {dialog!r}", flush=True)
            return False
        at = self.page.evaluate(_WINDOW_AT)
        self.page.locator(openers).nth(place).click()
        try:
            self.page.wait_for_function(_DIALOG_READY, arg=[dialog, BUSY])
            # The page beneath as it was judged on its own: the press scrolled
            # the opener into view and left the pointer on it, hovered.
            self.page.evaluate(_WINDOW_TO, at)
            self.page.mouse.move(0, 0)
        except BrowserError as waited:
            print(
                f"{name} at {width}: dialog {dialog!r} did not open loaded ({str(waited).splitlines()[0]})", flush=True
            )
            self.close_dialog(dialog)
            return False
        self.settle()
        if _asked().switch("open"):
            self.open_everything(name, width)
        return True

    def shoot_dialog(self, name, width, dialog) -> list[Band]:
        """The window with ``dialog`` open and, when it scrolls within itself,
        the same scrolled down a band at a time, overlapping so a sticky head
        hides nothing (``.band-01.png``); the part of the dialog each holds,
        from the top of what it scrolls."""

        shot = _shot(name, width, f"dialog-{dialog}")
        self.page.screenshot(path=shot, animations="disabled")
        tall, band = self.page.evaluate(_DIALOG_EXTENT, dialog)
        tops = [*range(0, tall - band, band * 3 // 4), tall - band] if tall > band else []
        bands: list[Band] = [(shot.name, 0, band)]
        for number, top in enumerate(tops, start=1):
            self.page.evaluate(_DIALOG_SCROLL, [dialog, top])
            cut = shot.with_name(f"{shot.stem}.band-{number:02}.png")
            self.page.screenshot(path=cut, animations="disabled")
            bands.append((cut.name, top, band))
        if tops:
            self.page.evaluate(_DIALOG_SCROLL, [dialog, 0])
        self.shots.append((_shown(shot), _with(f"#modal-{dialog} open", len(tops))))
        # Cut in bands, a part is named by its band, as a page's is.
        return bands[1:] or bands

    def close_dialog(self, dialog):
        """``dialog`` closed with Escape, and the menus opened to reach it
        closed again, so the next is opened from the page as it was."""

        if not self.page.evaluate(_DIALOG_CLOSED, dialog):
            self.page.keyboard.press("Escape")
            self.page.wait_for_function(_DIALOG_CLOSED, arg=dialog)
        self.page.evaluate(_LEAVE)
        self.settle()

    def refused(self, name, width) -> str:
        """Why ``name`` at ``width`` is not a page to look at, if it is not."""

        self.open(name, width)
        # A named POST's page is its refusal, so it answers that refusal's
        # status; so does a page the viewer is refused.
        # Only a served page has an answer recorded: a part draws without one.
        served = is_estate(name) or is_demo(name) or is_post(name)
        said = self.answered.get(_address(self.page.url), (None, "")) if served else (None, "")
        expected = posted(name).status if is_post(name) else 200
        if _asked().text("as") == VIEWER and said == (HTTPStatus.FORBIDDEN, ""):
            expected = HTTPStatus.FORBIDDEN
        if served and said != (expected, ""):
            status, refusal = said
            if status != expected:
                self.unanswered_pages[name] = status
            return f"answered {status}{f', refused as a guess ({refusal})' if refusal else ''}, not looked at"
        if not self.page.locator("main").count():
            return "not a page of HQ's (no main), not looked at"
        return ""

    def draw_as_asked(self, name, width):
        """The page with ``--open`` and ``--expand`` done; ``open`` laid ``--css`` over it."""

        if _asked().switch("open"):
            self.open_everything(name, width)
        if _asked().switch("expand"):
            self.expand_rows()

    def open_operation(self, name, width) -> OpenedTag:
        """The operation ``--operation`` names opened on the reference as a
        reader opens it: its tag shown, and its body and every response
        opened with each property in them. An operation's own anchor would
        land on the reference's introduction, and its parts stay closed."""

        try:
            opened = opened_operation(served_document(self.page), _asked().text("operation"))
        except LookupError as unknown:
            raise AssertionError(f"--operation: {unknown}") from None
        if undrawn := open_tag(self.page, opened):
            print(f"{name} at {width}: the viewer drew nothing for {', '.join(undrawn)}", flush=True)
        self.settle()
        return opened

    def say_where(self, opened, bands):
        """The shot of ``opened`` captioned with the files that show it."""

        method, path = opened.name.split(" ", 1)
        boxes = self.page.evaluate(_OPERATION_BOX, self.css([SELECTORS["reference"], f"/{method}{path}"]))
        shown = _shown_in(boxes[0], bands) if boxes else "not drawn by the viewer"
        path, caption = self.shots[-1]
        self.shots[-1] = (path, f"{caption}, {opened.name} {shown}")

    def expand_rows(self):
        """Every row a reader can open, opened: only the toggles a reader can
        press, since one a row does not offer is drawn but not shown. A fold
        first, and once the page has marked the rows it shows, so each of them
        shows its own toggle before those are pressed. Settled last, so
        ``--eval`` reads the rows as the screenshot shows them."""

        self.as_a_reader(_PRESS_SHOWN, _FOLD_TOGGLES)
        self.settle()
        self.as_a_reader(_PRESS_SHOWN, ROW_TOGGLES)
        self.settle()

    def open_everything(self, name, width) -> int:
        """Every disclosure open, nested ones and those a region brings in
        once it has answered (``open_every_fold``), and how many it opened.
        What kept it short is said, and the page is looked at as it stands."""

        opened, short = open_every_fold(self)
        if short:
            print(f"{name} at {width}: opening every fold stopped short: {short}", flush=True)
        return opened

    def with_every_fold_open(self, name, width, rule, beneath) -> list[str]:
        """What the survey finds with every fold open, past what it finds on
        the page ``beneath``, wherever the page's gate judges it so
        (``Judged.opened``) or ``--open-folds`` asks, shot so (``.folds-open``)
        when the run shoots, and with each popover hung from an anchor shown
        among them at the widths its gate shows one (``Judged.popovers_at``);
        the folds closed again after, so a dialog is opened from the page as
        it loaded. A page with no fold closed is not judged twice."""

        if rule != "survey":
            return []
        judged = self.judged_as(name)
        if not (judged.opened or _asked().switch("open_folds")):
            return []
        found: list[str] = []
        if opened := self.open_everything(name, width):
            stall_watch.mark(f"dev:look {name} at {width} with every fold open")
            shows = "with every fold open"
            part = "folds-open"
            self.take_shot(name, width, functools.partial(self.screenshot, name, width, part, shows), part, shows)
            found = [f"{shows}: {line}" for line in unmatched(self.judged(name, width, rule), beneath)]
        # --open has shown one popover of every kind already.
        if width in judged.popovers_at and not _asked().switch("open"):
            found += self.with_each_popover(name, width, rule, anchored=True)
        if opened:
            self.page.evaluate(CLOSE_OPENED)
            self.settle()
        return found

    def screenshot(self, name, width, part="", shows="") -> list[Band]:
        """The whole page, or a ``part`` of it open that ``shows`` says, and,
        when it is taller than the window, the same cut into window-sized
        bands beside it (``in_bands``). Shot once its extent holds still; one
        that never does is shot and cut from one reading of it, and the shot
        says so. The part of the page each file holds: its bands, or the
        shot when it has none."""

        shot = _shot(name, width, part)
        # A page without script polls once and never again, and has nothing
        # that could move it, so its extent is read once.
        if not self.runs_script:
            return self.in_bands(shot, extent_of(self.page), shows)
        try:
            held = self.page.wait_for_function(_EXTENT_HELD, arg=shot.name, polling=_EXTENT_POLL)
            wide, tall = held.json_value()
        except BrowserError as moving:
            wide, tall = extent_of(self.page)
            shows = ", ".join(filter(None, [shows, f"its height never held still ({str(moving).splitlines()[0]})"]))
        return self.in_bands(shot, (wide, tall), shows)

    def in_bands(self, shot, extent, shows) -> list[Band]:
        """The page shot whole at ``shot`` and, when it is taller than the
        window, cut into window-sized bands beside it to the page's end, so
        each can be read at once, the whole shot to ``TALLEST`` at most
        (``shoot_page``), all from the one ``extent``. A page that moved past that extent ends its bands where
        it went, and the shot says so. The part of the page each file holds."""

        wide, tall = extent
        cut = shoot_page(self.page, shot, extent=extent, animations="disabled")
        said = [shows, cut]
        files: list[Band] = []
        # Shots only compared (`changed`) are read side by side whole, so they are cut into no bands.
        cuts = [] if _asked().switch("only_shots") else _bands(tall, self.page.viewport_size["height"])
        for number, band in enumerate(cuts, start=1):
            path = shot.with_name(f"{shot.stem}.band-{number:02}.png")
            try:
                shoot_page(self.page, path, extent=(wide, tall), band=band, animations="disabled")
            except BrowserError as moved:
                said.append(f"its bands end at {band[0]} px, where it moved ({str(moved).splitlines()[0]})")
                break
            files.append((path.name, *band))
        self.shots.append((_shown(shot), _with(", ".join(filter(None, said)), len(files))))
        return files or [(shot.name, 0, min(tall, TALLEST))]

    def shoot_failure(self, name, width, said) -> list[str]:
        """``said`` as the finding, with the page as it stands kept beside the
        screenshots (``.failed.png``), in bands as any shot is, and its path printed."""

        path = _shot(name, width).with_suffix(".failed.png")
        try:
            self.in_bands(path, extent_of(self.page), "as it failed")
        except BrowserError as broke:
            print(f"{name} at {width}: {said}; no screenshot ({str(broke).splitlines()[0]})", flush=True)
        return [said]

    def beside_base(self, name, width, kind, said) -> str:
        """What was measured here, with the base's numbers beside it when
        there is a base."""

        if self.base is None:
            return said
        return beside(_asked().text("base"), said, self.base_measured.get((name, width), {}).get(kind))

    def measure_columns(self, name, width):
        """Every table's column widths here, printed and kept beside the
        screenshot (``.columns.txt``): why a column is starved or a table
        overflows, in numbers."""

        said = "\n".join(columns_line(name, width, table) for table in self.page.evaluate(COLUMNS))
        said = said or f"{name} at {width}: (no tables)"
        shot = _shot(name, width)
        shot.with_name(shot.stem + ".columns.txt").write_text(said + "\n", encoding="utf-8")
        self.measured.setdefault((name, width), {})["columns"] = said
        print(self.beside_base(name, width, "columns", said), flush=True)

    def evaluate_script(self, where, width) -> tuple[str, object]:
        """``--eval``'s script run on the page as it stands: what it threw, as
        a line under ``where``, or what it returned, each element in it kept
        in the page to be measured once the shot is taken."""

        try:
            # A handle, so an element the script returns stays the page's.
            handle = self.page.evaluate_handle(self.script)
            returned = self.page.evaluate(_RETURNED, [handle, _ELEMENT])
            handle.dispose()
        except BrowserError as broke:
            return f"{where} at {width}: --eval threw ({str(broke).splitlines()[0]})", None
        return "", returned

    def take_shot(self, name, width, take, state="", shows="", frame=None) -> list[Band]:
        """One shot ``take`` takes, with ``--eval``'s script run first on the
        page it shoots, ``state`` that shot's suffix and ``shows`` what it
        shows, and what the script returns printed and kept beside it
        (``.eval.txt``): a computed style or an ancestor chain read in one
        command. An element it returns is said as the shot file that shows
        it, the band where the shot is cut in bands (``take`` says what each
        holds, from the top of ``frame``'s scrolled content, or the page's).
        The page is settled after the script, so the shot draws what it
        changed. One that throws says so and the look goes on. ``--probe``
        reads the page the shot drew. What ``take`` said each file holds; a
        run that takes no shots (``shooting``) runs only ``--probe``."""

        where = f"{name} {shows}" if shows else name
        if not self.shooting:
            if self.probe:
                self.probe_beside(name, width, state, where)
            return []
        threw, returned = self.evaluate_script(where, width) if self.script else ("", None)
        if self.script:
            self.settle()
        bands = take()
        if self.script:
            boxes = functools.cache(lambda: self.page.evaluate(_RETURNED_BOXES, frame))
            said = threw or _evaluated(where, width, _placed(returned, boxes, bands))
            self.keep_beside(name, width, state, "eval", said)
        if self.probe:
            self.probe_beside(name, width, state, where)
        return bands

    def probe_beside(self, name, width, state, where):
        """``--probe`` run on the page as it stands, and what it said kept beside the shot."""

        [outcome] = self.outcomes([(self.probe_source, self.probe_arg)])
        self.keep_beside(name, width, state, "probe", _probed(where, width, self.probe, outcome))

    def keep_beside(self, name, width, state, kind, said):
        """What ``--eval`` or ``--probe`` said of one shot, printed with the
        base's beside it and kept beside the shot (``.eval.txt``, ``.probe.txt``)."""

        shot = _shot(name, width, state)
        shot.with_name(f"{shot.stem}.{kind}.txt").write_text(said + "\n", encoding="utf-8")
        kind = f"{kind} {state}" if state else kind
        self.measured.setdefault((name, width), {})[kind] = said
        print(self.beside_base(name, width, kind, said), flush=True)

    def judged_as(self, name) -> Judged:
        """How the gate that reads ``name`` judges it, as drawn here, with
        script unless ``--no-script``: a catalog entry, a page without script,
        a list filled with its longest values, a crowded estate's page once its
        script has run, or an estate page once its script has run."""

        if name in self.entries:
            return SCRIPTED_ENTRY if self.runs_script else ENTRY
        if not self.runs_script:
            return UNSCRIPTED
        if name in self.lists:
            return LIST
        return DENSE if name in PAGES else SCRIPTED

    def judged(self, name, width, rule) -> list[str]:
        """What ``rule`` finds on the page as it stands."""

        try:
            getattr(self, rule)(name)
        except AssertionError as found:
            self.judged_at[name, width] = None
            return [line.strip() for line in str(found).splitlines() if line.strip()]
        except BrowserError as broke:
            return self.shoot_failure(name, width, f"{rule} could not run ({str(broke).splitlines()[0]})")
        self.judged_at[name, width] = None
        return []
