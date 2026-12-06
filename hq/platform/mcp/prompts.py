"""The prompts HQ offers a person through an agent's client, which Claude Code lists as ``/hq:`` commands.

Each is one message: what to make of it, and HQ's own answer to read, built
from the same projections the tools and resources read, as the caller, so it
holds what this caller may read and names nothing HQ does not.
"""

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any

from mcp import types
from mcp.shared.exceptions import MCPError
from pydantic import TypeAdapter

from hq.platform.application.access import Access
from hq.platform.application.resources import list_resource
from hq.platform.application.security import Principal
from hq.platform.application.tone import Tone

from .finding_actions import agent_findings
from .resources import READS, action_queue, held_requests, hq_itself

_JSON = TypeAdapter(Any)
# The open problems a brief leads with, most severe first; the summary still counts every one.
BRIEF_FINDINGS = 10


@dataclass(frozen=True, slots=True)
class Prompt:
    name: str
    title: str
    description: str
    ask: str
    read: Callable[[Principal], Mapping[str, Any]]
    # Who may ask for it: a get is refused by it, and prompts/list lists the
    # prompt only to a caller it admits, as tools/list lists a tool.
    requires: Access


def _status(principal: Principal) -> dict[str, Any]:
    problems = agent_findings(principal=principal, severity=Tone.ATTENTION, limit=BRIEF_FINDINGS)
    return {
        "hq": hq_itself(principal),
        "health": list_resource("health", None, principal=principal),
        "problems": {"summary": problems["summary"], "findings": problems["findings"]},
    }


PROMPTS = {
    prompt.name: prompt
    for prompt in (
        Prompt(
            "needs-me",
            "What needs me",
            "What HQ's action queue holds for you, most urgent first.",
            "What needs me in HQ, most urgent first? For each, say what it is, the one thing to do, and "
            "HQ's page for it. HQ's action queue:",
            action_queue,
            READS,
        ),
        Prompt(
            "status-brief",
            "Status brief",
            "HQ's release, health and open problems, in a few lines.",
            "Give me a short status brief of HQ: its release, its health, and the open problems that matter. "
            "List the problems most severe first, each with its remedy. What HQ reports:",
            _status,
            READS,
        ),
        Prompt(
            "held-requests",
            "Review held requests",
            "The changes you asked for that wait for approval.",
            "Walk me through each change you asked for that waits for my decision in HQ. For each, say what "
            "it would change, what to weigh, and its review page. Only I decide them, in HQ. The held requests:",
            held_requests,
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
    """The prompt's one message, read now as ``principal``."""

    prompt = PROMPTS.get(name)
    if prompt is None:
        raise MCPError(
            types.INVALID_PARAMS,
            f"HQ has no prompt named {name!r}. prompts/list names each one.",
            data={"next": {"method": "prompts/list"}},
        )
    prompt.requires.check(principal)
    said = _JSON.dump_json(prompt.read(principal), by_alias=True, fallback=str).decode()
    return types.GetPromptResult(
        description=prompt.description,
        messages=[
            types.PromptMessage(role="user", content=types.TextContent(type="text", text=f"{prompt.ask}\n{said}"))
        ],
    )
