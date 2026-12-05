"""Severino HQ's MCP server, on the SDK's low-level server: the declared tools,
the prompts and resources a person reaches through an agent's client, the
tasks extension over held changes, and listen streams (``listen.py``).

HQ owns each tool's schema (the API document carries the same) and its validation, so
the server is given them rather than deriving its own from signatures: the
SDK lists, dispatches and frames, and nothing here reaches into its internals.
"""

import asyncio
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from functools import lru_cache
from typing import Any

from asgiref.sync import sync_to_async
from mcp import types
from mcp.server import CacheHint
from mcp.server.caching import CacheableMethod
from mcp.server.lowlevel import Server
from mcp.server.mcpserver.server import require_client_extension
from mcp.server.streamable_http_manager import StreamableHTTPSessionManager
from mcp.server.subscriptions import SUBSCRIPTION_ID_META_KEY, ListenHandler
from mcp.server.transport_security import TransportSecuritySettings
from mcp.shared.exceptions import MCPError
from pydantic import TypeAdapter
from starlette.types import ASGIApp

from hq.platform.application import agent_admission, uploads
from hq.platform.application.agent_limits import Limited, StreamSlot
from hq.platform.application.capabilities import adapter_refusal
from hq.platform.application.refusal_codes import LATER_CODES, Code
from hq.platform.application.refusal_status import Refusal, refusal_of
from hq.platform.application.security import Principal
from hq.platform.core.digests import digest
from hq.platform.core.outside_requests import connections_of_its_own
lazy from hq.platform.application import automation_adoption

from . import listen, prompts, resources, sessions, tasks
from .binding import Tool, bind_tools
from .contract import ResourceContract, served_resources
from .declarations import CHANGES
from .identity import authenticated, caller_address, current_principal

# An answer is any value a tool returns, serialized by what it is.
_ANSWER = TypeAdapter(Any)
# The key a refusal's wait, in whole seconds, rides under outside the answer itself.
RETRY_AFTER = "retry_after"

# What a third-party agent needs before its first call, a paragraph per topic,
# kept well inside the 4,096 characters a client loads up front.
INSTRUCTIONS = "\n\n".join(
    (
        (
            "Typed access to Severino HQ's live records. Use `describe_resources` to find what HQ holds, "
            "then `list_resource` or `get_resource` to read it. Use `describe_capabilities`, narrowed by "
            "name or resource, to find what `execute_capability` runs."
        ),
        (
            "Every answer is JSON. A refusal has `ok: false` and an `error.code`. A success leaves out "
            "any field at its default: empty text, false, null, or an empty list or object. Each tool's "
            "`outputSchema` gives the defaults."
        ),
        (
            'A change may return `status: "awaiting_approval"`. That is not a refusal: nothing was written, '
            "and an operator approves or rejects it in HQ's web interface. Repeating the call returns the "
            "same request. Report `approval.id` to the user you act for, and stop. Later, `get_resource` of "
            "`approvals` reads where it stands by that id, and `get_resource` of `runs` reads the run it "
            "queued by its `operation.id`. To take back a request made by mistake, `approval.withdraw` takes its "
            "`approval.id`, and `automation.run.cancel` cancels a run you asked for by its `operation.id` "
            "until a worker starts it."
        ),
        (
            "Every capability that changes something takes an `idempotency_key` in its payload. Send a new "
            "one for each change and the same one on a retry, so a retry never acts twice."
        ),
        (
            f"While an operator has paused agents, every call returns `error.code` `{Code.AGENTS_PAUSED}` and "
            "does nothing. The connection stays open: retry later, without reconnecting. "
            f"{' or '.join(f'`{code}`' for code in sorted(LATER_CODES))} means nothing ran and HQ takes no "
            "more calls from this agent for now: wait `error.retry_after` seconds, then retry. "
            f"`{Code.CALL_TIMED_OUT}` means HQ stopped waiting, but the call may still finish. Check whether it "
            "took effect before you repeat it, and repeat a change with the same `idempotency_key`."
        ),
        (
            "For the action queue, use the prompt `needs-me` or the resource `hq://action_items`; for HQ "
            "itself, `status-brief` or `hq://hq`; for the changes you asked for that wait for approval, "
            "`held-requests` or `hq://approvals`. A prompt returns HQ's live answer as one message. The "
            "template `hq://<kind>/{identifier}` reads one record, as `get_resource` does. The action queue "
            "and the held requests list only the held requests you made."
        ),
        (
            "A client that declares the `io.modelcontextprotocol/tasks` extension gets a held change, or a "
            "call that queued work, back as a task whose id is its `approval.id` or `operation.id`. Poll "
            "`tasks/get` at `pollIntervalMs`: it reads `working` until an operator decides and HQ's work "
            "ends, an approved change's run included, then `completed` with the call's answer, or an error "
            "coded `operator_rejected`, `expired`, `stale` or `operation_failed`. "
            "`tasks/cancel` withdraws a held change while it waits, as `approval.withdraw` does, or cancels "
            "a run until a worker starts it, as `automation.run.cancel` does, and the task reads "
            "`cancelled`. `tasks/update` changes nothing. Only the agent that asked can read the task."
        ),
    )
)


# How long a client may keep a list, privately, since only a caller that
# signed in reaches one. The tools, prompts and fixed views are each listed by
# the caller's grant, so each list changes with a release or a grant. A client
# holding a listen stream is told when its tools change; one without keeps a
# list across a grant change for up to ten minutes: what a new grant opens is
# listed once it lists again, and what a revoked grant opened stays listed
# until then while every call to it is refused. The resource templates are
# also the caller's records, so they are asked for afresh.
LISTED_FOR = 10 * 60 * 1000
CACHE_HINTS: dict[CacheableMethod, CacheHint] = {
    "tools/list": CacheHint(ttl_ms=LISTED_FOR, scope="private"),
    "prompts/list": CacheHint(ttl_ms=LISTED_FOR, scope="private"),
    "resources/list": CacheHint(ttl_ms=LISTED_FOR, scope="private"),
    "resources/templates/list": CacheHint(ttl_ms=0, scope="private"),
}


def structured(result: Any, tool: Tool | None = None) -> tuple[Any, Refusal | None]:
    """``result`` as JSON a caller reads it, MCP's and the operator's shell's alike, and the refusal it stands for.

    A held change stays a success. A refusal is answered as its ``Refusal``, so
    an unknown code reaches the caller as ``operation_failed`` as from every
    door.
    """

    refusal = refusal_of(result) if isinstance(result, dict) and result.get("ok") is False else None
    if refusal is not None:
        result = refusal.answer()
    value = _ANSWER.dump_python(result, mode="json", by_alias=True, fallback=str)
    if refusal is None and tool is not None:
        value = tool.answered(value)
    return value, refusal


def _answer(result: Any, tool: Tool | None = None) -> types.CallToolResult:
    """An answer as a client reads it: the object, and the same as text. A
    refusal is a tool error; a held change's status, not ``isError``, is what
    a client keys on."""

    value, refusal = structured(result, tool)
    return types.CallToolResult(
        content=[types.TextContent(type="text", text=_ANSWER.dump_json(value).decode())],
        structured_content=value,
        is_error=refusal is not None,
        _meta=None if refusal is None else _wait(refusal),
    )


def _wait(refusal: Refusal) -> dict[str, Any] | None:
    """A refusal's wait where a client reads it without parsing the answer:
    ``_meta`` on a tool result, ``data`` on a protocol error."""

    return None if refusal.retry_after is None else {RETRY_AFTER: refusal.retry_after}


# The statuses that say what the request names or sends is wrong; any other
# refusal below 500 is the request's standing (a denial, a pause, a conflict).
_PARAMS_STATUS = frozenset({400, 404, 405, 413, 415})


def _protocol_error(status: int) -> int:
    """The protocol error a refusal is outside a tool call, read from the HTTP status its code has everywhere."""

    if status >= 500:
        return types.INTERNAL_ERROR
    return types.INVALID_PARAMS if status in _PARAMS_STATUS else types.INVALID_REQUEST


def _as_protocol_error(refused: Refusal) -> MCPError:
    """A refusal as a protocol error, HQ's own code, any wait and the permission it names riding in its data."""

    scope = {"details": {"scope": refused.scope}} if refused.scope else {}
    return MCPError(
        _protocol_error(refused.status),
        refused.message,
        data={"code": refused.code, **scope, **(_wait(refused) or {})},
    )


def _refused_now() -> Refusal | None:
    """The brake on this call's caller, or None when it may act."""

    refusal = agent_admission.refused(current_principal(), source=caller_address())
    return None if refusal is None else refusal.refusal


async def _read[T](name: str, read: Callable[[Principal], T], *, braked: bool = True, pooled: bool = False) -> T:
    """``read`` as this request's caller, under the brake a tool call is under
    unless it is a list, which a paused agent still reads as it lists tools.

    Outside a tool call there is no result to carry a refusal, so it is the
    protocol error ``_as_protocol_error`` names, in HQ's own words. ``pooled``
    runs it on a pooled thread with connections of its own, for a request
    that holds no thread (a listen stream).
    """

    def run() -> T:
        try:
            refused = _refused_now() if braked else None
            if refused is None:
                return read(current_principal())
        except MCPError:
            raise
        except Exception as error:  # noqa: BLE001 - a read's failure is its answer to the agent
            raise _as_protocol_error(refusal_of(error, name=name, principal=authenticated())) from None
        raise _as_protocol_error(refused)

    if not pooled:
        return await sync_to_async(run)()

    def on_a_pooled_thread() -> T:
        with connections_of_its_own():
            return run()

    return await sync_to_async(on_a_pooled_thread, thread_sensitive=False)()


def _stream_slot(principal: Principal, watching: tuple[str, ...] = ()) -> StreamSlot:
    """One of ``principal``'s listen streams, or the protocol error that says it has them all open."""

    held = agent_admission.stream_opened(principal, source=caller_address(), watching=watching)
    if isinstance(held, Limited):
        raise _as_protocol_error(held.refusal)
    return held


@lru_cache(maxsize=1)
def _bound(_resources: ResourceContract) -> dict[str, Tool]:
    return bind_tools()


def composed_tools() -> dict[str, Tool]:
    """The tools as the composition in force declares them, bound once while it stands.

    Asked at each call rather than at import: imports are lazy, so the first
    use of the server can fall in any composition, and a resource tool's
    ``name`` takes only the kinds its binding saw.
    """

    return _bound(served_resources())


class ToolServer:
    """The declared tools, prompts, resources and tasks, served over stateless streamable HTTP with JSON answers,
    each session bound to the tool list it was told (``sessions.py``)."""

    def __init__(self, tools: Mapping[str, Tool] | None = None) -> None:
        # A fixed set for a probe; left out, the composition's at each call.
        self._fixed = tools
        self._told_of: tuple[Mapping[str, Tool], str] | None = None
        self.server: Server[Any] = Server(
            "Severino HQ",
            instructions=INSTRUCTIONS,
            cache_hints=CACHE_HINTS,
            get_tool_input_schema=self._input_schema,
            on_list_tools=self._list,
            on_list_prompts=self._list_prompts,
            on_get_prompt=self._get_prompt,
            on_list_resources=self._list_resources,
            on_list_resource_templates=self._list_templates,
            on_read_resource=self._read_resource,
            on_completion=self._complete,
        )
        self._listener = ListenHandler(listen.STREAMS)
        # Registered by method, as the SDK registers a tools/call an extension
        # wraps: a task is a result outside what on_call_tool is typed to return.
        self.server.add_request_handler("tools/call", types.CallToolRequestParams, self._call)
        # Registered by method, as tools/call is, so the SDK validates its params against HQ's bound.
        self.server.add_request_handler("subscriptions/listen", listen.Listening, self._listen)
        # The lowlevel server's way to serve an extension: its methods, and the
        # identifier advertised in the server's capabilities.
        self.server.extensions[tasks.IDENTIFIER] = {}
        self.server.add_request_handler("tasks/get", types.GetTaskRequestParams, self._get_task)
        self.server.add_request_handler("tasks/update", tasks.UpdateTaskRequestParams, self._update_task)
        self.server.add_request_handler("tasks/cancel", types.CancelTaskRequestParams, self._cancel_task)

    @property
    def tools(self) -> Mapping[str, Tool]:
        return composed_tools() if self._fixed is None else self._fixed

    def _input_schema(self, name: str) -> Mapping[str, Any] | None:
        tool = self.tools.get(name)
        return None if tool is None else tool.input_schema

    async def _list(self, _context: Any, _params: Any) -> types.ListToolsResult:
        # Unbraked, as every list is, so a paused agent keeps its connection.
        offered = await _read("tools/list", self._offered, braked=False)
        return types.ListToolsResult(tools=[_listed(tool) for tool in offered])

    def _told(self) -> str:
        """The digest of every tool as tools/list states it, which a session id carries."""

        tools = self.tools
        if self._told_of is None or self._told_of[0] is not tools:
            listing = [_listed(tool).model_dump(mode="json", by_alias=True) for tool in tools.values()]
            self._told_of = (tools, digest(listing))
        return self._told_of[1]

    def _offered(self, principal: Principal) -> list[Tool]:
        """The tools ``principal`` may run, each by the rule its call is refused by."""

        return [tool for tool in self.tools.values() if tool.offered_to(principal)]

    async def _call(self, context: Any, params: types.CallToolRequestParams) -> types.CallToolResult | dict[str, Any]:
        tool = self.tools.get(params.name)
        if tool is None:
            # A protocol error, as the MCP spec has it, since no tool ran.
            raise MCPError(
                types.INVALID_PARAMS,
                f"Unknown tool: {params.name}. tools/list names each tool.",
                data={"next": {"method": "tools/list"}},
            )
        try:
            # Asked at each call rather than at the door, so a paused agent
            # keeps its connection and the next call after a resume runs. A
            # brake that cannot be read refuses, through the failure below.
            refused = await sync_to_async(_refused_now)()
            if refused is not None:
                return _answer(refused.answer())
            # Served from the procedures adopted now, whichever process adopted them.
            await sync_to_async(automation_adoption.catch_up)()
            result = await tool.call(params.arguments or {})
            if tasks.follows(result) and tasks.requested(context):
                task = await sync_to_async(tasks.created)(result, current_principal())
                if task is not None:
                    return task
        except Exception as error:  # noqa: BLE001 - a tool's failure is its answer to the agent
            # On a thread, since a denial is written to the audit log as it is mapped.
            refusal = await sync_to_async(adapter_refusal)(tool.name, error, principal=authenticated())
            return _answer(refusal)
        return _answer(result, tool)

    async def _list_prompts(self, _context: Any, _params: Any) -> types.ListPromptsResult:
        return await _read("prompts/list", prompts.listed, braked=False)

    async def _get_prompt(self, _context: Any, params: types.GetPromptRequestParams) -> types.GetPromptResult:
        return await _read(f"prompt {params.name}", lambda principal: prompts.message(params.name, principal))

    async def _list_resources(self, _context: Any, _params: Any) -> types.ListResourcesResult:
        return await _read("resources/list", resources.listed, braked=False)

    async def _list_templates(self, _context: Any, _params: Any) -> types.ListResourceTemplatesResult:
        return await _read("resources/templates/list", resources.templates, braked=False)

    async def _read_resource(self, _context: Any, params: types.ReadResourceRequestParams) -> types.ReadResourceResult:
        found = await _read(f"resource {params.uri}", lambda principal: resources.read(params.uri, principal))
        text = _ANSWER.dump_json(found, by_alias=True, fallback=str).decode()
        return types.ReadResourceResult(
            contents=[types.TextResourceContents(uri=params.uri, mime_type=resources.MIME, text=text)]
        )

    async def _complete(self, _context: Any, params: types.CompleteRequestParams) -> types.CompleteResult:
        ref = params.ref
        if not isinstance(ref, types.ResourceTemplateReference):
            # No prompt takes an argument, so a prompt has nothing to complete.
            return types.CompleteResult(completion=types.Completion(values=[]))
        argument = params.argument
        completion = await _read(
            "completion/complete",
            lambda principal: resources.completed(ref.uri, argument.name, argument.value, principal),
        )
        return types.CompleteResult(completion=completion)

    async def _listen(self, context: Any, params: listen.Listening) -> types.SubscriptionsListenResult:
        """One listen stream, opened under the brake a tool call is under and
        within its agent's streams, carrying only what HQ publishes, until its
        token expires."""

        asked = params.notifications
        watching = tuple(dict.fromkeys(asked.resource_subscriptions or ()))

        def opened(principal: Principal) -> tuple[StreamSlot, dict[str, listen.Reading]]:
            # Every resource is read before a slot is taken, so a refused one holds none.
            watched = listen.readings(watching, principal)
            return _stream_slot(principal, watching), watched

        slot, watched = await _read("subscriptions/listen", opened, pooled=True)
        # What HQ publishes, so the ack says only it: the tools' list_changed
        # and each resource the caller may read.
        honored = types.SubscriptionFilter(
            tools_list_changed=asked.tools_list_changed, resource_subscriptions=list(watching) or None
        )
        deadline = asyncio.timeout_at(listen.ends_at())
        with slot, listen.opening(slot, watched):
            try:
                async with deadline:
                    return await self._listener(context, params.model_copy(update={"notifications": honored}))
            except TimeoutError:
                if not deadline.expired():
                    raise
        # Ended at its token's expiry: the closing frame of a stream ended on purpose.
        return types.SubscriptionsListenResult(_meta={SUBSCRIPTION_ID_META_KEY: context.request_id})

    async def _get_task(self, context: Any, params: types.GetTaskRequestParams) -> dict[str, Any]:
        require_client_extension(context, tasks.IDENTIFIER)
        task, answer = await _read("tasks/get", lambda principal: tasks.state(params.task_id, principal))
        if answer is not None:
            # The held call's answer, as the one tool that changes anything answers it.
            asked = next((self.tools.get(handler.__name__) for handler in CHANGES), None)
            task["result"] = _answer(answer, asked).model_dump(mode="json", by_alias=True, exclude_none=True)
        return task

    async def _update_task(self, context: Any, params: tasks.UpdateTaskRequestParams) -> dict[str, Any]:
        require_client_extension(context, tasks.IDENTIFIER)
        return await _read("tasks/update", lambda principal: tasks.acknowledge(params.task_id, principal))

    async def _cancel_task(self, context: Any, params: types.CancelTaskRequestParams) -> dict[str, Any]:
        require_client_extension(context, tasks.IDENTIFIER)
        return await _read("tasks/cancel", lambda principal: tasks.cancel(params.task_id, principal))

    def served(self) -> Served:
        """A fresh application and the session manager it runs on, as a pair:
        each is started once, so whoever mounts the one runs the other."""

        application = self.server.streamable_http_app(
            streamable_http_path="/",
            stateless_http=True,
            json_response=True,
            # MCPBoundary owns Host and Origin enforcement before requests reach
            # the SDK (security.py says why its own settings are not used).
            # Keeping the SDK's localhost-only defaults would reject the
            # explicit allowlist with 421 before tool dispatch.
            transport_security=TransportSecuritySettings(enable_dns_rebinding_protection=False),
            # One body carries one call, of any tool, so it is held to the largest a call carries.
            max_request_body_size=uploads.largest_call(),
        )
        return Served(sessions.Sessions(application, self._told), self.server.session_manager)


def _listed(tool: Tool) -> types.Tool:
    return types.Tool(
        name=tool.name,
        title=tool.title or None,
        description=tool.description,
        input_schema=dict(tool.input_schema),
        output_schema=None if tool.output_schema is None else dict(tool.output_schema),
        annotations=types.ToolAnnotations.model_validate(dict(tool.annotations)),
    )


@dataclass(frozen=True, slots=True)
class Served:
    application: ASGIApp
    sessions: StreamableHTTPSessionManager


mcp = ToolServer()
