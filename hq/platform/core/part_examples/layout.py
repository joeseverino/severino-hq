"""The layout's examples: each kind, holding the runs of sections a page gives it."""

from hq.platform.core.part_examples import NARROW, table
from hq.platform.core.part_examples.charts import readings, weeks
from hq.platform.core.template_parts import Example
lazy from hq.platform.application.card_items import Kpi
lazy from hq.platform.application.tables import DataTable, TableColumn


def _sections(*sections: tuple[str, str]) -> str:
    """Sections each named and holding what it is given."""

    return "".join(f'{{% section "{heading}" %}}{body}{{% endsection %}}' for heading, body in sections)


def _flow(*sections: tuple[str, str]) -> str:
    return "{% layout %}" + _sections(*sections) + "{% endlayout %}"


def _named(n: int) -> str:
    """A narrow section's body naming a thing of its own."""

    return f'{{% facts %}}{{% fact "Example name" value="example-{n + 10}" %}}{{% endfacts %}}'


# A wide section's body: a table of four columns, which takes the whole row.
_WIDE = "{% data_table hosts %}"


def _hosts() -> dict[str, DataTable]:
    columns = ("Name", TableColumn("State", drop=3), TableColumn("Address", drop=1), TableColumn("Seen", drop=2))
    return {"hosts": table("Example hosts", columns, ("example-01", "Online", "192.0.2.10", "Today"))}


# A route's body: a part that asks for more room before it shares a row.
_ROUTE = (
    '{% check_ladder route=True %}{% check_rung state="met" kind="Device" %}example-laptop{% more %}Details'
    "{% body %}<p>Read from example readings, just now</p>{% endcheck_rung %}"
    '{% check_rung icon="proxy" kind="Proxy" %}example-proxy-01{% detail %}192.0.2.214{% endcheck_rung %}'
    "{% endcheck_ladder %}"
)


# A long section's body: more facts than a narrow one holds.
_LONG = (
    "{% facts %}"
    + "".join(f'{{% fact "Example fact {n}" value="example-{n:02}" %}}' for n in range(1, 7))
    + "{% endfacts %}"
)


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
    "flow-two": Example(_flow(("Example identity", NARROW), ("Example link", NARROW))),
    "flow-three": Example(_flow(("Example identity 2", NARROW), ("Example link 2", NARROW), ("Example path", NARROW))),
    "flow-four": Example(
        _flow(
            ("Example identity 3", NARROW),
            ("Example link 3", NARROW),
            ("Example path 2", NARROW),
            ("Example device", NARROW),
        ),
        premise=(_NONE_ALONE, ".section-flow"),
    ),
    "flow-wide": Example(
        _flow(("Example hosts", _WIDE), ("Example identity 4", NARROW), ("Example link 4", NARROW)), _hosts
    ),
    # A wide one ahead of four narrow ones: the narrow ones are counted into
    # rows as four, the wide one apart.
    "flow-wide-four": Example(
        _flow(
            ("Example hosts 4", _WIDE),
            *((f"Example short {n}", _named(n)) for n in range(1, 5)),
        ),
        lambda: {"hosts": table("Example hosts", ("Name", "State", "Zone", "Seen"), ("x1", "Up", "A", "Now"))},
        premise=(_NONE_ALONE, ".section-flow"),
    ),
    # Four counted into rows, one a route that asks for more room before it
    # shares a row: it keeps that room.
    "flow-route": Example(
        _flow(
            ("Example identity 9", _named(5)),
            ("Example path 8", _ROUTE),
            ("Example link 8", _named(6)),
            ("Example device 3", _named(7)),
        ),
        premise=(_KEEPS_BASIS, ".section-flow"),
    ),
    # A section that says how to read it beside a taller one: the row ends
    # both together, and the foot stands at the bottom of its frame.
    "flow-foot": Example(
        _flow(("Example identity 5", NARROW + "{% foot %}Example of how to read it."), ("Example link 5", _LONG))
    ),
    # A domain's charts, a row of their own, each at the width it keeps its scale.
    "charts": Example(
        '{% layout kind="charts" %}{% include "partials/_chart.html" with chart=pace %}'
        '{% include "partials/_chart.html" with chart=weeks %}{% endlayout %}',
        lambda: {
            "pace": readings("Example pace", "Example readings over a week.", "Easy", "Hard"),
            "weeks": weeks("Example weeks", "Example minutes each week."),
        },
    ),
    # A pair, like beside like: a table beside a list of facts as long.
    "pair": Example(
        '{% layout kind="pair" %}'
        + _sections(("Example hosts 2", _WIDE), ("Example facts", _LONG))
        + "{% endlayout %}",
        _hosts,
    ),
    # A page's totals beside its trend as a reader opened its data: the chart
    # grows by its table, and the totals keep the height they had.
    "pair-opened": Example(
        '{% layout kind="pair" %}{% section "Example totals" %}{% facts layout="band" size="lead" items=totals %}'
        "{% foot %}Example of how to read it.{% endsection %}"
        '{% include "partials/_chart.html" with chart=trend data_open=True %}{% endlayout %}',
        lambda: {
            "totals": [Kpi("Example net worth", "$15,500.00", "+$1,240.00 in the last 30 days")],
            "trend": readings("Example trend", "Example readings over a month.", "Example", unit="$", days=30),
        },
    ),
    # Facts beside a table long enough to run past them: the facts keep the
    # height they have.
    "pair-long": Example(
        '{% layout kind="pair" %}'
        + _sections(("Example identity 7", NARROW + "{% foot %}Example of how to read it."), ("Example hosts 3", _WIDE))
        + "{% endlayout %}",
        lambda: {
            "hosts": table(
                "Example hosts",
                ("Name", TableColumn("State", drop=3), TableColumn("Address", drop=1), TableColumn("Seen", drop=2)),
                *((f"example-{n:02}", "Online", f"192.0.2.{n}", "Today") for n in range(1, 13)),
            )
        },
    ),
    # A main with its companion, a flow of sections drawn as its aside: the
    # companion sized to what it holds, the two sections pairing once they
    # wrap under the main.
    "split": Example(
        '{% layout kind="split" id="example-split" data_example="example" %}'
        + _sections(("Example records", _LONG))
        + "{% layout aside=True %}"
        + _sections(("Example identity 6", NARROW), ("Example link 6", NARROW))
        + "{% endlayout %}{% endlayout %}"
    ),
}
