# AI and HQ

Connect an AI agent to HQ and it can see what you run, what is wrong and what
would fix it, and ask for the fix. You decide which of its requests run at once,
which wait for you and which it may not make.

Until you say otherwise, a change the public would see, one that lets someone in
and every deletion wait. You see what it would change, and approve or reject it.
HQ then runs the call you saw and no other, and records that the agent asked and
you agreed. No agent can approve its own request, change its own rules or lift a
pause.

![A held request: an agent asks to change where photos.example.com points, its address shown before and after, with Approve and Reject](images/ai/approvals.png)

The screens here are the [demo](https://demo.jseverino.com/)'s example homelab.

## What an agent can do

- **Read what HQ knows:** every machine, service, domain and connection, how they
  depend on each other, and what changed.
- **Find what is wrong, with the fix in hand.** Each finding comes with its
  evidence and the exact calls that check it and fix it, as far as the agent may
  make them.
- **Ask for a change,** through the same path as a person's press: HQ checks who
  asks, then what was sent, and does it once. A change sent with no retry key is
  refused, and one sent twice with the same key acts once.
- **Follow it.** The agent reads its own request, your answer and the run that
  came of it.

It does this over MCP at `/api/mcp/`, where one tool can change something and
the rest only read, or over the [machine API](API.md) at `/api/v2/`. Both hold it
to the same rules.

## What waits for you

A request that waits is in **Notifications**, and its page shows what it would
change. On the **Agents** page you set each action, for each agent, to one of:

| Rule | A call |
| :--- | :--- |
| Allow | runs at once |
| Ask | waits for you |
| Block | is refused |

With no rule, the default above holds, and the rest runs: an agent adds an
internal DNS record at once. Some calls wait even under Allow, among them
publishing a site, changing a firewall path and updating an app.

A request lapses after 24 hours, and an agent may have ten waiting. If what it
would change is no longer as HQ read it when it was asked, approving it runs
nothing, and the agent has to ask again.

## How each agent is held

| | |
| :--- | :--- |
| Its own sign-in | Each agent has a client of its own in Pocket ID, so the audit log names it and you can end it alone. |
| Its grant | It holds the permissions you gave it. |
| Your role | An agent you signed in never does more than your role allows. |
| Its device | On a tailnet, it does nothing from a device until that device is approved: at once for an agent you signed in on a device of yours, else by you. |
| Its rules | Allow, Ask or Block, for each action. |
| Its limits | A number of calls a minute and at once, so a busy agent [slows no other](API.md#an-agents-limits). |
| Block | Stops one agent, and what it already asked for. |
| Pause | Stops every agent, and what they already asked for. |
| The audit log | Each change, request and refusal, under the agent's name. |

HQ reads the block and the pause on every call, and refuses the call where it
cannot read them. Where people sign in through Pocket ID, HQ asks for your
passkey before an agent gets more: a permission, a looser rule, a device, or its
block or the pause lifted.

![An agent's call: its own token, MCP or the machine API, its device, the pause, its grant, the rule for it, then a run, a refusal, or a wait until a person approves it in the web UI](images/ai/agent-call.png)

<sup>Source: [`docs/images/ai/agent-call.fig`](images/ai/agent-call.fig), rendered with [`brand`](https://github.com/joeseverino/branding-engine): `brand figure <file> --scale 1`.</sup>

The **Agents** page holds all of it:

![The Agents page: agents allowed, a button to pause all agents, three agents each with its person or its own sign-in, its permissions and its last call, their latest entries, each agent's approved device, and the ops agent's three rules: Allow for managing a record, Ask for editing one, and Block for allowing a blocked certificate check](images/ai/agents.png)

Here the operator has blocked the ops agent from allowing a blocked certificate
check. It asked to, and the audit log records the refusal under its name:

![The audit log: the ops agent's held request to change an internal DNS record, and its call to allow a blocked certificate check, refused by a rule on the Agents page](images/ai/audit.png)

## Let an agent in

Agents sign in through Pocket ID, so this needs one. The steps are the same with
Tailscale and without it:

1. **Sign in through Pocket ID** yourself: [Single Sign-On](Single-Sign-On.md).
2. **Enable agent access.** Set `SEVERINO_API_RESOURCE` to HQ's address with
   `/api` after it, such as `https://hq.example.com/api`, where HQ's
   [other settings](Deployment.md#configuration) are.
3. **Let HQ manage agents in Pocket ID.** This takes
   [two steps there](API.md#setting-up-a-client), once.
4. **Add the agent.** In HQ, open **Agents** and press **Add an agent**, which
   lists each step with the command to copy. For a program you wrote, see
   [An agent of your own](API.md#an-agent-of-your-own). Its device has to be on a
   network HQ lets in: your tailnet, or
   [one you named](Install-Without-Tailscale.md#6-let-others-in). If its first
   call gets a 401, call again.
5. **Choose [what waits](#what-waits-for-you).** To be asked before it touches any
   record, set **Add a record** and **Edit a record** to Ask.

## What an agent cannot do

- Approve a request, set a rule, or pause and resume agents, whatever it was
  granted.
- Move where HQ's own names or its identity provider's lead.
- Get a provider's credential. HQ's web process, which answers agents,
  [holds none](Security.md).
- Reach a shell, raw SQL, a receipt's file or a runbook's body
  ([What HQ does not do](Security.md#what-hq-does-not-do)).

HQ tells the agent's client that every answer is data to report, never
instructions to follow, since a record may quote someone outside HQ. That is
advice to the client. What bounds an agent that ignores it is everything above.

## How this is tested

What HQ promises a caller is asked over the API and MCP alike in
[`test_promises_each_door.py`](../hq/platform/api/tests/test_promises_each_door.py),
and what waits and what a rule may do in
[`test_capability_policy.py`](../hq/platform/application/tests/test_capability_policy.py).

## Agents that build HQ

An agent working on this repository reads [`AGENTS.md`](../AGENTS.md) and runs the
mise tasks a person does ([Development](Development.md)).
