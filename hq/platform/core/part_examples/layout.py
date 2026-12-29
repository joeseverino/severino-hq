"""The layout's examples: each kind, holding the runs of sections a page gives it."""

from hq.platform.application.tables import Fact
from hq.platform.core.part_examples import NAMED, NARROW, NUMBERED, Framed, table
from hq.platform.core.part_examples.charts import readings
lazy from hq.platform.application.tables import DataTable, Field


def _sections(*sections: tuple[str, str]) -> str:
    """Sections each named and holding what it is given."""

    return "".join(f'{{% section "{heading}" %}}{body}{{% endsection %}}' for heading, body in sections)


def _flow(*sections: tuple[str, str]) -> str:
    return "{% layout %}" + _sections(*sections) + "{% endlayout %}"


# A wide section's body: a table of four columns, which takes the whole row.
_WIDE = "{% data_table hosts %}"


def _hosts() -> dict[str, DataTable]:
    columns = ("Name", Field("State", drop=3), Field("Address", drop=1), Field("Seen", drop=2))
    return {"hosts": table("Example hosts", columns, ("example-01", "Online", "192.0.2.10", "Today"))}


# A route's body: a part that asks for more room before it shares a row.
_ROUTE = (
    '{% check_ladder route=True %}{% check_rung state="met" kind="Device" %}example-laptop{% more %}Details'
    "{% body %}<p>Read from example readings, just now</p>{% endcheck_rung %}"
    '{% check_rung icon="proxy" kind="Proxy" %}example-proxy-01{% detail %}192.0.2.214{% endcheck_rung %}'
    "{% endcheck_ladder %}"
)


# A long section's body: more than a narrow one holds.
_LONG = NUMBERED.format(6)


# Each flow's sections stand in rows none of which holds one alone under a
# fuller one.
_NONE_ALONE = """(flows) => [...document.querySelectorAll(flows)].flatMap((flow) => {
  const rows = new Map();
  for (const member of flow.querySelectorAll(':scope > section')) {
    const top = Math.round(member.getBoundingClientRect().top);
    rows.set(top, (rows.get(top) ?? 0) + 1);
  }
  const counts = [...rows.values()];
  return counts.at(-1) === 1 && Math.max(...counts) > 1 ? [`its sections stand ${counts.join(' over ')}`] : [];
})"""


# Each flow's section that shares its row is at least as wide as the basis
# it sets on itself.
_KEEPS_BASIS = """(flows) => [...document.querySelectorAll(flows)].flatMap((flow) => {
  const members = [...flow.querySelectorAll(':scope > section')];
  const top = (member) => Math.round(member.getBoundingClientRect().top);
  const root = parseFloat(getComputedStyle(document.documentElement).fontSize);
  return members.filter((member) => members.some((other) => other !== member && top(other) === top(member))).flatMap((member) => {
    const basis = getComputedStyle(member).getPropertyValue('--flow-basis').trim();
    const least = parseFloat(basis) * (basis.endsWith('rem') ? root : 1);
    const width = member.getBoundingClientRect().width;
    return width < least - 0.5 ? [`${member.querySelector('h2, h3').textContent.trim()} shares a row at ${Math.round(width)}px, under its ${basis}`] : [];
  });
})"""


LAYOUT_STATES = {
    # Sibling sections in the flow: two, three and four narrow ones share a
    # row as far as the box holds them, four as four, two over two or one to
    # a row, and a wide one, written ahead of the narrow ones, takes the row
    # before they share theirs.
    "flow-two": Framed(_flow(("Example identity", NARROW), ("Example link", NARROW))),
    "flow-three": Framed(_flow(("Example identity 2", NARROW), ("Example link 2", NARROW), ("Example path", NARROW))),
    "flow-four": Framed(
        _flow(
            ("Example identity 3", NARROW),
            ("Example link 3", NARROW),
            ("Example path 2", NARROW),
            ("Example device", NARROW),
        ),
        premise=(_NONE_ALONE, ".section-flow"),
    ),
    "flow-wide": Framed(
        _flow(("Example hosts", _WIDE), ("Example identity 4", NARROW), ("Example link 4", NARROW)), _hosts
    ),
    # Four counted into rows, one a route that asks for more room before it
    # shares a row: it keeps that room.
    "flow-route": Framed(
        _flow(
            ("Example identity 9", NAMED.format(5)),
            ("Example path 8", _ROUTE),
            ("Example link 8", NAMED.format(6)),
            ("Example device 3", NAMED.format(7)),
        ),
        premise=(_KEEPS_BASIS, ".section-flow"),
    ),
    # A section that says how to read it beside a taller one: the row ends
    # both together, and the foot stands at the bottom of its frame.
    "flow-foot": Framed(
        _flow(("Example identity 5", NARROW + "{% foot %}Example of how to read it."), ("Example link 5", _LONG))
    ),
    # A section that holds a closed fold beside a taller one: they end together.
    "flow-fold": Framed(
        _flow(
            ("Example identity 10", '{% section "Example keys" fold=True %}<p>An example key.</p>{% endsection %}'),
            ("Example link 9", _LONG),
        )
    ),
    "row": Framed(
        '{% layout kind="row" %}{% button "Example save" submit=True %}<span>An example word</span>{% endlayout %}'
    ),
    # A page's totals beside its trend as a reader opened its data: the chart
    # grows by its table, and the totals keep the height they had.
    "flow-opened": Framed(
        '{% layout %}{% section "Example totals" %}{% facts layout="band" size="lead" items=totals %}'
        "{% foot %}Example of how to read it.{% endsection %}"
        '{% include "partials/_chart.html" with chart=trend data_open=True %}{% endlayout %}',
        lambda: {
            "totals": [Fact("Example net worth", "$15,500.00", "+$1,240.00 in the last 30 days")],
            "trend": readings("Example trend", "Example readings over a month.", "Example", unit="$", days=30),
        },
    ),
    # A main with its companion, a flow of sections drawn as its aside: the
    # companion sized to what it holds, the two sections pairing once they
    # wrap under the main.
    "split": Framed(
        '{% layout kind="split" id="example-split" data_example="example" %}'
        + _sections(("Example records", _LONG))
        + "{% layout aside=True %}"
        + _sections(("Example identity 6", NARROW), ("Example link 6", NARROW))
        + "{% endlayout %}{% endlayout %}"
    ),
}
