"""One finding read through every door HQ offers its presses at, by each kind of reader."""

from dataclasses import replace
from unittest import TestCase

from hq.platform.application.action_links import Press
from hq.platform.application.dashboard import estate_rows
from hq.platform.application.findings.derived import offered_finding
from hq.platform.application.findings.model import Finding
from hq.platform.application.findings.told import AGENT_FINDING, FINDING, told
from hq.platform.application.security import WEB_INTERFACE, Principal, cli_principal
from hq.platform.application.ui import ended
from hq.platform.core.testing import MCP_READER


def every_door_offers_one_answer(case: TestCase, finding: Finding) -> int:
    """Holds its row, the API's answer and MCP's to one
    answer for ``finding``, as a derivation raised it: an operator offered
    each of its presses, an agent with the grant the same ones but those only a
    person may ever press, held where its call would wait, and one without none of them, told each is an operator's.
    How many presses that last one was told of."""

    # Both hold everything installed as this is asked. A press of the operator's is its own approval.
    operator = replace(cli_principal(), interface=WEB_INTERFACE)
    granted = replace(cli_principal(), actor="example-agent", interface="mcp")
    presses = [step for step in finding.steps if isinstance(step, Press) and step.page is None]
    offers = {reader: _read(case, finding, reader) for reader in (operator, granted, MCP_READER)}
    case.assertEqual([name for name, *_ in offers[operator]], [press.capability for press in presses])
    case.assertFalse([name for name, *_, held in offers[operator] if held], "an operator's press waits for no one")
    persons = {press.capability for press in presses if not press.spec.permitted_to(granted)}
    agents = [each[:-1] for each in offers[operator] if each[0] not in persons]
    case.assertEqual([each[:-1] for each in offers[granted]], agents)
    kept = [press for press in presses if not press.spec.permitted_to(MCP_READER)]
    case.assertFalse({press.capability for press in kept} & {name for name, *_ in offers[MCP_READER]})
    said = [getattr(step, "text", "") for step in offered_finding(finding, MCP_READER).steps]
    case.assertLessEqual({ended(f"An operator can {press.wanted}") for press in kept}, set(said))
    return len(kept)


def _read(case: TestCase, finding: Finding, reader: Principal) -> list[tuple[str, str, bool]]:
    """Each press ``reader`` is offered for ``finding``, as every door says it: its command, its refusal, whether it is held."""

    (row,), (api,), (agent,) = (
        estate_rows((finding,), reader),
        told((finding,), reader, FINDING),
        told((finding,), reader, AGENT_FINDING),
    )
    said = {
        door: [
            (press["capability"], press["refusal"], press["held"]) for press in shown["presses"] if press["capability"]
        ]
        for door, shown in (("row", row), ("API", api))
    }
    said["MCP"] = [
        (call["arguments"]["name"], call["refusal"], call["held"]) for call in agent["calls"] if call["does"] == "press"
    ]
    beneath = [estate_rows((each,), reader)[0]["presses"] for each in finding.consequences]
    case.assertEqual(
        [each["presses"] for each in row["consequences"]], beneath, "what follows from it is offered as it is"
    )
    for door, offered in said.items():
        case.assertEqual(offered, said["row"], f"{door} offers {reader.actor} what its row does")
    return said["row"]
