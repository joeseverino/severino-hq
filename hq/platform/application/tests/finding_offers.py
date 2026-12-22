"""One finding read through every door HQ offers its presses at, by each kind of reader."""

from dataclasses import replace
from unittest import TestCase

from hq.platform.application.action_links import Press
from hq.platform.application.dashboard import estate_rows, offered_rows
from hq.platform.application.findings.derived import offered_finding, serialize_finding
from hq.platform.application.findings.model import Finding
from hq.platform.application.security import WEB_INTERFACE, Principal, cli_principal
from hq.platform.application.ui import ended
from hq.platform.core.testing import MCP_READER
from hq.platform.mcp.finding_actions import agent_finding

# An agent granted everything, whose calls HQ may still hold for a person.
GRANTED = replace(cli_principal(), actor="example-agent", interface="mcp")
# A person signed in to the browser, whose press is its own approval.
OPERATOR = replace(cli_principal(), interface=WEB_INTERFACE)


def every_door_offers_one_answer(case: TestCase, finding: Finding) -> int:
    """Holds a page's row, the queue's, the API's answer and MCP's to one
    answer for ``finding``, as a derivation raised it: an operator offered
    each of its presses, an agent with the grant the same ones, held where its
    call would wait, and one without none of them, told each is an operator's.
    How many presses that last one was told of."""

    presses = [step for step in finding.steps if isinstance(step, Press) and step.page is None]
    offers = {reader: _read(case, finding, reader) for reader in (OPERATOR, GRANTED, MCP_READER)}
    case.assertEqual([name for name, *_ in offers[OPERATOR]], [press.capability for press in presses])
    case.assertFalse([name for name, *_, held in offers[OPERATOR] if held], "an operator's press waits for no one")
    case.assertEqual([each[:-1] for each in offers[GRANTED]], [each[:-1] for each in offers[OPERATOR]])
    kept = [press for press in presses if not press.spec.permitted_to(MCP_READER)]
    case.assertFalse({press.capability for press in kept} & {name for name, *_ in offers[MCP_READER]})
    told = [getattr(step, "text", "") for step in offered_finding(finding, MCP_READER).steps]
    case.assertLessEqual({ended(f"An operator can {press.wanted}") for press in kept}, set(told))
    return len(kept)


def _read(case: TestCase, finding: Finding, reader: Principal) -> list[tuple[str, str, bool]]:
    """Each press ``reader`` is offered for ``finding``, as every door says it: its command, its refusal, whether it is held."""

    shown = offered_finding(finding, reader)
    doors = {
        "page": estate_rows((shown,))[0]["steps"],
        "queue": offered_rows(estate_rows((finding,)), reader)[0]["steps"],
        "API": serialize_finding(shown)["steps"],
    }
    links = {
        door: [step["link"] for step in steps if step["kind"] == "press" and step["link"]["capability"]]
        for door, steps in doors.items()
    }
    said = {
        door: [(each["capability"], each["refusal"], each["held"]) for each in held] for door, held in links.items()
    }
    said["MCP"] = [
        (step["call"]["arguments"]["name"], step["refusal"], step["held"])
        for step in agent_finding(shown)["steps"]
        if step["kind"] == "press"
    ]
    page, queue = (
        [each["steps"] for each in row["consequences"]]
        for row in (estate_rows((shown,))[0], offered_rows(estate_rows((finding,)), reader)[0])
    )
    case.assertEqual(page, queue, "what follows from it is offered as it is")
    for door, offered in said.items():
        case.assertEqual(offered, said["queue"], f"{door} offers {reader.actor} what the queue does")
    return said["queue"]
