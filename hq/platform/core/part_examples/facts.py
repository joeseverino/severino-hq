"""The facts part's examples: a band, a list, and the figures a band leads with."""

from dataclasses import dataclass
from typing import TYPE_CHECKING, Any
lazy from datetime import date, timedelta

lazy from django.template import Context
lazy from django.utils import timezone
lazy from django.utils.safestring import SafeString

from hq.platform.core import held_values
from hq.platform.core.part_examples import hosts, runs
from hq.platform.core.template_parts import Example
lazy from hq.platform.application import machines as machine_states, service_health
lazy from hq.platform.application.absence import NOT_SET_UP, NotRead
lazy from hq.platform.application.card_items import Answer, Counted, Kpi
lazy from hq.platform.application.connections.catalog import ConnectionTotal
lazy from hq.platform.application.display_words import Code
lazy from hq.platform.application.drawings import AllocationBar, Share, Trend
lazy from hq.platform.application.entity_links import EntityLink
lazy from hq.platform.application.estate import Estate, Expiry, figures
lazy from hq.platform.application.inbound_events import RouteAnswers
lazy from hq.platform.application.labels import Listed, dotted
lazy from hq.platform.application.pages import Page, PageVisit
lazy from hq.platform.application.plugins import checked_cards
lazy from hq.platform.application.tone import Phrase, Tone

if TYPE_CHECKING:
    from hq.platform.application.machines import MachineState
    from hq.platform.application.service_health import Health


class _Drawn:
    """A template's source, which a page head's ``page_aside`` draws as it would a template's name."""

    def __init__(self, source: str) -> None:
        self.source = source

    def render(self, context: Context) -> SafeString:
        return held_values.template(self.source).render(context)


# A page head's band of facts, as the dashboard's glance draws it, in each
# form a fact there takes: one leading to a dialog with a run of problems,
# one whose line needs attention, and a region holding facts that open a
# panel, one needing attention, its note a run longer than a phone's line,
# and one past its time.
_GLANCE = (
    '<div data-example-region>{% facts layout="band" label="Example glance" %}'
    '{% fact "Example connection" icon="network" url="/example/" modal="example" %}'
    '{% status "Example" tone="good" dot=True ink="context" %}'
    "{% detail %}<small>Example TLS 1.3</small>{% listed checks %}"
    "{% endfact %}"
    '{% fact "Example controller" icon="activity" url="/example/controller/" %}'
    '{% status "Silent" tone="attention" dot=True ink="context" %}'
    "{% detail %}<small>Last read an example day ago</small>{% endfact %}"
    '{% fact "example-host-01" icon="server" id="example-host" title="Example containers" '
    'data_fragment_part="example-host" %}12 <small>containers</small>'
    '{% detail %}<small>{% status "2 example alerts" tone="attention" %}</small>'
    '{% list kind="dots" %}<li>CPU 4%</li><li>Memory 48%</li><li>Storage 38.2 GB</li>{% endlist %}'
    "{% heading %}<strong>Example host</strong><span>An example summary</span>"
    '{% panel %}{% facts %}{% fact "Example CPU" value="4%" %}{% fact "Example memory" value="583 MB" %}{% endfacts %}'
    '{% foot %}<a href="/example/">Example containers</a><span><button type="button">Refresh</button>'
    '<a href="/example/settings/">Settings</a></span>{% endfact %}'
    '{% fact "Example weather" icon="cloud" id="example-weather" data_fragment_part="example-weather" %}71°'
    '{% detail %}{% list kind="dots" %}<li>Example Mostly Cloudy</li><li>71–86°</li>{% endlist %}'
    "<small>Last read an example 3 days ago{% dot %}out of date</small>"
    "{% heading %}<strong>Example weather</strong>"
    "{% panel %}<p>The last reading failed (ExampleError). These figures are from the one before.</p>"
    '{% facts layout="band" size="small" items=hours label="Example hours ahead" %}'
    '{% foot %}<span><a href="/example/settings/">Settings</a></span>{% endfact %}'
    "{% endfacts %}</div>"
)


# The same band with nothing read yet, a long line that wraps inside its fact.
# Two readings beside a page's title, as a new install's dashboard draws them.
_GLANCE_TWO = (
    '<div data-example-region>{% facts layout="band" label="Example glance" %}'
    '{% fact "Example connection" icon="network" url="/example/" %}{% status "Example" tone="good" dot=True ink="context" %}'
    "{% detail %}<small>Example TLS 1.3</small>{% endfact %}"
    '{% fact "Example controller" icon="activity" url="/example/controller/" %}'
    '{% status "Online" tone="good" dot=True ink="context" %}{% detail %}<small>Last read just now</small>{% endfact %}'
    "{% endfacts %}</div>"
)


_GLANCE_EMPTY = (
    '<div data-example-region>{% facts layout="band" label="Example glance" %}'
    '{% fact "Example controller" icon="activity" url="/example/controller/" %}'
    "{{ not_set_up|or_empty }}{% endfact %}"
    '{% fact "Example host" icon="server" id="example-empty" data_fragment_part="example-empty" %}{% empty_value %}'
    "{% detail %}<small>{{ never|or_empty }}</small>"
    "{% heading %}<strong>Example host</strong>{% panel %}<p>An example host has not been read yet.</p>{% endfact %}"
    '{% fact "Example weather" icon="cloud" id="example-long" data_fragment_part="example-long" %}71°'
    '{% detail %}{% list kind="dots" %}<li>Example Mostly Cloudy with an example chance of showers later</li>'
    "<li>71–86°</li><li>Example wind 12 mph</li>{% endlist %}"
    "{% heading %}<strong>Example weather</strong>{% panel %}<p>An example forecast.</p>{% endfact %}"
    "{% endfacts %}</div>"
)


# A forecast's hours, a strip of small figures: one with a note and one
# without, side by side, more than one line holds in a narrow box.
def _hours() -> tuple[Kpi, ...]:
    return tuple(
        Kpi(f"{hour} PM", f"{80 - hour}°", "40%" if hour % 3 == 0 else "", tip="Example showers")
        for hour in range(1, 13)
    )


# How the events Worker answered an example route, as its band says it.
def _route(accepted: int, unsigned: int, otherwise: tuple[tuple[int, int], ...], **hour: int) -> Answer:
    return RouteAnswers(
        "/example", "Example", "Example", "signature", "EXAMPLE_WEBHOOK_SECRET", accepted, unsigned, otherwise, **hour
    ).said


# Headline figures, the first a whole drawn as its parts in the tones of done,
# under way and not started, its legend under it, beside a figure with a line
# in its tone and a value of two words.
def _standing() -> dict[str, list[Kpi]]:
    return {
        "items": [
            Kpi(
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
            Kpi("Example GPA", "3.50", Phrase("Clears the 3.00 minimum", Tone.GOOD)),
            Kpi("Example finish", "Summer 2028", "5 more terms"),
        ]
    }


# A domain's overview as the dashboard's third card of a row draws it, in a
# phone's card, a narrow window's, a Mac window's and the page's width: six
# headline figures, two of them runs of a dot for each machine and service,
# and detail lines as long as a domain's renewal says;
# beside it a lead of four with a six-figure amount. Each card's values are
# its own, so no value repeats down the page. Under them a lead of three, as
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
    def estate(at: int, machines: int, services: int) -> tuple[Kpi, ...]:
        # Every machine but each fifth online, that one away (no reader needed); every service healthy but
        # each fifth, down, and each seventh, a DNS record only, whose health nothing reads.
        now = timezone.now()
        ran_out = Expiry(f"example{at}.org", "Edge", now + timedelta(days=-(3 + at) if at % 2 == 0 else 20 + at))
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
                        else service_health.Health(None, "DNS record only")
                        if index % 7 == 0
                        else service_health.Health(Tone.GOOD, "Healthy"),
                    )
                    for index in range(1, services + 1)
                ),
                domains=tuple(f"example{index}.com" for index in range(3 + at)),
                registrations=(Expiry(f"example{at}.net", "Registration", now + timedelta(days=30 * (6 + at) + 15)),),
                missed=(ran_out,),
            ),
            ConnectionTotal(total=19 + at, built_in=4),
        )

    def card(at: int, title: str, width: str, machines: int, services: int) -> dict[str, Any]:
        return {
            "title": title,
            "width": width,
            "estate": estate(at, machines, services),
            "finance": [
                Kpi(
                    "Net worth",
                    f"${113 + at},971",
                    "Across every example account",
                    drawing=Trend((98.0, 104.0, 101.0, 114.0 + at)),
                ),
                Kpi("Income", f"$8,4{at}0"),
                Kpi("Spending", f"$5,3{at}6"),
                Kpi("Saved", f"3{at}%"),
            ],
            "moving": [
                Kpi(
                    "Distance",
                    f"{1284 + at:,} mi",
                    f"Across {52 + at} example runs",
                    drawing=Trend((31.0, 36.0, 29.0, 40.0 + at)),
                ),
                Kpi("Runs", str(12 + at)),
                Kpi("Pace", f"8:{12 + at} /mi"),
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
            card(at, f"Example estate in {where} card", width, machines, services)
            for at, (where, width, machines, services) in enumerate(widths)
        )
    }


# Each band's cells stand in even rows on columns every row shares, a cell
# that takes its row whole (one whose legend or value needs more than its
# share) standing apart from the count, and two cells in a row never take a row
# each where both values stand whole on half of one, nothing overflows it, and each label,
# value, detail line (but under a lead, where the figures after it share a
# phone's row and a detail wraps at its word seams), part of a detail's run
# (which wraps between its parts) and legend entry holds one line, each run of
# dots two rows at most, the first full, leaving dots out only where both
# are full; in a headline band a run of dots or a line of readings
# stands beside its value wherever the line holds both at the drawing's least
# width, each inside its cell; of three or four led by the
# first, all share one row wherever the band holds the lead at two cells'
# least width and each other at one, the lead no wider than that or its
# content's least, and elsewhere the lead has a row of its own, so the lead
# never shares its row with only some of them.
_EVEN_AND_WHOLE = """(bands) => [...document.querySelectorAll(bands)].flatMap((band) => {
  const name = band.closest('section, .section')?.querySelector('h2, h3')?.textContent.trim() ?? 'a band';
  const width = Math.round(band.getBoundingClientRect().width), found = [];
  const rows = new Map(), facts = [...band.children].filter((child) => child.matches('.fact'));
  const led = band.matches('.is-lead') && [3, 4].includes(facts.length);
  const whole = band.getBoundingClientRect().width - 1;
  for (const cell of [...band.children].filter((c) => !(led && c === facts[0]) && c.getBoundingClientRect().width < whole)) {
    const box = cell.getBoundingClientRect(), top = Math.round(box.top);
    rows.set(top, [...(rows.get(top) ?? []), Math.round(box.left)]);
  }
  const alone = facts.filter((c) => !(led && c === facts[0]) && c.getBoundingClientRect().width >= whole && !c.querySelector('.chart-legend'));
  const least = (cell) => { const value = cell.querySelector('.fact-value'), was = value.style.cssText; value.style.cssText += ';inline-size:max-content'; const at = value.getBoundingClientRect().width; value.style.cssText = was; return at; };
  const half = (whole + 1 - parseFloat(getComputedStyle(band).columnGap)) / 2;
  for (const [cell, next] of alone.map((c) => [c, c.nextElementSibling]).filter(([, n]) => alone.includes(n))) {
    if (least(cell) <= half && least(next) <= half) found.push(`${cell.querySelector('.fact-label').textContent.trim()} and ${next.querySelector('.fact-label').textContent.trim()} take a row each where they would share one`);
  }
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
  if (led) {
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
        '{% section "Example machine" %}{% facts %}{% fact "Example settings" value="Applied and checked" %}'
        '{% endfacts %}{% facts %}{% fact "Example changes" value="Read only" detail="An example reason" %}'
        '{% heading %}<a href="/example/records/one/">example-record-one</a> {% muted %}Example device{% endmuted %}'
        '{% endfacts %}{% facts %}{% heading %}<a href="/example/records/two/">example-record-two</a> '
        "{% muted %}Example machine{% endmuted %}{% endfacts %}{% endsection %}"
    ),
    # A detail line naming something longer than its cell, cut at its end on
    # one line and read whole from its tip, over a line opening a tip of its
    # own in a cell four share, so each must be a target clear of the other.
    "detail-cut": Example(
        '{% card element="div" %}{% facts layout="band" %}{% fact "Example version" icon="layers" '
        'cut="registry.example.net/example-builds/example-app-server" %}<code>1.2.3</code>{% detail %}'
        '<small>{% muted tip="sha256:0123abcd" %}Pinned by digest{% endmuted %}{% dot %}built an example week ago</small>'
        '{% endfact %}{% fact "Example update" icon="deploy" %}Up to date{% detail %}<small>No newer version.</small>'
        "{% endfact %}"
        '{% fact "Example state" icon="activity" %}Up{% detail %}<small>Passing</small>{% endfact %}'
        '{% fact "Example risk" icon="shield" %}None known{% detail %}<small>Read an example hour ago</small>'
        "{% endfact %}{% endfacts %}{% endcard %}"
    ),
    # A domain's overview as the dashboard draws it, its lead figure with the
    # line of its recent readings beside it.
    "figure-trend": Example(
        '{% layout %}{% section "Example overview" %}'
        '{% facts layout="band" size="lead" items=items %}{% endsection %}{% endlayout %}',
        lambda: {
            "items": [
                Kpi(
                    "Example balance", "$12,480", "Across every example account", drawing=Trend((9.0, 11.0, 10.0, 12.5))
                ),
                Kpi("Example income", "$4,200"),
                Kpi("Example spending", "$3,100"),
                Kpi("Example saved", "26%"),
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
                Kpi(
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
                Kpi("Since yesterday", Phrase("+$120.00", Tone.GOOD)),
                Kpi("Available credit", Phrase("$8,000.00", Tone.NEUTRAL)),
                Kpi("Unrealized gain", Phrase("−$40.00", Tone.ATTENTION)),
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
    # A lead of three near the width it shares its line at, the figures after
    # it wordy: they wrap in their shares rather than one taking a row alone.
    "figure-lead-wordy": Example(
        '<div style="inline-size: 450px; max-inline-size: 100%">{% section "Example runs" %}'
        '{% facts layout="band" size="lead" items=items %}{% endsection %}</div>',
        lambda: {
            "items": [
                Kpi("Example distance", "1,284 mi", "Across 52 example runs"),
                Kpi("Example longest streak", "14 days", "Since the example spring season"),
                Kpi("Example average pace", "8:12 /mi", "Across every example run this year"),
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
                Kpi("Example net worth", "$1,284,560"),
                Kpi("Example income", "$8,410"),
                Kpi("Example saved", "31%"),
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
    "figure-parts-lead": Example(
        '{% section "Example standing" %}{% facts layout="band" size="lead" items=items %}{% endsection %}',
        _standing,
        premise=(_WHOLE_AND_EVEN, ".fact"),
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
    # Figures in a row of their own, as a report's year draws them: a line
    # that counts records leading to them, a figure that is its page's link,
    # one at zero, and a mark before a label.
    "figure-linked-line": Example(
        '{% card element="div" %}{% facts layout="band" size="large" items=items %}{% endcard %}',
        lambda: {
            "items": [
                Kpi("Example expenses", "$1,204.50", "12 example expenses", detail_url="/example/expenses/"),
                Kpi(Counted(3, "Example doc due", "Example docs due"), url="/example/docs/", icon="page"),
                Kpi(Counted(0, "Example asset", "Example assets"), detail="$0.00 total"),
            ]
        },
    ),
    # Facts ({% facts %}) in each layout and with each option; a new layout
    # or option of the tags comes with an entry here. A
    # zero beside a linked count stands on its value's line, as the Agents
    # card's counts do.
    # Values a domain object words (``Answer``), as a container's Upgrade card
    # draws them: a state over what it waits on and when it was asked, a
    # reason a check cannot run, a count in attention over why, opening each
    # thing it counts as code, a count opening the links it names, and a thing
    # said in phrases led by the one that asks something of a reader.
    "answered": Example(
        '{% card element="div" %}{% facts layout="band" %}'
        '{% fact "Example containers" icon="container" value=phrased %}'
        '{% fact "Example approval" icon="commit" value=waiting url="/example/run/" %}'
        '{% fact "Example new vulnerabilities" icon="info" value=unchecked %}'
        '{% fact "Example data" icon="layers" value=data %}'
        '{% fact "Example fixes" icon="shield" value=fixes %}'
        "{% endfacts %}{% endcard %}",
        lambda: {
            "phrased": Answer.of("3 of 3 running", Phrase("1 vulnerable", Tone.ATTENTION), "All up to date"),
            "waiting": Answer(
                Phrase("Waiting", Tone.ATTENTION),
                ("asked an example minute ago",),
            ),
            "unchecked": Answer(
                Phrase("Can't check", Tone.ATTENTION), ("example-builds/example-app publishes no package list",)
            ),
            "data": Answer(
                Phrase("2 mounts", Tone.ATTENTION),
                ("An example new version may rewrite it",),
                each=(Code("example_data"), Code("/srv/example")),
            ),
            "fixes": Answer(
                Phrase("2 known vulnerabilities", Tone.GOOD),
                each=(
                    EntityLink("GHSA-example-0001", "https://example.com/a", external=True),
                    EntityLink("GHSA-example-0002", "https://example.com/b", external=True),
                ),
            ),
        },
    ),
    "band": Example(
        '{% card element="div" %}{% facts layout="band" label="Example status" %}'
        '{% fact "Example rules" value=0 %}'
        '{% fact "Example held for approval" value=held url="/example/?held=1" %}'
        '{% fact "Example refused in the last day" value=13 url="/example/?refused=1" detail="An example detail" %}'
        "{% endfacts %}{% endcard %}",
        lambda: {"held": Phrase("2", Tone.ATTENTION)},
    ),
    "band-icons": Example(
        '{% card element="div" %}{% facts layout="band" %}'
        '{% fact "Example running" icon="container" %}12{% detail %}<small>on 3 example machines</small>{% endfact %}'
        '{% fact "Example version" icon="layers" %}<code>example-1.2.3</code>{% detail %}'
        "<small>example.com/example/image</small><small>Tag only</small>{% endfact %}"
        '{% fact "An example label long enough to wrap onto a second line in its cell" icon="shield" %}'
        '{% status findings href="/example/" %}{% detail %}<small>An example detail</small>{% endfact %}'
        '{% fact "Example checks" icon="check-circle" value=passing %}'
        "{% endfacts %}{% endcard %}",
        lambda: {"findings": Phrase("2\u00a0example findings", Tone.SERIOUS), "passing": Phrase("Passing", Tone.GOOD)},
    ),
    # Six facts, one of them a pin's change from one version to the next, as
    # a container's Upgrade card draws them: each version stands whole on its
    # line, the band counting its rows on a floor as wide as one.
    "band-pins": Example(
        '{% card element="div" %}{% facts layout="band" %}'
        '{% fact "Example request" icon="commit" value="#58" %}'
        '{% fact "Example pin" icon="deploy" %}'
        '{% include "partials/_change.html" with from="2024.11.3-example-ls45" to="2024.12.1-example-ls48" code=True only %}'
        "{% endfact %}"
        '{% fact "Example fixes" icon="shield" value="None known" %}'
        '{% fact "Example brings" icon="info" value="Nothing serious" %}'
        '{% fact "Example data" icon="layers" value="1 mount" %}'
        '{% fact "Example check" icon="check-circle" value="Its health check" %}'
        "{% endfacts %}{% endcard %}"
    ),
    # An identifier longer than its fact's bound beside a plain value, then
    # one linked outside, as a container's Version and Update facts draw
    # them: each wraps a chip to a line and stands on its row's baseline.
    "band-code": Example(
        '{% card element="div" %}{% facts layout="band" %}'
        '{% fact "Example running" icon="activity" value="Up 1 week" %}'
        '{% fact "Example version" icon="layers" %}<code>{{ tag }}</code>{% endfact %}'
        "{% endfacts %}{% endcard %}"
        '{% card element="div" %}{% facts layout="band" %}'
        '{% fact "Example running" icon="activity" value="Up 1 week" %}'
        '{% fact "Example update" icon="deploy" %}{% entity url|outside label=tag code=True %}{% endfact %}'
        "{% endfacts %}{% endcard %}",
        {"tag": "2024.11.3-example2404-ls45-example-build", "url": "https://example.com/releases/2024.11.3"},
    ),
    # A band of one kind of value, as a machine's load is drawn: each a plain
    # reading under its mark, with a line saying what it is of.
    "band-readings": Example(
        '{% card element="div" %}{% facts layout="band" %}'
        '{% fact "Example containers" icon="container" value="9 of 9 running" detail="1 has an update" %}'
        '{% fact "Example memory" icon="activity" value="48%" detail="3.8 GB of 8.0 GB" %}'
        '{% fact "Example storage" icon="layers" value="38.2 GB" detail="Layers, volumes and build cache" %}'
        '{% fact "Example uptime" icon="clock" value="12 days" detail="Since Nov 5" %}'
        "{% endfacts %}{% endcard %}"
    ),
    # Counts as the events Worker's band draws them, one a figure held to its
    # counted word that is wider than the narrowest cell: it stands whole on
    # its line, the band counting its rows on a floor as wide as it. One
    # counts many things, which its value opens as a list, so its cell is
    # no taller than the cells beside it however many there are.
    "band-counted": Example(
        '{% card element="div" %}{% facts layout="band" %}'
        '{% fact "Example version" value="14" %}{% fact "Example routes" value="Current" %}'
        '{% fact "Example invocations" value="1284" %}{% fact "Example errors" value="3" %}'
        '{% fact "Example bindings" value=bindings %}'
        '{% fact "Example route" value=route %}{% fact "Example refusing route" value=refusing %}'
        '{% fact "Example other route" value=other %}'
        '{% fact "Example reading" value="Last read just now" %}'
        "{% endfacts %}{% endcard %}",
        lambda: {
            "bindings": Answer(
                "12 bindings",
                each=tuple(f"EXAMPLE_BINDING_{number} (secret_text)" for number in range(1, 13)),
            ),
            "route": _route(12340, 3, ((413, 1),)),
            "refusing": _route(0, 34, (), unsigned_last_hour=4),
            "other": _route(2, 0, ()),
        },
    ),
    # A page's headline figures (`size="large"`), two drawn as well as said,
    # standing alone and in a section's frame.
    "band-figures": Example(
        '{% card element="div" %}{% facts layout="band" size="large" label="Example estate" %}'
        '{% fact "Example hosts online" icon="server" value="7 of 10" detail="3 example hosts offline" drawing=hosts %}'
        '{% fact "Example runs" icon="activity" value="4 of 6" detail="The last six example runs" drawing=runs %}'
        '{% fact "Example certificate" icon="lock" value="24 days" detail=expiry %}'
        '{% fact "Example connections" icon="network" value=12 url="/example/" %}'
        "{% endfacts %}{% endcard %}"
        '{% section "Example estate" %}{% facts layout="band" size="large" %}'
        '{% fact "Example hosts online" icon="server" value="7 of 10" detail="3 example hosts offline" drawing=hosts %}'
        '{% fact "Example runs" icon="activity" value="4 of 6" detail="The last six example runs" drawing=runs %}'
        '{% fact "Example certificate" icon="lock" value="24 days" detail=expiry %}'
        '{% fact "Example connections" icon="network" value=12 url="/example/" %}'
        "{% endfacts %}{% endsection %}",
        lambda: {"hosts": hosts(), "runs": runs(), "expiry": dotted("example-com", "Dec 11")},
    ),
    # A range beside its unit, and a phrase, in a cell held narrow, as the
    # three under a lead hold it on a phone: each wraps, its lines clear of each other.
    # The values come as a view hands them, so the filter reads them as text:
    # a literal in a template is already markup, which it passes as it is.
    "band-wrapped": Example(
        '<div style="inline-size: 80px">{% facts layout="band" size="large" %}'
        '{% fact "Example range" value=range %}{% fact "Example phrase" value=phrase %}'
        "{% endfacts %}</div>",
        {"range": "10.5–12.5 mi", "phrase": "up to 2 a week"},
        premise=(_ONE_LINE, ".fact-value"),
    ),
    # A detail given as lines, one holding a link among its words and one a link alone.
    "band-lines": Example(
        '{% card element="div" %}{% facts layout="band" %}'
        '{% fact "Example certificate" value="example-com" url="/example/" detail=lines icon="lock" %}'
        '{% fact "Example health" icon="activity" %}{% status passing %}{% detail %}'
        '<small>Forwards to example-app on <a href="/example/host/">example-host-01</a>.</small>'
        "<small>Read an example minute ago</small>"
        '<small><a href="/example/before/"><code>0123abc</code></a></small>{% endfact %}'
        "{% endfacts %}{% endcard %}",
        lambda: {"lines": ("Example issuer", "24 example days left"), "passing": Phrase("Passing", Tone.GOOD)},
    ),
    # A card's summary line, as the dashboard's counts across HQ draw it: a
    # zero, a linked count, a toned count, one with its detail, a count of one
    # saying its label for one, enough to wrap at a phone's width.
    "inline": Example(
        '{% card element="div" %}{% facts layout="inline" label="Example summary" %}'
        "{% for card in cards %}{% fact card.label value=card.value url=card.url detail=card.detail %}"
        "{% endfor %}{% endfacts %}{% endcard %}",
        lambda: {
            "cards": checked_cards(
                "example",
                (
                    {"id": "rules", "label": Counted(0, "Example rule", "Example rules"), "url": "/example/"},
                    {
                        "id": "waiting",
                        "label": Counted(1, "Example device waiting", "Example devices waiting"),
                        "url": "/example/?waiting=1",
                        "detail": Phrase("Example approval needed", Tone.SERIOUS),
                    },
                    {
                        "id": "updates",
                        "label": Counted(2, "Example open update", "Example open updates"),
                        "url": "/example/updates/",
                        "detail": "2 example alerts with no update open",
                    },
                    {
                        "id": "drafts",
                        "label": Counted(1, "Example draft", "Example drafts"),
                        "url": "/example/drafts/",
                        "detail": "22 published",
                    },
                    {
                        "id": "expenses",
                        "label": "Example expenses",
                        "value": "$1,204.50",
                        "url": "/example/expenses/",
                        "detail": "All deductible est.",
                    },
                ),
            )
        },
        premise=(_WHOLE, ".fact"),
    ),
    # A few short pairs, one of them a long address that wraps in its own
    # value's track as the pairs go across the page.
    "list": Example(
        '{% facts layout="list" %}'
        '{% fact "Address" %}<code>https://hq.example.com/mcp/</code>{% endfact %}'
        '{% fact "Sign-in" %}<a href="/example/">{{ sign_in }}</a>{% endfact %}'
        '{% fact "Protocol" %}<code>2025-06-18</code>{% endfact %}'
        "{% endfacts %}",
        {"sign_in": "https://auth.example.com/application/o/example-hq-agent/.well-known/openid-configuration"},
    ),
    # Identifiers that wrap in a list held narrow, code, a bare path, an
    # entity's name, one linked outside and a digest the value opens on with
    # words after it, each under a fact of one line: every value stands on
    # its label's line, clear of the fact above it.
    "list-identifiers": Example(
        '<div style="max-inline-size: 300px">{% facts %}'
        '{% fact "Example name" value="example-01" %}'
        '{% fact "Example image" %}<code>{{ image }}</code>{% endfact %}'
        '{% fact "Example kind" value="Renewal" %}'
        '{% fact "Example path" value=path %}'
        '{% fact "Example port" value="8123" %}'
        '{% fact "Example serves" %}{% entity service %}{% endfact %}'
        '{% fact "Example state" value="Running" %}'
        '{% fact "Example update" %}{% entity url|outside label=tag code=True %}{% endfact %}'
        '{% fact "Example source" value="Example" %}'
        '{% fact "Example account" value=account %}'
        "{% endfacts %}</div>",
        lambda: {
            "account": "0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef on example",
            "image": "registry.example.com/example-team/example-image:2024.11.3-example-build",
            "path": "example-vault/renewals/example-renewal-with-a-long-name.md",
            "service": EntityLink(
                label="example-automation-dashboard.example.com", url="/example/", kind_label="Service"
            ),
            "tag": "2024.11.3-example2404-ls45-example-build",
            "url": "https://example.com/releases/2024.11.3",
        },
        premise=(_ONE_LINE, ".fact:nth-child(even) > .fact-value"),
    ),
    # Labels longer than their column in a list held narrow, as a sign-in
    # service's clients are drawn: an identifier that wraps beside a value of
    # several lines, between two shorter ones, and words that wrap beside a
    # value of one line. Each label stands in its own row, clear of the fact
    # above it.
    "list-labels": Example(
        '<div style="max-inline-size: 300px">{% facts %}'
        "{% for client, said in clients %}{% fact client %}{% listed said %}{% endfact %}{% endfor %}"
        '{% fact "Example setting read from its environment" value="On" %}'
        '{% fact "Example kind" value="Client" %}'
        "{% endfacts %}</div>",
        lambda: {
            "clients": (
                ("example-client", dotted("1 example key", "Replay protection on", "No secret", "Any user")),
                ("example-client-manager", dotted("1 example key", "Replay protection on", "No secret", "Any user")),
                ("example-runner", dotted("No secret", "Device code on", "Groups admins")),
            ),
        },
    ),
    # Short facts in a section across the page, one with its detail under
    # its value, as a proposal's commit is drawn: the pairs go across the
    # frame rather than down its start, in columns every row shares. Then
    # seven, which wrap onto rows whose labels stand under the row's above.
    "list-across": Example(
        '{% section "Example change" %}{% facts %}'
        '{% fact "Commit" %}<code>0123456789ab</code>{% detail %}<small>on main</small>{% endfact %}'
        '{% fact "Committer" value="example-maintainer" %}'
        '{% fact "Signature" value="Verified by an example" %}'
        '{% fact "Scanned" value="Nov 11, 10:31 PM" %}'
        "{% endfacts %}{% endsection %}"
        '{% section "Example record 2" %}{% facts %}'
        '{% fact "Example name" value="example-01" %}'
        '{% fact "Example address" value="192.0.2.10" detail="Read an example minute ago" %}'
        '{% fact "Example kind" value="Container" %}'
        '{% fact "Example owner" value=none %}'
        '{% fact "Example port" value="8123" %}'
        '{% fact "Example state" value="Running" %}'
        '{% fact "Example image" %}<code>registry.example.com/example-team/example-image:2024.11.3</code>{% endfact %}'
        "{% endfacts %}{% endsection %}",
        {"none": None},
    ),
    # Each kind of value a list holds, the last two a link among words.
    "list-many": Example(
        "{% facts %}"
        '{% fact "Example name" value="example-01" %}'
        '{% fact "Example address" value="192.0.2.10" detail="Read an example minute ago" %}'
        '{% fact "Example owner" value=none %}'
        '{% fact "Example count" value=0 %}'
        '{% fact "Example link" value="example.com" url="/example/" %}'
        '{% fact "An example label long enough to take its column\'s room" value="Example value" %}'
        '{% fact "Example list" %}{% list kind="dots" %}<li>example-one</li><li>example-two</li>'
        "<li>example-three</li>{% endlist %}{% endfact %}"
        '{% fact "Example prose" %}An example value that is a sentence long enough to wrap onto a second '
        "line at the narrower widths, as a reading's note does.{% endfact %}"
        '{% fact "Example forward" %}<code>192.0.2.10:8080</code> on <a href="/example/host/">example-host-01</a>'
        "{% endfact %}"
        '{% fact "Example runs on" %}<a href="/example/host/">example-host-01</a> {% muted %}Example host{% endmuted %}'
        "{% endfact %}"
        "{% endfacts %}",
        {"none": None},
    ),
    # A run of links long enough to wrap, as a record's relationships list
    # what each phrase reaches: every line a target tall.
    "list-links": Example(
        "{% facts %}"
        '{% fact "Example forwards to" %}{% list kind="dots" %}'
        '<li><a href="/example/one/">example-app-one</a></li><li><a href="/example/two/">example-app-two</a></li>'
        '<li><a href="/example/three/">example-app-three</a></li><li><a href="/example/four/">example-four</a></li>'
        '<li><a href="/example/five/">example-five</a></li><li><a href="/example/six/">example-app-six</a></li>'
        "{% endlist %}{% endfact %}"
        "{% endfacts %}"
    ),
    # A list on the page and one in a disclosure under it, as a resource's
    # other settings are drawn: the list opened to read more sits closer.
    "list-compact": Example(
        '{% section "Example settings" %}{% facts %}'
        '{% fact "Example name" value="example-01" %}'
        '{% fact "Example image" %}<code>{{ image }}</code>{% endfact %}'
        "{% endfacts %}"
        '{% section "Example other settings" fold=True open=True %}{% facts %}'
        '{% fact "Example port" value="8123" %}'
        '{% fact "Example restart" value="unless-stopped" %}'
        '{% fact "Example network" %}<code>example-network</code>{% endfact %}'
        "{% endfacts %}{% endsection %}{% endsection %}",
        {"image": "registry.example.com/example-team/example-image:2024.11.3"},
        premise=(_TIGHTER, ".facts-list"),
    ),
    # A list's fact whose names are a panel its value opens, as a project's
    # branch rules are drawn: the value and a toned line under it, the names
    # read in place.
    "list-panel": Example(
        '{% section "Example repository" %}{% facts %}'
        '{% fact "Example updates" value="Off" %}'
        '{% fact "Example changes" id="example-rules" %}Pull request and 3 checks'
        '{% detail %}<small>{% status "2 checks not required" tone="attention" %}</small>'
        '{% panel %}{% facts %}{% fact "Required" %}{% list kind="dots" %}<li>lint</li><li>test</li><li>scan</li>'
        '{% endlist %}{% endfact %}{% fact "Not required" %}{% list kind="dots" %}<li>example-one</li>'
        '<li>example-two</li>{% endlist %}{% endfact %}{% fact "Force-push" value="Blocked" %}{% endfacts %}'
        "{% endfact %}"
        '{% fact "Example runner" %}Idle{% detail %}<small>example-host-01</small>{% endfact %}'
        "{% endfacts %}{% endsection %}",
    ),
    # A band of facts beside a page's title, as the dashboard's glance draws it.
    "band-glance": Example(
        '{% include "partials/_page_head.html" %}{% section "Example section" %}<p>An example line.</p>{% endsection %}',
        lambda: {
            "page": Page(title="Example glance"),
            "page_aside": _Drawn(_GLANCE),
            "hours": _hours(),
            # The connection's checks as its fact says them, a run in the tone that asks.
            "checks": Listed(
                Phrase("1 example check failed", Tone.ATTENTION), Phrase("2 not confirmed", Tone.ATTENTION)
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
            "page_aside": _Drawn(_GLANCE_EMPTY),
            "not_set_up": NOT_SET_UP,
            "never": NotRead("Example"),
        },
        heads_the_page=True,
    ),
    # Two readings by the title stand together, a column each as wide as
    # four would take.
    "band-glance-two": Example(
        '{% include "partials/_page_head.html" %}{% section "Example section 3" %}<p>An example line.</p>{% endsection %}',
        lambda: {"page": Page(title="Example glance"), "page_aside": _Drawn(_GLANCE_TWO)},
        heads_the_page=True,
    ),
    # A strip of small figures, more than one line holds in a narrow box.
    "band-small": Example(
        '<div style="inline-size: 240px">{% facts layout="band" size="small" items=hours label="Example hours" %}</div>',
        lambda: {"hours": _hours()},
    ),
}
