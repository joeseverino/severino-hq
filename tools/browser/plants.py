"""Every survey check held to its own examples: the plants it must find and the markup it must pass."""

import json
from typing import override

from hq.platform.core.test_runner import browser_engine
from tools.browser.gate import BrowserGate
from tools.browser.probes import Plant
from tools.browser.reading import probe, taken
from tools.browser.survey import example_page, examples, findings_of, geometry_probes

# Two lines drawn over each other in the page, and two in a popover its button
# shows over them: what the page holds beneath a popover is the page's.
_OVER_AND_BENEATH = "/".join(("popover", "over-and-beneath"))
_LINE = '<p style="position: fixed; top: {}; left: 40px; margin: 0">example {}</p>'
_A_POPOVER_OVER_A_CLASH = (
    _LINE.format("300px", "clashed")
    + _LINE.format("300px", "under")
    + '<button popovertarget="example-popover">Example</button><div id="example-popover" popover>'
    + _LINE.format("400px", "first")
    + _LINE.format("400px", "second")
    + "</div>"
)


def unmatched(finds, found):
    """What of ``finds`` no finding holds, and the findings left over, each
    finding standing for at most one of ``finds``: a matching found by
    augmenting paths, so a finding that holds two texts is never spent on
    the wrong one."""

    # The text each finding stands for, by the finding's place.
    taker: dict[int, int] = {}

    def take(place, seen):
        for at, line in enumerate(found):
            if at in seen or finds[place] not in str(line):
                continue
            seen.add(at)
            if at not in taker or take(taker[at], seen):
                taker[at] = place
                return True
        return False

    missing = [want for place, want in enumerate(finds) if not take(place, set())]
    return missing, [line for at, line in enumerate(found) if at not in taker]


class CheckExampleTests(BrowserGate):
    """Each check's examples, each drawn alone on a page of its own, since an
    example's markup reaches the whole page (a box placed in the window, a
    modal that makes the rest inert) and so would reach another's. The
    pages load one after another in one context with script and one
    without, every request answered from memory."""

    @classmethod
    @override
    def render(cls):
        drawn = {page: example_page(example) for page, (_check, example, _probe) in examples().items()}
        return drawn | {_OVER_AND_BENEATH: probe(_A_POPOVER_OVER_A_CLASH)}

    def test_every_check_finds_its_plants_and_passes_its_clear(self):
        """A plant is found as it says, each finding once and nothing more;
        markup a check must pass draws no finding of it."""

        drawn = examples()
        self.assertTrue(drawn, "no check declares an example")
        for scripted, touch in ((False, False), (True, False), (False, True)):
            self.start(java_script_enabled=scripted, has_touch=touch)
            for page, (check, example, read) in drawn.items():
                if (example.scripted, example.touch) != (scripted, touch) or example.engine not in (
                    "",
                    browser_engine(),
                ):
                    continue
                with self.subTest(rule=check, page=page, width=example.width):
                    self.open(page, example.width)
                    self.set_up_example(example)
                    probes = [read, *([example.premise] if example.premise else [])]
                    outcome, *premise = self.timed_outcomes(probes)
                    if premise and (short := taken(premise[0])):
                        self.fail(f"{page} falls short of the case it is drawn for: {json.dumps(short)}")
                    returned, value = outcome[:2]
                    found = findings_of(check, returned, value)
                    finds = example.finds if isinstance(example, Plant) else ()
                    missing, more = unmatched(finds, found)
                    if missing or more:
                        said = json.dumps({"not found": missing, "found beside": more}, indent=1)
                        again = self.rerun({"page": page, "width": example.width})
                        self.fail(f"{check} on {page}: {said}\nLooked at by: {again}")

    def test_a_shown_popover_is_judged_by_what_it_adds(self):
        """A popover is charged with the lines it draws over each other, and
        never with what already overlaps in the page beneath it."""

        self.start(java_script_enabled=True)
        self.open(_OVER_AND_BENEATH, 1360)
        probes = {"overlapping text": geometry_probes()["overlapping text"]}
        found = self.added_by_each_popover(lambda: self.checked(probes))
        shown = "overlapping text, with #example-popover shown"
        self.assertEqual(list(found), [shown])
        self.assertEqual(unmatched(('"example first"',), found[shown]), ([], []))
