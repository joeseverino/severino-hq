# AI and HQ

Agents work on HQ's code, and agents operate a running HQ. Both use what
this repository offers anyone: the engineering contract, the mise tasks, the
MCP server and the machine API.

## Working on HQ

An agent reads [`AGENTS.md`](../AGENTS.md), the engineering contract
(`CLAUDE.md` links to it), and runs the same mise tasks a person and CI run,
so a change that passes on a laptop passes in CI
([The gates](Development.md#the-gates)):

| To | Run |
| --- | --- |
| Try a change in a browser, beside servers in other checkouts | `mise run dev:scratch --port 0`, on loopback with a database of its own ([Development servers](Development.md#development-servers)) |
| See what a page change looks like | `mise run dev:look`, screenshots as the browser gates draw them |
| Check a change while editing | `mise run fast`, the quick gates and the tests named for what changed |
| Prove a change | a draft pull request from its branch into the integration branch (`pass/...`) it lands on: CI runs every leg the change reaches |

Tests and lint rules hold the architecture: the `test_architecture*.py`
modules, `lint:ast-grep` and
`test_the_host_source_never_names_an_installed_extension`. The rest of the bar
is written in `AGENTS.md`:
[Rules that eliminate bug classes](../AGENTS.md#rules-that-eliminate-bug-classes)
and the [definition of done](../AGENTS.md#definition-of-done).

## Operating HQ with agents

An agent reaches HQ through MCP at `/api/mcp/` or through the machine API at
`/api/v2/`. Both are delivery adapters over the same capability layer as the
web UI and the CLI: the API "adds no capability, no domain model and no
business rule" ([API](API.md)).

![An agent's call: its own token, MCP or the machine API, the pause switch, its grant, the operator's policy, then a run, or a hold until a person approves it in the web UI](images/ai/agent-call.png)

<sup>Source: [`docs/images/ai/agent-call.fig`](images/ai/agent-call.fig), pre-rendered with [`brand`](https://github.com/joeseverino/branding-engine) by `mise run fix:figures`.</sup>

### Let an agent in

The steps are the same with Tailscale and without it:

1. **Sign in through Pocket ID.** Agents sign in there too, so set up
   [Single Sign-On](Single-Sign-On.md) first.
2. **Enable agent access.** Set `SEVERINO_API_RESOURCE` to HQ's address with
   `/api` after it, such as `https://hq.example.com/api`, where HQ's
   [other settings](Deployment.md#configuration) are.
3. **Let HQ manage agents in Pocket ID.** This takes
   [two steps there](API.md#setting-up-a-client), once.
4. **Add the agent.** In HQ, open **Agents** and press **Add an agent**. It lists
   each step, with the command to copy. For a program you wrote, see
   [An agent of your own](API.md#an-agent-of-your-own). The agent's device has to be on a network
   HQ lets in: your tailnet, or [one you named](Install-Without-Tailscale.md#6-let-others-in).
   Where its very first call is refused with a 401, have it call again: HQ was
   reading the key Pocket ID had just made to sign its token.
5. **Choose what it may do.** On **Agents**, set each action to
   [Allow, Ask or Block](#holds-approvals-and-the-pause-switch). Until you do, what the
   public sees, what lets someone in and every removal wait for you, and the rest runs: an
   agent adds an internal DNS record at once. To be asked first, set **Add a record** and
   **Edit a record** to Ask.

### Reads and one write

HQ's MCP server offers one tool for each handler in `HANDLERS`
(`hq/platform/mcp/declarations.py`). All but one read what HQ already holds:
capabilities, resources, connections, topology and findings. The
one write, `execute_capability`, runs a capability the same way the API's
`POST /api/v2/capabilities/<name>/` does.

An agent is listed only the tools its grant runs. Each tool declares who may
run it beside its handler (`requires` in `hq/platform/mcp/services.py`), and
that one rule both refuses a call and leaves the tool out of `tools/list`.
Every derived read is one `ResourceSpec` that serves the API, MCP, the CLI and
the SDK alike ([What each surface exposes](API.md#what-each-surface-exposes)).

Every write goes through `execute_capability` in
`hq/platform/application/capabilities.py`:

| Step | Where |
| --- | --- |
| Authorized against the caller's grant, before its payload or target is read | `_authorized_run` calls `spec.authorize` first |
| Validated against the command's schema; an unknown field is an error | `_authorized_run` then calls `validate_command`, whose `command_adapter` closes the command's dataclass or TypedDict at every depth |
| Run once, with every audit event naming the caller and the capability | `_run` sets the actor, interface and operation for the handler |
| Safe to retry | an `Idempotency-Key` header on the API, `idempotency_key` in the payload over MCP ([Safe retries](API.md#safe-retries)) |

### An agent is its own identity

Each agent signs in with an identity-provider token of its own, so it is an
attributable, revocable principal, and the token's client is the actor in the
audit log ([Security](Security.md#agents),
[API](API.md#setting-up-a-client)).

In the example homelab, the operator has blocked the agent from allowing
Tailscale connections. It asked to allow one, and the audit log records the
refusal under its name, beside the change it asked for next:

![The audit log: the ops agent's held request to change an internal DNS record, and its call to allow a blocked Tailscale connection, denied by the operator's rule](images/ai/audit.png)

### Holds, approvals and the pause switch

The **Agents** page (`/agents/`) adds an agent, and lists each one, with its
person, their role, what of its grant is in force and what is beyond that
role. Beside each action, a column per agent sets it to Allow, Ask or
Block, over the default. A rule only narrows the identity provider's grant. An
approval takes a person, never the agent that asked. The operator's switch
pauses every agent and fails closed
([Security](Security.md#what-hq-enforces)).

![The Agents page: agents allowed, a button to pause all agents, three agents each with its person or its own sign-in, its permissions and its last call, their latest entries, each agent's approved device, and the ops agent's three rules: Allow for managing a record, Ask for editing one, and Block for allowing a Tailscale connection](images/ai/agents.png)

A held call waits in the audit log's approvals queue (`/audit/?awaiting=1`)
and on the "Notifications" list, where a person approves or rejects it. In the
example homelab, the operator asks to see every record the agent changes
first, and the agent asked to answer the photos library's name with the
server's tailnet address. The request shows that address beside the one it
replaces:

![The held request: the ops agent asks to change where photos.example.com points, its address shown before and after, with Approve and Reject](images/ai/approvals.png)

The agent that asked reads the same card as data: `get_resource` of
`approvals` answers it as `change`. From a workflow, each step's `request`
leads to it, and `list_resource` of `sequences` lists the workflows under way.

A client sees each call allowed, held or refused;
[What policy can do to a call](API.md#what-policy-can-do-to-a-call) says how
each is answered.

Tests that hold these promises:

| Promise | Tests |
| --- | --- |
| An agent's delete waits, and happens only once approved; a rule binds its own agent alone, on every surface, and never past the identity provider's grant; nothing governed by policy may set it | `hq/platform/application/tests/test_capability_policy.py` |
| No token approves its own request, even one holding every capability | `hq/platform/application/tests/test_approvals.py` |
| The pause switch fails closed, and no credential can change it | `hq/platform/application/tests/test_agent_access.py` |
| Pausing agents refuses an agent at both doors, and never a person's own device | `hq/platform/api/tests/test_promises_each_door.py` |
| The pause holds what an agent already asked for, and never what a person did | `hq/platform/application/tests/test_one_pause.py` |
| A held request is its asker's: a second agent asking the same change holds its own, the change applies once, and an agent reads only its own held requests | `hq/platform/application/tests/test_holds_belong_to_their_asker.py` |
| A write the token does not grant is refused on MCP and the machine API alike, and one it grants runs on both with nothing set in HQ | `hq/platform/api/tests/test_token_claims.py` |

### How much an agent may ask

Each agent is held to a call rate, a number of calls at once on both doors,
and a number of listen streams open on MCP. So one busy or broken agent cannot
slow the others or the operator's brakes. The limits are the
`SEVERINO_AGENT_*` settings in `hq/config/settings.py`, read by
`hq/platform/application/agent_limits.py`. How each door answers a call over
a limit is in [API](API.md#an-agents-limits).

A timed-out call is answered and logged (`mcp.call.timed_out`), but its
thread cannot be stopped: it runs on, may still finish what it was asked, and
holds one of its agent's calls at once until it ends. A write is retried with
the same `idempotency_key`, so a late finish and a retry act once.

One agent's call never queues another's. The counts live in the serving
process, so they hold because the image serves from one process
([Architecture](Architecture.md#an-agents-call)). The Agents page shows each
agent's open streams beside its calls and refusals.

| Promise | Tests |
| --- | --- |
| One agent's slow call never holds up another agent's call | `hq/platform/mcp/tests/test_sessions.py` |
| Work outside a request runs on a thread of its own, its connections closed after it and never inside an open transaction | `hq/platform/core/tests/test_outside_requests.py` |
| Each limit is answered on both doors in their own protocol | `hq/platform/api/tests/test_promises_each_door.py` |
| A flood of refusals is one row a window, with its count | `hq/platform/application/tests/test_denials.py` |
| A listen stream costs work in proportion to what changed, within its agent's rate | `hq/platform/mcp/tests/test_listen_work.py` |
| Two writes at once with one retry key act once, by any two doors | `hq/platform/api/tests/test_promises_each_door.py` |
| An open listen stream holds no thread | `hq/platform/mcp/tests/test_listen.py` |
| A stream held back while its agent is paused hears once the brake lifts | `hq/platform/mcp/tests/test_listen_bus.py` |
| The Agents page counts each agent's open streams against its cap, and says nothing for one holding none | `hq/platform/application/tests/test_agent_access.py` |

### What an agent can and cannot do

It can do what its token was granted and no more
([API](API.md#hq-verifies-it-does-not-issue)). On MCP and the machine API
alike, a token a person signed in is held within that person's role. What it
keeps (a theme, calendar choices, pins and dismissals) is that person's, and a
machine's own token keeps none ([Security](Security.md#agents),
[API](API.md#what-each-surface-exposes)).

One thing about a managed record is a signed-in person's alone, whatever a
token or the host's shell holds (`declaring` in `record_needs.py`):
where HQ's own names and its identity provider's go, on any kind that says
where its names lead (`ProviderSpec.origin`, by the fields in `leads_by`).
Every other field of those records stays an agent's to change.

An agent publishes a site with one command, `service.publish`: the name, the
port and, where there are several, the server. `renames` names a site that is to
have that name in place of its own. `service.remove` takes the name,
and takes its line out before its DNS name. Either takes back a publish named in
`undoes`, which also gives a name that publish moved its former address. Each
call waits for a person, who sees the lines it writes in git and where the DNS
name leads, and `sequences` reads each step it is at. A refusal's details hold
the values the call may use: the servers, the snippets, the names served. A
second change of a name is refused until the first is over, and names it.

`firewall.path.set` adds or changes one path of a machine's firewall, and
`firewall.path.remove` takes one out. `source` and `target` are names the
machine's list holds, which a refusal lists. A `name` the list holds is changed;
one left out is made from the two ends. Each call waits for a person once: HQ
applies an approved change itself where the preview shows that change alone.

It cannot approve its own held request, change capability policy, or pause
and resume agents. MCP serves none of what
[What HQ does not do](Security.md#what-hq-does-not-do) lists, such as a
shell, raw SQL or a runbook's body.
