"""The prompts HQ offers a person through an agent's client, which Claude Code lists as ``/hq:`` commands.

Each is the person's ask alone, naming the tool calls that answer it. A prompt
speaks as the user, so HQ's records, which may hold words an outsider wrote,
arrive as those calls' results and never in it.
"""

import json
from dataclasses import dataclass

from mcp import types
from mcp.shared.exceptions import MCPError

from hq.platform.application.access import Access
from hq.platform.application.refusal_status import NextCall
from hq.platform.application.security import Principal

from .resources import READS


@dataclass(frozen=True, slots=True)
class Prompt:
    name: str
    title: str
    description: str
    ask: str
    # The calls that answer it, each one its caller may make as written.
    calls: tuple[NextCall, ...]
    # Who may ask for it: a get is refused by it, and prompts/list lists the
    # prompt only to a caller it admits, as tools/list lists a tool.
    requires: Access


PROMPTS = {
    prompt.name: prompt
    for prompt in (
        Prompt(
            "needs-me",
            "What needs me",
            "What HQ's action queue holds for you, most urgent first.",
            "What needs me in HQ, most urgent first? For each, say what it is, the one thing to do, and "
            "HQ's page for it. Read every page of the queue.",
            ({"tool": "list_resource", "arguments": {"name": "action_items", "limit": 20}},),
            READS,
        ),
        Prompt(
            "status-brief",
            "Status brief",
            "HQ's release, health and open problems, in a few lines.",
            "Give me a short status brief of HQ: its release, its health, and the open problems that matter. "
            "List the problems most severe first, each with its remedy.",
            (
                {"tool": "list_resource", "arguments": {"name": "hq"}},
                {"tool": "list_resource", "arguments": {"name": "health"}},
                {"tool": "get_findings", "arguments": {"severity": "attention", "limit": 10}},
            ),
            READS,
        ),
        Prompt(
            "held-requests",
            "Review held requests",
            "The changes you asked for that wait for approval.",
            "Walk me through each change you asked for that waits for my decision in HQ. For each, say what "
            "it would change, what to weigh, and its review page. Only I decide them, in HQ. Read every "
            "page of the list.",
            ({"tool": "list_resource", "arguments": {"name": "approvals"}},),
            READS,
        ),
    )
}


def listed(principal: Principal) -> types.ListPromptsResult:
    """The prompts ``principal`` may ask for, each by the rule its get is refused by."""

    return types.ListPromptsResult(
        prompts=[
            types.Prompt(name=prompt.name, title=prompt.title, description=prompt.description)
            for prompt in PROMPTS.values()
            if prompt.requires.admits(principal)
        ]
    )


def message(name: str, principal: Principal) -> types.GetPromptResult:
    """The prompt's one message: its ask, and the calls that answer it."""

    prompt = PROMPTS.get(name)
    if prompt is None:
        raise MCPError(
            types.INVALID_PARAMS,
            f"HQ has no prompt named {name!r}. prompts/list names each one.",
            data={"next": {"method": "prompts/list"}},
        )
    prompt.requires.check(principal)
    calls = "\n".join(f"- `{call['tool']}` with `{json.dumps(call['arguments'])}`" for call in prompt.calls)
    text = f"{prompt.ask}\n\nAnswer from these HQ tool calls:\n{calls}"
    return types.GetPromptResult(
        description=prompt.description,
        messages=[types.PromptMessage(role="user", content=types.TextContent(type="text", text=text))],
    )
