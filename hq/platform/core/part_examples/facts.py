"""The facts part's examples: a band, a list, and the figures a band leads with."""

from dataclasses import dataclass
from typing import TYPE_CHECKING, Any
lazy from datetime import date, timedelta
lazy from decimal import Decimal

lazy from django.template import Context, Engine
lazy from django.utils import timezone
lazy from django.utils.safestring import SafeString

from hq.platform.application.labels import Commit
from hq.platform.application.linked import Linked
from hq.platform.application.quoted import Quoted
from hq.platform.application.tables import Cell, Fact, codes, labeled
from hq.platform.core.part_examples import hosts, runs
from hq.platform.core.template_parts import Example
lazy from hq.platform.application import machines as machine_states, service_health
lazy from hq.platform.application.absence import NOT_SET_UP
lazy from hq.platform.application.asks import FAILED, Standing
lazy from hq.platform.application.card_items import Answer, Counted
lazy from hq.platform.application.connections.catalog import ConnectionTotal
lazy from hq.platform.application.display_words import Code
lazy from hq.platform.application.drawings import AllocationBar, Share, Trend
lazy from hq.platform.application.entity_links import EntityLink
lazy from hq.platform.application.estate import Estate, Expiry, figures
lazy from hq.platform.application.freshness import CURRENT, NEVER, Freshness, ReadCadence
lazy from hq.platform.application.glance import panel_fact
lazy from hq.platform.application.inbound_events import RouteAnswers
lazy from hq.platform.application.labels import Listed, dotted
lazy from hq.platform.application.pages import Page, PageVisit
lazy from hq.platform.application.tone import Phrase, Tone

if TYPE_CHECKING:
    from hq.platform.application.machines import MachineState
    from hq.platform.application.service_health import Health


class _Drawn:
    """A template's source, which a page head's ``page_aside`` draws as it would a template's name."""

    def __init__(self, source: str) -> None:
        self.source = source

    def render(self, context: Context) -> SafeString:
        return Engine.get_default().from_string(self.source).render(context)


# A page head's band of facts, as the dashboard's glance draws it.
_GLANCE = '<div data-example-region>{% facts layout="band" size="glance" label="Example glance" items=glance %}</div>'


def _glance_fact(label: str, state: Phrase, *under: Any, icon: str = "network", **data: str) -> Fact:
    """A fact a dot stands before, leading to its page."""

    return Fact(label, Cell.toned(state, state.tone, "/example/", dot=True, ink="context", data=data), under, icon=icon)


def _panel(name: str, lead: str, unit: str = "", state: str = "", **said: Any) -> Fact:
    """A fact of the glance that opens a panel (``glance.panel_fact``)."""

    first = {"label": f"{name} reading", "value": lead, "detail": "", "tip": f"{name} reading", "unit": unit}
    return panel_fact(
        {
            "id": name.lower().replace(" ", "-"),
            "label": name,
            "subject": "",
            "icon": "server",
            "lead": first if lead else None,
            "caption": (),
            "alert": "",
            "readings": (first, {"label": "Example memory", "value": "583 MB", "detail": ""}) if lead else (),
            "payload": {},
            "freshness": Freshness(
                state or CURRENT, None, ReadCadence(timedelta(minutes=5), timedelta(minutes=10)), by="Example"
            ),
            "refreshing": False,
            "outdated": False,
            "empty": "An example host has not been read yet.",
        }
        | said
    )


def _short(*values: str) -> tuple[dict[str, str], ...]:
    return tuple({"unit": "", "value": value, "tip": value} for value in values)


# A forecast's hours, a strip of small figures: one with a note and one
# without, side by side, more than one line holds in a narrow box.
def _hours() -> tuple[Fact, ...]:
    return tuple(
        Fact(f"{hour} PM", f"{80 - hour}°", "40%" if hour % 3 == 0 else "", tip="Example showers")
        for hour in range(1, 12)
    )


# How the events Worker answered an example route, as its band says it.
def _route(accepted: int, unsigned: int, otherwise: tuple[tuple[int, int], ...], **hour: int) -> Answer:
    return RouteAnswers(
        "/example", "Example", "Example", "signature", "EXAMPLE_WEBHOOK_SECRET", accepted, unsigned, otherwise, **hour
    ).said


# The plain ways a page places its facts, given `items`.
_LIST = "{% facts items=items %}"
_CARD = '{% card element="div" %}{% facts layout="band" items=items %}{% endcard %}'
_HELD = '<div style="max-inline-size: 300px">{% facts items=items %}</div>'

# A detail line naming something longer than its room, which each layout cuts at its end.
_CUT = Cell("registry.example.net/example-builds/example-app-server", cut=True)


def _items(*items: Fact) -> dict[str, Any]:
    return {"items": items}


# A list on its page: its values as they come.
FACTS = Example(_LIST, lambda: _items(Fact("Version", Code("1.4.2"), "Tag only"), Fact("State", "Online")))


# Headline figures, the first a whole drawn as its parts in the tones of done,
# under way and not started, its legend under it, beside a figure with a line
# in its tone and a value of two words.
def _standing() -> dict[str, list[Fact]]:
    return {
        "items": [
            Fact(
                "Example credits",
                "12 of 32",
                url="/example/program/",
                drawing=AllocationBar(
                    "Example credits toward the whole",
                    (
                        Share("Completed", 12, Tone.GOOD, detail="12 credits"),
                        Share("In progress", 6, Tone.ATTENTION, detail="6 credits"),
                        Share("Left", 14, Tone.NEUTRAL, detail="14 credits"),
                    ),
                ),
            ),
            Fact("Example GPA", "3.50", Phrase("Clears the 3.00 minimum", Tone.GOOD)),
            Fact("Example finish", "Summer 2028", "5 more terms"),
        ]
    }


# A domain's overview as the dashboard's third card of a row draws it, in a
# phone's card, a narrow window's, a Mac window's and the page's width: six
# headline figures, two of them runs of a dot for each machine and service,
# and detail lines as long as a domain's renewal says;
# beside it a lead of four with a six-figure amount. Under them a lead of three, as
# a domain whose overview leads with a moving figure and two beside it, which
# the page's card gives the room to stand on one line.
@dataclass(frozen=True, slots=True)
class _Machine:
    """A machine as the estate's figures read one."""

    name: str
    state: MachineState
    address: str = ""
    addresses: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class _Service:
    """A service as the estate's figures read one."""

    hostname: str
    health: Health
    faults: tuple[str, ...] = ()


def _estate() -> dict[str, tuple[dict[str, Any], ...]]:
    def estate(machines: int, services: int, *, lapsed: bool) -> tuple[Fact, ...]:
        # Every machine but each fifth online, that one away (no reader needed); every service healthy but
        # each fifth, down, each sixth, which needs attention, and each seventh, which nothing checks.
        now = timezone.now()
        ran_out = Expiry("example.org", "Edge", now + timedelta(days=-3 if lapsed else 20))
        return figures(
            Estate(
                machines=tuple(
                    _Machine(
                        f"example-{index:02}",
                        machine_states.MachineState.AWAY if index % 5 == 0 else machine_states.MachineState.ONLINE,
                    )
                    for index in range(1, machines + 1)
                ),
                services=tuple(
                    _Service(
                        f"app{index}.example.com",
                        service_health.Health(Tone.SERIOUS, "Down")
                        if index % 5 == 0
                        else service_health.Health(Tone.ATTENTION, "No proxy host")
                        if index % 6 == 0
                        else service_health.Health(None, "Not checked")
                        if index % 7 == 0
                        else service_health.Health(Tone.GOOD, "Healthy"),
                    )
                    for index in range(1, services + 1)
                ),
                domains=tuple(f"example{index}.com" for index in range(3)),
                registrations=(Expiry("example.net", "Example Registrar", now + timedelta(days=195)),),
                missed=(ran_out,),
            ),
            ConnectionTotal(total=19, built_in=4),
        )

    def card(title: str, width: str, machines: int, services: int, *, lapsed: bool) -> dict[str, Any]:
        return {
            "title": title,
            "width": width,
            "estate": estate(machines, services, lapsed=lapsed),
            "finance": [
                Fact(
                    "Net worth",
                    "$113,971",
                    "Across every example account",
                    drawing=Trend((98.0, 104.0, 101.0, 114.0)),
                ),
                Fact("Income", "$8,400"),
                Fact("Spending", "$5,306"),
                Fact("Saved", "37%"),
            ],
            "moving": [
                Fact(
                    "Distance",
                    "1,284 mi",
                    "Across 52 example runs",
                    drawing=Trend((31.0, 36.0, 29.0, 40.0)),
                ),
                Fact("Runs", "12"),
                Fact("Pace", "8:12 /mi"),
            ],
        }

    # A phone's estate card holds six machines and ten services, each run
    # beside its value in half the card; the rest are an estate's runs, short
    # and long, in each card's width.
    widths = (
        ("a phone's", "290px", 10, 24),
        ("a narrow window's", "370px", 6, 10),
        ("a domain's", "410px", 9, 26),
        ("a third-width", "447px", 11, 25),
        ("a two-column", "464px", 6, 27),
        ("a Mac window's", "575px", 14, 24),
        ("the page's", "100%", 13, 29),
    )
    return {
        "cards": tuple(
            card(f"Example homelab in {where} card", width, machines, services, lapsed=at % 2 == 0)
            for at, (where, width, machines, services) in enumerate(widths)
        )
    }


# A new install's estate as the dashboard draws it beside another card, in
# a phone's card, a 1000px window's and a 1435px window's: four figures, the
# connections' detail a line of parts, which raises the band's floor.
def _new_estate() -> dict[str, Any]:
    estate = figures(
        Estate(
            machines=(_Machine("example-01", machine_states.MachineState.ONLINE),),
            services=(_Service("app.example.com", service_health.Health(Tone.GOOD, "Healthy")),),
        ),
        ConnectionTotal(total=4, built_in=4),
    )
    widths = (("a phone's", "372px"), ("a 1000px window's", "432px"), ("a 1435px window's", "644px"))
    return {
        "cards": tuple(
            {"title": f"Example homelab in {where} card", "width": width, "estate": estate} for where, width in widths
        )
    }


# Each band's cells stand in even rows on columns every row shares, a cell
# that takes its row whole (one whose legend or value needs more than its
# share) standing apart from the count, and two cells in a row never take a row
# each where both values stand whole on half of one, nothing overflows it, and each label,
# value, detail line (but under a lead, where the figures after it share a
# phone's row and a detail wraps between its words), part of a detail's run
# (which wraps between its parts) and legend entry holds one line, each run of
# dots two rows at most, the first full, leaving dots out only where both
# are full; in a headline band a run of dots or a line of readings
# stands beside its value wherever the line holds both at the drawing's least
# width, each inside its cell; of four led by a figure with no drawing, no
# figure takes a row alone where its value stands whole on half of one; of
# three led by the first, or four led by a line of readings or a bar of parts, all
# share one row wherever the band holds the lead at two cells' least width
# and each other at one, the lead no wider than that or its content's least,
# and elsewhere the lead has a row of its own, so the lead never shares its
# row with only some of them.
_EVEN_AND_WHOLE = """(bands) => [...document.querySelectorAll(bands)].flatMap((band) => {
  const name = band.closest('section, .section')?.querySelector('h2, h3')?.textContent.trim() ?? 'a band';
  const width = Math.round(band.getBoundingClientRect().width), found = [];
  const rows = new Map(), facts = [...band.children].filter((child) => child.matches('.fact'));
  const led = band.matches('.is-led'), apart = led && (facts.length === 3 || !!facts[0].querySelector('.figure-trend, .allocation'));
  const whole = band.getBoundingClientRect().width - 1;
  for (const cell of [...band.children].filter((c) => !(apart && c === facts[0]) && c.getBoundingClientRect().width < whole)) {
    const box = cell.getBoundingClientRect(), top = Math.round(box.top);
    rows.set(top, [...(rows.get(top) ?? []), Math.round(box.left)]);
  }
  const alone = facts.filter((c) => !(apart && c === facts[0]) && c.getBoundingClientRect().width >= whole && !c.querySelector('.chart-legend'));
  const least = (cell) => { const value = cell.querySelector('.fact-value'), was = value.style.cssText; value.style.cssText += ';inline-size:max-content'; const at = value.getBoundingClientRect().width; value.style.cssText = was; return at; };
  const half = (whole + 1 - parseFloat(getComputedStyle(band).columnGap)) / 2;
  for (const [cell, next] of alone.map((c) => [c, c.nextElementSibling]).filter(([, n]) => alone.includes(n))) {
    if (least(cell) <= half && least(next) <= half) found.push(`${cell.querySelector('.fact-label').textContent.trim()} and ${next.querySelector('.fact-label').textContent.trim()} take a row each where they would share one`);
  }
  if (facts.length === 4) for (const cell of alone.filter((c) => least(c) <= half)) found.push(`${cell.querySelector('.fact-label').textContent.trim()} stands alone on a row it would share`);
  const counts = [...rows.values()].map((lefts) => lefts.length);
  if (new Set(counts).size > 1) found.push(`its cells stand ${counts.join(' over ')}`);
  else if (new Set([...rows.values()].map((lefts) => lefts.join())).size > 1) found.push('its rows share no columns');
  // A target's hit square (page.css) may reach past its cell, as a dot ending a row's does: it is no content.
  const unhit = new CSSStyleSheet();
  unhit.replaceSync('[data-hit]::after { display: none !important; }');
  document.adoptedStyleSheets = [...document.adoptedStyleSheets, unhit];
  if (band.scrollWidth > band.clientWidth + 1) found.push(`it overflows by ${band.scrollWidth - band.clientWidth}px`);
  document.adoptedStyleSheets = document.adoptedStyleSheets.filter((sheet) => sheet !== unhit);
  for (const phrase of band.querySelectorAll('.fact-label, .fact-shown, .fact-detail > :not(.dot-list), .fact-detail > .dot-list > *, .chart-legend > *')) {
    if (led && !facts[0].contains(phrase) && phrase.matches('.fact-detail > :not(.dot-list)')) continue;
    const style = getComputedStyle(phrase), line = parseFloat(style.lineHeight) || parseFloat(style.fontSize) * 1.2;
    if (phrase.getBoundingClientRect().height >= 1.5 * line) found.push(`"${phrase.textContent.trim().replace(/\\s+/g, ' ')}" breaks`);
  }
  for (const run of band.querySelectorAll('.figure-dots')) {
    const boxes = [...run.querySelectorAll('.figure-dot')].map((dot) => dot.getBoundingClientRect()).filter((box) => box.width);
    const lines = boxes.reduce((rows, box) => { if (!rows.length || box.top >= rows.at(-1).bottom - 1) rows.push({bottom: box.bottom, count: 0}); rows.at(-1).count += 1; return rows; }, []);
    // Two rows at most, the first as full as its room allows, and dots left out only where both are full.
    const counts = lines.map((line) => line.count), left = run.querySelectorAll('.figure-dot').length - boxes.length;
    if (counts.length > 2 || counts[1] > counts[0] || (left && counts[1] !== counts[0])) found.push(`a run of dots stands ${counts.join(' over ')}, ${left} left out`);
    // A run that wraps or leaves dots out has no room for one more dot after its first row's last.
    const room = run.parentElement.getBoundingClientRect().right - boxes[counts[0] - 1].right, pitch = boxes[0].width + parseFloat(getComputedStyle(run).columnGap);
    if ((counts.length > 1 || left) && room >= pitch) found.push(`a run of dots leaves room for another after ${counts[0]}`);
  }
  if (apart) {
    const [lead, ...rest] = facts.map((fact) => fact.getBoundingClientRect());
    const sharing = rest.filter((box) => box.top < lead.bottom - 1).length, gap = parseFloat(getComputedStyle(band).columnGap);
    const probe = facts[0].appendChild(document.createElement('div'));
    probe.style.cssText = 'position:absolute;inline-size:var(--band-floor)';
    const floor = probe.getBoundingClientRect().width;
    probe.remove();
    if (sharing && sharing < rest.length) found.push('its lead shares its row with some of the figures after it');
    if (!sharing && band.clientWidth > (facts.length + 1) * floor + (facts.length - 1) * gap + 1) found.push('its lead stands alone where one row holds every figure at its least width');
    if (sharing === rest.length) {
      const was = facts[0].style.cssText;
      facts[0].style.cssText += ';inline-size:min-content;flex:none';
      const least = Math.max(2 * floor, facts[0].getBoundingClientRect().width);
      facts[0].style.cssText = was;
      if (lead.width > least + 1) found.push('its lead stands wider than its least width, beside figures that could take the room');
    }
  }
  for (const figure of band.matches('.is-large, .is-lead') ? band.querySelectorAll('.fact-figure') : []) {
    const value = figure.querySelector(':scope > .fact-shown').getBoundingClientRect(), cell = figure.closest('.fact').getBoundingClientRect();
    for (const drawing of [...figure.children].filter((child) => !child.matches('.fact-shown'))) {
      const box = drawing.getBoundingClientRect(), label = figure.closest('.fact').querySelector('.fact-label').textContent.trim();
      const beside = box.top < value.bottom - 1;
      const room = figure.getBoundingClientRect().width - value.width - parseFloat(getComputedStyle(figure).columnGap) - (drawing.matches('.figure-dots') ? drawing.querySelector('.figure-dot').getBoundingClientRect().width : parseFloat(getComputedStyle(drawing).flexBasis) || box.width);
      if (drawing.matches('.figure-dots, .figure-trend') && !beside && room >= 1) found.push(`${label}'s drawing stands under its value with room beside it`);
      if (box.right > cell.right + 1 || [...drawing.children].some((part) => part.getBoundingClientRect().right > cell.right + 1)) found.push(`${label}'s drawing runs past its cell`);
    }
  }
  return found.map((said) => `${name} at ${width}px: ${said}`);
})"""

# Each value that fits on one line of its own.
_ONE_LINE = """(values) => [...document.querySelectorAll(values)]
  .filter((value) => Math.round(value.getBoundingClientRect().height / parseFloat(getComputedStyle(value).lineHeight)) < 2)
  .map((value) => value.textContent.trim())"""


# A list opened to read more set no closer than the page's list before it.
_TIGHTER = """(lists) => {
  const [page, opened] = [...document.querySelectorAll(lists)].map((list) => parseFloat(getComputedStyle(list).rowGap));
  return opened < page ? [] : [`the opened list's rows are ${opened}px apart, the page's ${page}px`];
}"""


# A press lands on each target at its middle, and on a lone value link at its label, past an open panel's cover.
_WHOLE = """(facts) => [...document.querySelectorAll(facts)].flatMap((fact) => {
  const label = fact.querySelector('.fact-label'), targets = [...fact.querySelectorAll('a[href], button')].filter((t) => t.checkVisibility());
  const lone = targets.length === 1 && targets[0].matches('.fact-value a') ? [[targets[0], label]] : [];
  const hit = (at) => { at.scrollIntoView({block: 'nearest'}); const box = at.getBoundingClientRect(); return document.elementFromPoint(box.x + box.width / 2, box.y + box.height / 2); };
  return [...targets.map((t) => [t, t]), ...lone].filter(([target, at]) => { const press = hit(at), panel = press?.closest(':popover-open'); return !target.contains(press) && (!panel || panel.contains(target)); })
    .map(([target, at]) => `${label.textContent.trim()}: a press on ${at === label ? 'its label' : target.textContent.trim()} misses it`);
})"""


# A press lands on each target, and each band stands even and whole (both above).
_WHOLE_AND_EVEN = f"(facts) => [...({_WHOLE})(facts), ...({_EVEN_AND_WHOLE})('.facts-band')]"

# A band led by the first of three or four: the lead shares its row with
# every figure after it or with none, its value stands inside its cell, and a
# lead alone on its row draws its bar of parts across the row.
_LEAD_WHOLE = """(bands) => [...document.querySelectorAll(bands)].flatMap((band) => {
  const facts = [...band.querySelectorAll(':scope > .fact')], found = [];
  const [lead, ...rest] = facts.map((fact) => fact.getBoundingClientRect());
  const sharing = rest.filter((box) => box.top < lead.bottom - 1).length;
  if (sharing && sharing < rest.length) found.push('its lead shares its row with some of the figures after it');
  for (const fact of facts) {
    const text = document.createRange();
    text.selectNodeContents(fact.querySelector('.fact-shown'));
    if (text.getBoundingClientRect().right > fact.getBoundingClientRect().right + 1) found.push(`${fact.querySelector('.fact-label').textContent.trim()}'s value runs past its cell`);
  }
  for (const bar of sharing ? [] : facts[0].querySelectorAll('.allocation')) {
    if (bar.getBoundingClientRect().width < facts[0].getBoundingClientRect().width - 1) found.push('its lead stands alone, its bar short of the row');
  }
  return found;
})"""


FACTS_STATES = {
    # One thing kept as two records: what they agree on said once, what one
    # says apart under its name, and one with nothing apart its name alone.
    "grouped": Example(
        '{% section "Example machine" %}{% facts items=items %}{% facts items=apart heading=one %}'
        "{% facts items=none heading=two %}{% endsection %}",
        lambda: {
            **_items(Fact("Example settings", "Applied and checked")),
            "apart": (Fact("Example changes", "Read-only", "An example reason"),),
            "one": Listed(
                Linked("example-record-one", "/example/records/one/"),
                Cell("Example device", muted=True),
                join="spaced",
            ),
            "two": Linked("example-record-two", "/example/records/two/"),
            "none": (),
        },
    ),
    # A detail line naming something longer than its cell, cut at its end on
    # one line and read whole from its tip, over a line opening a tip of its
    # own in a cell four share, so each must be a target clear of the other.
    "detail-cut": Example(
        _CARD,
        lambda: _items(
            Fact(
                "Example version",
                Code("1.2.3"),
                (
                    _CUT,
                    dotted(Cell("Pinned by digest", tip="An example digest", muted=True), "built an example week ago"),
                ),
                icon="layers",
            ),
            Fact("Example update", "Up to date", "No newer version.", icon="deploy"),
            Fact("Example state", "Up", "Passing", icon="activity"),
            Fact("Example risk", "None known", "Read an example hour ago", icon="shield"),
        ),
    ),
    # A domain's overview as the dashboard draws it, its lead figure with the
    # line of its recent readings beside it.
    "figure-trend": Example(
        '{% layout %}{% section "Example overview" %}'
        '{% facts layout="band" size="lead" items=items %}{% endsection %}{% endlayout %}',
        lambda: {
            "items": [
                Fact(
                    "Example balance", "$12,480", "Across every example account", drawing=Trend((9.0, 11.0, 10.0, 12.5))
                ),
                Fact("Example income", "$4,200"),
                Fact("Example spending", "$3,100"),
                Fact("Example saved", "26%"),
            ]
        },
    ),
    # A whole's figure as a section leads with it, the line under it saying
    # how it moved in its tone, its parts under it with their legend, and
    # the changes beside it each in the tone of the way it went.
    "figure-toned": Example(
        '{% section "Example net worth" %}{% facts layout="band" size="lead" items=items %}{% endsection %}',
        lambda: {
            "items": [
                Fact(
                    "Example net worth",
                    "$15,500.00",
                    Phrase("+$1,240.00 in the last 30 days", Tone.GOOD),
                    url="/example/accounts/",
                    drawing=AllocationBar(
                        "Example assets by kind",
                        (
                            Share("Cash", 4200, 1, url="/example/?type=cash", detail="$4,200.00"),
                            Share("Investments", 12800, 3, url="/example/?type=investment", detail="$12,800.00"),
                            Share("Owed", 1500, 2, url="/example/?type=owed", detail="-$1,500.00", tone=Tone.ATTENTION),
                        ),
                    ),
                ),
                Fact("Since yesterday", Phrase("+$120.00", Tone.GOOD)),
                Fact("Available credit", Phrase("$8,000.00", Tone.NEUTRAL)),
                Fact("Unrealized gain", Phrase("−$40.00", Tone.ATTENTION)),
            ]
        },
        premise=(_WHOLE, ".fact"),
    ),
    # Headline figures (`_standing`): a phone's band gives way column by
    # column before a value or a legend's entry breaks, at the headline size
    # and led by the first, as the dashboard's card draws them.
    "figure-parts-large": Example(
        '{% section "Example standing" %}{% facts layout="band" size="large" items=items %}{% endsection %}',
        _standing,
        premise=(_WHOLE_AND_EVEN, ".fact"),
    ),
    # A lead that counts nothing, one size with the figures after it.
    "figure-lead-zero": Example(
        '{% section "Example homelab" %}{% facts layout="band" size="lead" items=items %}{% endsection %}',
        lambda: {
            "items": [Fact("Example machines", 0), Fact("Example service", 1), Fact("Example links", 3, "3 built in")]
        },
    ),
    # A lead of three near the width it shares its line at, the figures after
    # it wordy: they wrap in their shares rather than one taking a row alone.
    "figure-lead-wordy": Example(
        '<div style="inline-size: 450px; max-inline-size: 100%">{% section "Example runs" %}'
        '{% facts layout="band" size="lead" items=items %}{% endsection %}</div>',
        lambda: {
            "items": [
                Fact("Example distance", "1,284 mi", "Across 52 example runs"),
                Fact("Example longest streak", "14 days", "Since the example spring season"),
                Fact("Example average pace", "8:12 /mi", "Across every example run this year"),
            ]
        },
        premise=(_LEAD_WHOLE, ".facts-band"),
    ),
    # A lead whose figure is wider than two cells' least width, near the same
    # width: it takes its figure's width, the two after it what it leaves.
    "figure-lead-wide": Example(
        '<div style="inline-size: 450px; max-inline-size: 100%">{% section "Example worth" %}'
        '{% facts layout="band" size="lead" items=items %}{% endsection %}</div>',
        lambda: {
            "items": [
                Fact("Example net worth", "$1,284,560"),
                Fact("Example income", "$8,410"),
                Fact("Example saved", "31%"),
            ]
        },
        premise=(_LEAD_WHOLE, ".facts-band"),
    ),
    # A lead with its bar of parts on a row of its own: the bar takes the row.
    "figure-parts-alone": Example(
        '<div style="inline-size: 640px; max-inline-size: 100%">{% section "Example standing" %}'
        '{% facts layout="band" size="lead" items=items %}{% endsection %}</div>',
        _standing,
        premise=(_LEAD_WHOLE, ".facts-band"),
    ),
    # A domain's overview in the dashboard's cards of each width (`_estate`).
    "figure-estate": Example(
        '{% for card in cards %}<div style="inline-size: {{ card.width }}; max-inline-size: 100%">{% section card.title %}'
        '{% facts layout="band" size="lead" items=card.estate %}{% endsection %}'
        '{% section card.title|add:", its finance" %}{% facts layout="band" size="lead" items=card.finance %}'
        '{% endsection %}{% section card.title|add:", its runs" %}{% facts layout="band" size="lead" items=card.moving %}'
        "{% endsection %}</div>{% endfor %}",
        _estate,
        premise=(_EVEN_AND_WHOLE, ".facts-band"),
    ),
    "figure-estate-new": Example(
        '{% for card in cards %}<div style="inline-size: {{ card.width }}; max-inline-size: 100%">'
        '{% section card.title %}{% facts layout="band" size="lead" items=card.estate %}{% endsection %}'
        "</div>{% endfor %}",
        _new_estate,
        premise=(_EVEN_AND_WHOLE, ".facts-band"),
    ),
    # Figures in a row of their own, as a report's year draws them: a line
    # that counts records leading to them, a figure that is its page's link,
    # one at zero, and a mark before a label.
    "figure-linked-line": Example(
        '{% card element="div" %}{% facts layout="band" size="large" items=items %}{% endcard %}',
        lambda: {
            "items": [
                Fact("Example expenses", "$1,204.50", Linked("12 example expenses", "/example/expenses/")),
                Fact(Counted(3, "Example doc due", "Example docs due"), url="/example/docs/", icon="page"),
                Fact(Counted(0, "Example asset", "Example assets"), detail="$0.00 total"),
            ]
        },
    ),
    # Values a domain object words (``Answer``), as a container's Upgrade card
    # draws them: a state over what it waits on and when it was asked, a
    # reason a check cannot run, a count in attention over why, opening each
    # thing it counts as code, a count opening the links it names, and a thing
    # said in phrases led by the one that asks something of a reader.
    "answered": Example(
        _CARD,
        lambda: _items(
            Fact(
                "Example containers",
                Answer.of("3 of 3 running", Phrase("1 vulnerable", Tone.ATTENTION), "All up to date"),
                icon="container",
            ),
            Fact(
                "Example approval",
                Answer(Phrase("Waiting", Tone.ATTENTION), ("asked an example minute ago",)),
                url="/example/run/",
                icon="commit",
            ),
            Fact(
                "Example new vulnerabilities",
                Answer(
                    Phrase("Can't check", Tone.ATTENTION), ("example-builds/example-app publishes no package list",)
                ),
                icon="info",
            ),
            Fact(
                "Example data",
                Answer(
                    Phrase("2 mounts", Tone.ATTENTION),
                    ("An example new version may rewrite it",),
                    each=(Code("example_data"), Code("/srv/example")),
                ),
                icon="layers",
            ),
            Fact(
                "Example fixes",
                Answer(
                    Phrase("2 known vulnerabilities", Tone.GOOD),
                    each=(
                        EntityLink("GHSA-example-0001", "https://example.com/a", external=True),
                        EntityLink("GHSA-example-0002", "https://example.com/b", external=True),
                    ),
                ),
                icon="shield",
            ),
        ),
    ),
    # A band's cells: states, a linked count, a zero beside it, code as wide
    # as an identifier, and a fact with a press of its own.
    "band": Example(
        _CARD,
        lambda: _items(
            Fact("Example state", Phrase("Online", Tone.GOOD), "Read an example minute ago", icon="activity"),
            Fact("Example updates", 13, url="/example/updates/", icon="deploy"),
            Fact("Example errors", 0, icon="info"),
            Fact("Example image", Code("2024.11.3-example2404"), Commit("0123abc" + "0" * 33), icon="layers"),
        ),
    ),
    # Counts as the events Worker's band draws them, one a figure held to its
    # counted word that is wider than the narrowest cell: it stands whole on
    # its line, the band counting its rows on a floor as wide as it. One
    # counts many things, which its value opens as a list, so its cell is
    # no taller than the cells beside it however many there are.
    "band-counted": Example(
        _CARD,
        lambda: _items(
            Fact("Example version", "14"),
            Fact("Example routes", "Current"),
            Fact("Example invocations", 1284),
            Fact("Example errors", 3),
            Fact("Example bindings", Answer("12 bindings", each=tuple(f"EXAMPLE_BINDING_{n}" for n in range(1, 13)))),
            Fact("Example route", _route(12340, 3, ((413, 1),))),
            Fact("Example refusing route", _route(0, 34, (), unsigned_last_hour=4)),
            Fact("Example other route", _route(2, 0, ())),
            Fact("Example reading", "Last read just now"),
        ),
    ),
    # A page's headline figures (`size="large"`), two drawn as well as said,
    # standing alone and in a section's frame.
    "band-figures": Example(
        '{% card element="div" %}{% facts layout="band" size="large" label="Example homelab" items=items %}{% endcard %}'
        '{% section "Example homelab" %}{% facts layout="band" size="large" items=items %}{% endsection %}',
        lambda: _items(
            Fact("Example hosts online", "7 of 10", "3 example hosts offline", icon="server", drawing=hosts()),
            Fact("Example runs", "4 of 6", "The last six example runs", icon="activity", drawing=runs()),
            Fact("Example certificate", "24 days", dotted("example-com", "Dec 11"), icon="lock"),
            Fact("Example connections", 12, url="/example/", icon="network"),
        ),
    ),
    # A range beside its unit, and a phrase, in a cell held narrow, as the
    # three under a lead hold it on a phone: each wraps, its lines clear of each other.
    "band-wrapped": Example(
        '<div style="inline-size: 80px">{% facts layout="band" size="large" items=items %}</div>',
        lambda: _items(Fact("Example range", "10.5–12.5 mi"), Fact("Example phrase", "up to 2 a week")),
        premise=(_ONE_LINE, ".fact-value"),
    ),
    # A detail given as lines, one holding a link among its words and one a link alone.
    "band-lines": Example(
        _CARD,
        lambda: _items(
            Fact(
                "Example certificate",
                "example-com",
                ("Example issuer", "24 example days left"),
                url="/example/",
                icon="lock",
            ),
            Fact(
                "Example health",
                Phrase("Passing", Tone.GOOD),
                (
                    Listed("Forwards to example-app on", Linked("example-host-01", "/example/host/"), join="spaced"),
                    "Read an example minute ago",
                    Commit("0123abc" + "0" * 33, "/example/before/"),
                ),
                icon="activity",
            ),
        ),
    ),
    # A card's summary line, as the dashboard's counts across HQ draw it: a
    # zero, a linked count, a toned count, one with its detail, a count of one
    # saying its label for one, enough to wrap at a phone's width.
    "inline": Example(
        '{% card element="div" %}{% facts layout="inline" label="Example summary" items=items %}{% endcard %}',
        lambda: _items(
            Fact(Counted(0, "Example rule", "Example rules"), url="/example/"),
            Fact(
                Counted(1, "Example device waiting", "Example devices waiting"),
                detail=Phrase("Example approval needed", Tone.SERIOUS),
                url="/example/?waiting=1",
            ),
            Fact(
                Counted(2, "Example open update", "Example open updates"),
                detail="2 example alerts with no update open",
                url="/example/updates/",
            ),
            Fact(Counted(1, "Example draft", "Example drafts"), detail="22 published", url="/example/drafts/"),
            Fact("Example expenses", "$1,204.50", "All deductible est.", url="/example/expenses/"),
            Fact(Counted(3, "Example image", "Example images"), detail=_CUT),
            Fact(Counted(10, "Example host", "Example hosts"), drawing=hosts()),
        ),
        premise=(_WHOLE, ".fact"),
    ),
    # A few short pairs, one of them a long address that wraps in its own
    # value's track as the pairs go across the page.
    "list": Example(
        _LIST,
        lambda: _items(
            Fact("Address", Code("https://hq.example.com/mcp/")),
            Fact(
                "Sign-in",
                "https://auth.example.com/application/o/example-hq-agent/.well-known/openid-configuration",
                url="/example/",
            ),
            Fact("Protocol", Code("2025-06-18"), _CUT),
        ),
    ),
    # What each of two machines changes, of several lines on one and one on the
    # other, among short pairs: each on a row of its own.
    "list-own-rows": Example(
        _LIST,
        lambda: _items(
            Fact("docker-host-01", None, ("Will add example-metrics", "Will remove example-legacy"), own_row=True),
            Fact("edge-01", None, ("Will remove example-relay",), own_row=True),
            Fact("Commits", "1 commit"),
            Fact("Target", "example-01"),
            Fact("Opened", "3 hours ago"),
        ),
    ),
    # Identifiers that wrap in a list held narrow, code, a bare path, an
    # entity's name, one linked outside and a digest the value opens on with
    # words after it, each under a fact of one line: every value stands on
    # its label's line, clear of the fact above it.
    "list-identifiers": Example(
        _HELD,
        lambda: _items(
            Fact("Example name", "example-01"),
            Fact("Example image", Code("registry.example.com/example-team/example-image:2024.11.3-example-build")),
            Fact("Example kind", "Renewal"),
            Fact("Example path", "example-vault/renewals/example-renewal-with-a-long-name.md"),
            Fact("Example port", "8123"),
            Fact(
                "Example serves",
                EntityLink("example-automation-dashboard.example.com", "/example/", kind_label="Service"),
            ),
            Fact("Example state", "Running"),
            Fact(
                "Example update",
                Code("2024.11.3-example2404-ls45-example-build"),
                url="https://example.com/releases/2024.11.3",
            ),
            Fact("Example source", "Example"),
        ),
        premise=(_ONE_LINE, ".fact:nth-child(even) > .fact-value"),
    ),
    # Labels longer than their column in a list held narrow, as a sign-in
    # service's clients are drawn: an identifier that wraps beside a value of
    # several lines, between two shorter ones, and words that wrap beside a
    # value of one line. Each label stands in its own row, clear of the fact
    # above it.
    "list-labels": Example(
        _HELD,
        lambda: _items(
            *(
                Fact(client, dotted("1 example key", "Replay protection on", "No secret", "Any user"))
                for client in ("example-client", "example-client-manager")
            ),
            Fact("example-runner", dotted("No secret", "Device code on", "Groups admins")),
            Fact("Example setting read from its environment", "On"),
            Fact("Example kind", "Client"),
        ),
    ),
    # Each kind of value a list holds, the last two a link among words.
    "list-many": Example(
        _LIST,
        lambda: _items(
            Fact("Example name", "example-01"),
            Fact("Example address", "192.0.2.10", "Read an example minute ago"),
            Fact("Example owner", NOT_SET_UP),
            Fact("Example nothing", None),
            Fact("Example count", 0),
            Fact("Example link", "example.com", url="/example/"),
            Fact("Example day", Cell(moment=date(2026, 1, 5), form="day")),
            Fact("Example amount", Decimal("1204.50")),
            Fact("Example words", Quoted("an example someone wrote")),
            Fact("Example bold", Cell("Example stressed", name=True)),
            Fact("An example label long enough to take its column's room", "Example value"),
            Fact("Example list", (Code("192.0.2.10"), Code("198.51.100.20"))),
            Fact(
                "Example prose",
                "An example value that is a sentence long enough to wrap onto a second line at the narrower "
                "widths, as a reading's note does.",
            ),
            Fact(
                "Example forward",
                Listed(Code("192.0.2.10:8080"), "on", Linked("example-host-01", "/example/host/"), join="spaced"),
            ),
        ),
    ),
    # A run of links long enough to wrap, as a record's relationships list
    # what each phrase reaches: every line a target tall.
    "list-links": Example(
        _LIST,
        lambda: _items(
            Fact(
                "Example forwards to",
                dotted(
                    *(Linked(f"example-app-{n}", f"/example/{n}/") for n in ("one", "two", "three", "4", "5", "six"))
                ),
            )
        ),
    ),
    # A list on the page and one in a disclosure under it, as a resource's
    # other settings are drawn: the list opened to read more sits closer.
    "list-compact": Example(
        '{% section "Example settings" %}{% facts items=items %}'
        '{% section "Example other settings" fold=True open=True %}{% facts items=more %}{% endsection %}{% endsection %}',
        lambda: {
            **_items(
                Fact("Example name", "example-01"),
                Fact("Example image", Code("registry.example.com/example-team/example-image:2024.11.3")),
            ),
            "more": (
                Fact("Example port", "8123"),
                Fact("Example restart", Code("unless-stopped")),
                Fact("Example network", Code("example-network")),
            ),
        },
        premise=(_TIGHTER, ".facts-list"),
    ),
    # A list's fact whose names are a panel its value opens, as a project's
    # branch rules are drawn: the value and a toned line under it, the names
    # read in place.
    "list-panel": Example(
        '{% section "Example repository" %}{% facts items=items %}{% endsection %}',
        lambda: _items(
            Fact("Example updates", "Off"),
            Fact(
                "Example changes",
                Answer(
                    "Pull request and 3 checks",
                    each=labeled(
                        (
                            ("Required", dotted("lint", "test", "scan")),
                            ("Not required", dotted("example-one", "example-two")),
                            ("May bypass", codes(("example-app", "example-team"))),
                            ("Force-push", "Blocked"),
                        )
                    ).lines,
                ),
                Phrase("2 checks not required", Tone.ATTENTION),
            ),
            Fact("Example runner", "Idle", "example-host-01"),
        ),
    ),
    # A band of facts beside a page's title, as the dashboard's glance draws it.
    "band-glance": Example(
        '{% include "partials/_page_head.html" %}{% section "Example section" %}<p>An example line.</p>{% endsection %}',
        lambda: {
            "page": Page(title="Example glance"),
            "page_aside": _Drawn(_GLANCE),
            "glance": (
                _glance_fact(
                    "Example connection",
                    Phrase("Example", Tone.GOOD),
                    "Example TLS 1.3",
                    # A run in the tone that asks.
                    dotted(Phrase("1 example check failed", Tone.ATTENTION), Phrase("2 not confirmed", Tone.ATTENTION)),
                    modal_open="example",
                ),
                _glance_fact(
                    "Example controller",
                    Phrase("Silent", Tone.ATTENTION),
                    "Last read an example day ago",
                    icon="activity",
                ),
                _panel(
                    "Example host",
                    "12",
                    "containers",
                    alert=Phrase("2 example alerts", Tone.ATTENTION),
                    caption=_short("CPU 4%", "Memory 48%", "Storage 38.2 GB"),
                    link={"label": "Example containers", "url": "/example/"},
                ),
                _panel(
                    "Example weather",
                    "71°",
                    icon="weather",
                    caption=_short("Example Mostly Cloudy", "69–79°"),
                    payload={"refresh_failed": "ExampleError"},
                    standing=Standing(FAILED, "An example reading failed."),
                    hours=_hours(),
                ),
            ),
        },
        premise=(_WHOLE, ".fact"),
        heads_the_page=True,
    ),
    # The same band on its own line, as a narrower head draws it, under the dashboard's day and its note.
    "band-glance-under-the-title": Example(
        '{% include "partials/_page_head.html" %}{% section "Example section 2" %}<p>An example line.</p>{% endsection %}',
        lambda: {
            "page": Page(title="Example glance", lede="An example lede long enough to take the head's line."),
            "page_dateline": date(2026, 11, 18),
            "page_visit": PageVisit("page", "dashboard"),
            "page_facts": str(dotted("An example fact", "another example fact")),
            "page_aside": _Drawn(_GLANCE),
            "glance": (
                Fact("Example controller", NOT_SET_UP, url="/example/controller/", icon="activity"),
                _panel("Example host", "", state=NEVER),
                _panel(
                    "Example weather",
                    "71°",
                    icon="weather",
                    caption=_short(
                        "Example Mostly Cloudy with an example chance of showers later", "69–79°", "Example wind 12 mph"
                    ),
                ),
            ),
        },
        heads_the_page=True,
    ),
    # Two readings by the title stand together, a column each as wide as
    # four would take.
    "band-glance-two": Example(
        '{% include "partials/_page_head.html" %}{% section "Example section 3" %}<p>An example line.</p>{% endsection %}',
        lambda: {
            "page": Page(title="Example glance"),
            "page_aside": _Drawn(_GLANCE),
            "glance": (
                _glance_fact("Example connection", Phrase("Example", Tone.GOOD), "Example TLS 1.3"),
                _glance_fact("Example controller", Phrase("Online", Tone.GOOD), _CUT, icon="activity"),
            ),
        },
        heads_the_page=True,
    ),
    # A strip of small figures, more than one line holds in a narrow box.
    "band-small": Example(
        '<div style="inline-size: 240px">{% facts layout="band" size="small" items=hours label="Example hours" %}</div>',
        lambda: {"hours": _hours()},
    ),
}
