# API

The machine API is a delivery adapter beside the web UI, the CLI and MCP
([Architecture](Architecture.md)). It lets a phone, a Shortcut or a cron job run an HQ
capability over HTTP.

It adds no capability, no domain model and no business rule. Every command comes from
`hq/platform/application/capabilities.py` and every read from
`hq/platform/application/resources.py`.

To call it, read [Setting up a client](#setting-up-a-client), then
[Using it](#using-it). [Contract tooling](#contract-tooling) is for changing it, and
[MCP tools](#mcp-tools) for the door agents use.

```
hq/platform/application/tokens.py   verify a token HQ did not issue, for every door
hq/platform/api/views.py            the transport
```

## HQ verifies; it does not issue

Pocket ID issues access tokens, and HQ only checks them. HQ stores no access token a
client sends ([what it keeps of a secret](Security.md#what-hq-keeps-of-a-secret)).
Revoke the client in Pocket ID and it gets no new token.

| Token | Acts as | Holds |
|---|---|---|
| Any client's | an agent, here as on `/api/mcp/` | the permissions the token was granted, within the role of the person who signed it in, if one did |
| A client an administrator gave `own_device` | a person's own device | the same, those only a person may use included. Its calls are never held, and the Agents pause does not stop it |

An agent's call also needs an approved device where the deployment has a tailnet. What
each agent may do, and how a device is approved: [Security](Security.md#agents).

The catalogs (capabilities, resources and connections) say in `permitted` what the
caller may use, by the rule its use is refused by. A capability only a person may ever
run, such as an approval, is in no token's catalog.

## Configuration

| Setting | Meaning |
|---|---|
| `SEVERINO_API_RESOURCE` | The Pocket ID API resource URI. **Empty disables the surface.** |
| `SEVERINO_API_LEEWAY_SECONDS` | Clock-skew allowance: 30 seconds. A constant in `hq/config/settings.py`. |

Empty disables the surface because without a resource to check `aud` against, a token
minted for any other API on the same Pocket ID instance would verify here on its
signature alone.

## Setting up a client

HQ writes its own API in Pocket ID: `SEVERINO_API_RESOURCE` as its **Resource**, a
permission for each capability a token could carry, and each agent's grant from the
Agents page. Once, in Pocket ID:

1. Register HQ's manager client, with the values and steps the Connections page shows.
   It proves itself with a key only the controller holds
   ([Security](Security.md#pocket-id)).
2. With the [features for agents](Single-Sign-On.md#features) enabled, in
   **Administration → Claim mappings**, duplicate the built-in policy. In the copy, mark
   **Access token** on the `groups` mapping, leaving it released with its own scope
   (`groups`). Make the copy the **Default policy**, which a client registered by its
   metadata document takes.

HQ reads a person's [role](Security.md#roles) from `groups` and refuses their token
without it, so do both before you add an agent.

The resource becomes the `aud` claim, so changing it later refuses every token issued
for the old one. MCP is served at `/api/mcp/` for the same audience. The permission
names are HQ's capability names, written from the catalog, so a release that adds a
capability reaches Pocket ID with no step.

**To add an agent,** open **Add an agent** on HQ's Agents page (`/agents/add/`): it
gives each step in order, and each value to copy. Use one client per agent, since the
token's `client_id` is the actor in HQ's audit log. Then its row's **Grant** press gives
its tokens what it may do:

| The agent signs in | It is granted |
|---|---|
| as a person | every permission but `own_device`, on behalf of people |
| as itself | the permissions you choose there |

A grant given only in Pocket ID lets no token in, and the agent's row says so. A row
also names a permission its last sign-in did not carry, which its next one asks for.

**A person's own device** (a phone app, a Shortcut) is a client of its own, which that
person signs in. In Pocket ID, add the groups that may sign in under **Allowed groups**
on its **Access** tab. On its user-delegated grant for HQ's API, give it the permissions
it needs and `own_device`, and give `own_device` to no other client. HQ never gives it,
and refuses it on a client's own token and on a client named by a URL.

### An agent of your own

A program you wrote is an MCP client over HTTP, at HQ's address with `/api/mcp/` after
it. Who it acts for decides how it signs in:

| It runs | It signs in | It may do |
|---|---|---|
| with someone at it | as that person: authorization code with PKCE | what its grant holds, within that person's role |
| with nobody at it | as itself: client credentials, proved with a key | the permissions you choose |

**As the person using it.** In Pocket ID, add a client of type **Public**. Give it an ID
you choose, its callback address and the groups that may sign in. In HQ, under
**Connections**, press **Apply HQ's config** on Pocket ID's **Manager client** card, so
HQ knows it. Then open **Agents** and press **Grant** on its row, under **Other clients
in Pocket ID**.

**As itself.** Press **Add an agent** and open **Service agent**. Its row in Agents then
lists each value to copy. Ask for the row's **Scope** and no more, since Pocket ID
refuses a request for a permission the client does not hold.

With the [MCP Python SDK](https://github.com/modelcontextprotocol/python-sdk), from 2.4
on:

- The first is `BrowserAuth`, set up as
  [a pre-registered client](https://py.sdk.modelcontextprotocol.io/client/oauth/#a-pre-registered-client).
  Its `ServerSettings` takes `http://127.0.0.1:8765/{issuer_hash}/callback` as
  `redirect_uri` and HQ's address with `/api` after it as `resource`. The callback
  address to give Pocket ID has, in place of `{issuer_hash}`, what
  `issuer_hash("https://id.example.com")` from `mcp.client.oauth` returns.
- The second is `ClientCredentialsAuth`, with Pocket ID's address as `issuer`, the row's
  **Scope** as `scopes`, the same `resource`, and an
  [`assertion_provider`](https://py.sdk.modelcontextprotocol.io/client/oauth-migration/#with-a-private-key)
  made by `SignedJWTParameters`: the row's **Assertion issuer** as `issuer`, its client
  ID as `subject`, the text of `agent-private.pem` as `signing_key` and `ES256` as
  `signing_algorithm`.

Where your own authority signed HQ's certificate, a program trusts it only once told.
For Python set `SSL_CERT_FILE`, and for Node `NODE_EXTRA_CA_CERTS`, to the authority's
certificate, the [`hq-root.crt`](Install-Without-Tailscale.md#4-trust-it) your devices
trust.

**For a model with a small context,** give it each tool's name, description and input
schema, about 3,300 tokens in all. The output schemas are about five times that, and
HQ's answers read without them. The input schemas use `$ref`, `anyOf` with `null` and
`pattern`. Where a model's function calling refuses one, resolve the references and drop
the rest: HQ still checks each call and says what is wrong with it.

## Using it

An agent that signs in as itself asks Pocket ID for a token with an assertion signed by
its own key ([RFC 7523](https://www.rfc-editor.org/rfc/rfc7523)). With the key the
Agents page has it make, and [step](https://smallstep.com/docs/step-cli/):

```bash
ASSERTION="$(step crypto jwt sign --key agent-private.pem \
  --iss https://hq.example.com --sub example-agent --aud https://id.example.com \
  --jti "$(uuidgen)" --exp "$(($(date +%s) + 60))")"
```

Get a token, which the answer holds as `access_token`:

```bash
curl -s https://id.example.com/api/oidc/token \
  -d grant_type=client_credentials \
  -d client_assertion_type=urn:ietf:params:oauth:client-assertion-type:jwt-bearer \
  -d client_assertion="$ASSERTION" \
  -d resource="https://hq.example.com/api" \
  -d scope="example.write"
```

An MCP client that does this itself is set to `private_key_jwt` by hand, since Pocket ID
takes it and its metadata does not list it.

Ask what it may do. `actor` is the client, and `granted` its permissions. Then run a
capability:

```bash
curl -s https://hq.example.com/api/v2/ -H "Authorization: Bearer $TOKEN"
curl -s https://hq.example.com/api/v2/capabilities/example.import/ \
  -H "Authorization: Bearer $TOKEN" \
  -H "Idempotency-Key: $(uuidgen)" \
  -H "Content-Type: application/json" \
  -d '{"payload":{"records":[{"external_id":"sample-1","value":42}]}}'
```

Give each automation a client of its own and only the permissions it needs. Someone who
extracts this one's key can run what `example.write` allows, but cannot read unrelated
records, touch a project, or delete anything.

### Routes

Every path, its methods and what each answers are the document's:
`GET /api/v2/openapi.json` (committed as `hq/platform/api/hq-api.openapi.json`),
rendered for the signed-in operator at `/api/docs/`.

An anonymous request to `/api/` gets `401` with a `WWW-Authenticate` header, never a
redirect to the login page: a Shortcut cannot fill one in, and would record the redirect
as success while importing nothing.

### Names

Every capability and resource name, the host's and each extension's, is dotted
snake_case:

- A capability is `<area>[.<noun>…].<verb>`: the area it belongs to, the singular nouns
  it acts on, and the verb last (`contact.submission.review`,
  `infrastructure.resource.restart`, `example.sync`). `list` reads many and `read` reads
  one or a whole (`lookup.address.read`). A plural noun names a set the verb acts on
  whole (`dashboard.panels.refresh`).
- A resource is `[<owner>.]<noun>`: plural for records read one by one (`projects`,
  `contact.submissions`), a mass or singular noun for a whole read at once (`tailnet`).
  The owner comes first only where the noun alone would not say whose records they are.

A name off these patterns does not compose:
`hq/platform/application/integration_validation.py` refuses it as the integration graph
is built. A capability's verb is one of the `VERBS` declared there, so a new verb joins
on purpose. An extension that renames a capability moves the rows HQ keeps under the old
name ([Extensions](Plugins.md#renaming-a-capability)).

### What a call carries

The body of a call is one envelope, `CallEnvelope` in
`hq/platform/application/call_envelope.py`. Each capability's `request_schema` is that
envelope with its own command and target typed:

| Field | Holds |
|---|---|
| `payload` | the command's fields, as its `input_schema` names them |
| `target` | the record it acts on, where it takes one |
| `expected_updated_at` | the target's `updated_at` as it was read. A record changed since is refused `conflict` |
| `instance` | the workflow instance the call is a step of, `<workflow>:<key>`, copied from a `sequences` read. Without it, the call is filed under the one instance that offers it |

- A request the schema allows is accepted, past what only the stored records decide (a
  name that matches no record, a conflict). A rule no JSON Schema keyword states, such
  as an end after its start, is listed in words under `x-hq-rules`.
- An update keeps every field its `payload` leaves out, so it requires none the record
  holds. A create takes each default its schema shows.
- Send no field as `null` to mean "left out": the API refuses a null `target`,
  `expected_updated_at` or `instance`. MCP reads one as left out.
- A caller who may not run the capability is refused `forbidden` whatever it sent.

### What policy can do to a call

An operator can allow, hold, or deny each capability per client. Handle all three:

| Outcome | Response | Client should |
|---|---|---|
| Allowed | `200`, the capability's result | carry on |
| Held | `202`, `status: "awaiting_approval"`, with `approval.id` and `approval.review_url`. Over MCP, a task to a client of the tasks extension ([below](#calls-as-mcp-tasks)) | report it, then read `approvals` by its id or wait on the task. Retrying returns the same request |
| Refused | `403`, error code `denied_by_policy` | stop |

With no rules set, HQ holds an agent's destructive calls, its changes to gated
infrastructure (`default_hold.held_by_default`), and any call its capability says always
waits, such as a playbook's run that changes a machine or a command that asks for a
[passkey](Security.md#passkey). No rule may allow that last kind. The rest of the rules
are in [Security](Security.md#what-hq-enforces).

A person's own device stands as its person: no rule reaches it and nothing it asks for
is held. A command that asks for a passkey answers it `401`
`insufficient_user_authentication` with a `WWW-Authenticate` challenge (RFC 9470), and
its person does it in HQ in the browser.

### Playbooks, held requests and runs

| Read | Holds |
|---|---|
| `/resources/playbooks/` | each adopted playbook: the command that runs it (`automation.<id>.run`), its effect, and in `reachable` the machines a run may name now |
| `/resources/playbook_scans/` | what each scan of the playbooks' repository changes, refuses and widens. A person adopts or rejects it in HQ, never a token |
| `/resources/approvals/<id>/` | a held call by its `approval.id`: `done`, `said`, the `change` its card in HQ shows, the `operation` it queued, and once done the call's `answer` |
| `/resources/runs/<id>/` | a playbook's run by its `operation.id`: its machines, who asked and approved it, and each task's outcome and message |
| `/resources/work/` | those runs with HQ's jobs, by `kind` (a playbook's command), `host`, `correlation` or `state` |
| `/resources/workflow_runs/` | each time through a workflow, by `state` |

A hold is its asker's alone: another caller's id answers `not_found`, as an id nothing
holds does. A value HQ withholds from a `change` is `redacted`, with neither side.

### Refresh

`infrastructure.controller.refresh` has the controller read again. It needs
`manage_infrastructure`, and is a change, so it takes a retry key.

| Subject | Reads now |
|---|---|
| `connection_refs` | every kind each connection's credential reads |
| `kinds` | each kind named |
| `every_connection` | everything, and is sent alone |
| none | what is due already |

An unknown connection is `not_found`, an unknown kind `invalid_input`. The call answers
at once, and the controller reads in its next pass
([Rows of a controller's pass](Derived-Facts.md#rows-of-a-controllers-pass)). A
reading's age moves only once it was read. HQ's own pages say a read went unanswered
after `SEVERINO_READ_REQUEST_SECONDS`, 15 minutes.

A finding names the read its check rests on as `read_now`, where one is involved.

### What each surface exposes

Every read is a `ResourceSpec`, declared once by the domain that owns it. One
declaration serves every door: the API (`/api/v2/resources/<name>/` and
`/<name>/<id>/`), MCP (`list_resource`, `get_resource`), the shell (`manage.py hq_call`
over those tools) and the SDK (`hq_sdk.resources`). `/api/docs/` lists each one, with
what it holds and the query it takes.

Its description names what it needs in `required_capabilities`: `read` for all but a few
(the audit log, contact submissions, the calendar). An unknown filter, a repeated URL
parameter or a missing grant is refused before anything is read. Topology and findings
have routes and tools [of their own](#connections-topology-and-findings).

**A field mask.** Every list and detail read takes `fields`
([AIP-161](https://google.aip.dev/161)): `?fields=observed_at,items.waiting` over HTTP,
a list of paths on MCP and the SDK. Without one, a record is whole, and a list's items
hold the `fields` `describe_resources` names for the list.

| Path | Selects |
|---|---|
| `*` | every field |
| A name | its whole value |
| A dot | a step into an object, or into every element of a list |
| Paths that share a prefix | merged; a whole value wins over a path into it |
| A name the record's type does not have, or a path into a scalar | nothing: refused `invalid_input`, naming the names there are |

A masked answer still validates against the document, which gives it a type of its own:
`<Name>Partial`, a copy of `<Name>` that requires no field, at any depth.


**A list** takes `page`, 1 first, and `limit`, at most 100 unless its kind says
otherwise. `next` and `previous` are the numbers of the pages beside this one, null past
either end. `total` counts every match, null on a list too long to count. A row added or
removed between two reads moves the rows after it, so one can be skipped or shown twice.
A ranked list (search, `analytics`) answers its top `limit` and takes no `page`.

`describe_resources` with a kind's `name` answers what else its list takes:

- a filter that offers a choice takes several values, comma-separated
  (`?status=active,idea`);
- `sort` is one of the names its schema lists, the first by default;
- `since` and `before` are ISO 8601 date-times, one with no offset in HQ's time zone;
- `query` puts the best match first, unless a `sort` is asked.

**Readings.** `readings` lists each type of reading and reads one whole.
`reading.records` lists the records themselves, each `{kind, record}`, by `kind` and by
`where`, the kind's own record fields. A field that holds a list matches when the list
holds the value given. `where` needs a `kind`. So a repository's runs on `main` are,
over HTTP and on MCP's `list_resource`:

```text
GET /api/v2/resources/reading.records/?kind=github.workflow_run&where[repository]=example/hq&where[branch]=main
```

```json
{"name": "reading.records", "filters": {"kind": "github.workflow_run", "where": {"repository": "example/hq", "branch": "main"}}}
```

The `analytics` resource's `coverage.missing_days` counts the days HQ has not read. A
day a site had no visit is not one of them.

### Connections, topology and findings

**Connections.** `/connections/` (MCP: `describe_connections`) lists each connection
type HQ knows, with its abilities and whether the token may use each. `?name=` answers
one with each ability's summary, scopes and capability. Its instances are the
`connections` resource: their state, the scopes granted and missing, what they reach,
and when they were read, never secret material. How a type is declared:
[Extensions](Plugins.md#connections).

**Topology.** `/topology/` (MCP: `get_topology`) is the graph of what HQ manages,
derived as [Derived Facts](Derived-Facts.md#topology) says. It answers "what depends on
this" and "what this depends on". Asked with no `lens` and no `focus`, it answers the
counts and the lenses that would narrow it.

| Parameter | Does |
|---|---|
| `lens` | narrows it to one standing question |
| `focus=<node-id>` | keeps the nodes around one: `machine:<name>`, `service:<hostname>`, `zone:<domain>`, `resource:<key>`. One not on the map is a 404 `not_found` |
| `direction` | `inbound` to what stops when the focus does, `outbound` to what the focus stops without, `both` along every edge |
| `depth=1..5` | how many hops, 2 by default |

A value outside these is a 400 `invalid_input` naming the choices. `trace.hops` gives
each node's shortest distance from the focus. A node's `actions` name existing
capabilities, run like any other.

**Findings.** `/findings/` (MCP: `get_findings`) lists the open problems, most severe
first, each in the shape `Told` (`hq/platform/application/findings/told.py`).

| Parameter or member | Means |
|---|---|
| `rule` | only this rule's findings. A rule HQ does not have is a 404 `not_found` |
| `severity` | a floor on the ladder `serious`, `attention`, `neutral`, `good` |
| `limit` | how many are returned, at most 100. Absent, the API answers every one, and MCP the two most severe |
| `summary.findings`, `summary.tones` | count every finding, whatever the floor and the limit |
| `summary.returned`, `summary.truncated` | how many came back, and whether the limit held any back |

A finding's `consequences` are the findings it explains. It carries its help in two
lists. `presses` are the capabilities the reader may run, each `held` where the call
waits for an approval; `no_help_reason` says why HQ would refuse them all now. `steps`
are what a person does elsewhere: `run` is a command on their own machine, and `do` is
in words.

An agent cannot follow a web path, so `get_findings` tells the same actions as `calls`,
each a tool call, `{label, does, tool, arguments}`:

| `does` | Call |
|---|---|
| `press`, a command that settles it | `execute_capability`, beside its `effect`, `refusal` (why HQ would refuse it now) and `held` |
| `read` | `get_resource` of its subject's `relationships`, or `get_topology` around it |
| `check` | the read its check rests on, then `get_findings` with its `rule` |

Its `payload` holds what HQ already knows. Add an `idempotency_key` for an effect other
than `read`, and any field the capability's schema still requires.

### Compatibility policy

Version 2 is the only contract and requires durable idempotency for state changes. HQ
keeps no older shape beside the current one: a change that removes a field, tightens
accepted input or changes retry semantics moves every caller in the same change, and the
committed document shows it in review.

## Errors

Always `{"ok": false, "error": {"code", "message", "details", "retry_after"}}`, the last
two only where they apply. Branch on the status; the code says which cause. A code has
one status wherever it is answered:

| Status | Codes | What to do |
|---|---|---|
| 400 | `invalid_input`, `invalid_json`, `target_required`, `target_not_allowed`, `idempotency_key_required`, `invalid_idempotency_key` | fix the request |
| 401 | `invalid_token` | get a new token |
| 401 | `insufficient_user_authentication` | have the person do it in HQ, with their passkey |
| 403 | `insufficient_scope` | have an operator grant `details.scope`, at `details.grant_url`, then sign in again |
| 403 | `forbidden`, `denied_by_policy`, `operator_rejected` | stop: asking again gets the same answer |
| 403 | `agents_paused`, `agent_blocked`, `device_awaiting_approval`, `device_blocked`, `device_unknown` | ask the operator, on the Agents page |
| 404 | `not_found`, `unknown_capability`, `unknown_resource`, `approval_subject_unreadable` | follow `details.next` or `details.closest` |
| 405, 413, 415 | `method_not_allowed`, `unsupported_operation`, `request_too_large`, `unsupported_media_type` | fix the request |
| 409 | `conflict` | read the record again |
| 409 | `idempotency_conflict` | use a new key for a new request |
| 409 | `precondition`, `rejected`, `work_failed`, `refused_hold` | read the message: the record's state or the command has to change |
| 409 | `expired`, `stale`, `withdrawn` | a held change that will not run. Ask again if it is still wanted |
| 429 | `rate_limited`, `too_many_calls` | wait `retry_after` seconds, which the `Retry-After` header repeats |
| 429 | `too_many_pending_approvals` | wait for the operator to decide some |
| 500 | `operation_failed` | HQ's log holds the cause |
| 503, 504 | `upstream_unavailable`, `tailnet_unavailable`, `not_configured`, `call_timed_out` | try again later. A call that timed out may still finish, so repeat a change with the same key |

`Code` in `hq/platform/application/refusal_codes.py` declares each one, and each
operation in the document lists the codes it answers.

`details` says what gets past a refusal, where something does:

- `next` is a call that finds what was missing, an MCP tool and its `arguments`. The API
  serves it as the route of that name.
- `closest` is the read of each of up to three records or resources nearest the one
  asked for. It names no record the caller could not list.
- `field` is the argument to send, and `identifier` the field a kind's records are
  addressed by.
- For `invalid_input`, `details` is the list of what was wrong, each with its `type`,
  `loc` and `msg`. A resource's read puts that list under `errors`, beside the `filters`
  its list takes.

An `invalid_input` message names every offending field and why, in one sentence:
`project.create: name is required.` Neither it nor `details` repeats a value the request
carried. A field a command does not have is refused at any depth, and a value of another
JSON type is never read as another (`"3"` for `3`). A field that names a record HQ does
not have is refused `not_found`.

## An agent's limits

| Past this | An agent is refused |
|---|---|
| 120 calls a minute, 30 of them at once in a burst | `rate_limited` |
| 4 calls at once, 8 for all agents together, or 16 listen streams | `too_many_calls` |
| a tool call waited on for 60 seconds | `call_timed_out`, over MCP alone |

The settings are `SEVERINO_AGENT_*` in `hq/config/settings.py`. A refused call runs
nothing. The API answers `429`. MCP answers a tool call with an error result, the wait
repeated in its `_meta.retry_after`, and still serves `initialize` and the tool list,
since a client drops a server whose connection is refused.

## Safe retries

Every capability whose effect is not `read` needs a retry key, from every caller but the
host's shell. Make one opaque key for each change, and keep it when you retry that
change.

| Door | Where the key goes |
|---|---|
| API | the `Idempotency-Key` header |
| MCP | `idempotency_key` in the payload, since a tool call has no headers |
| A form in the browser | HQ makes it and keeps it hidden |

- A change without one is refused `idempotency_key_required`, once the caller is known
  to be allowed it. The schemas describe the key. A malformed one is
  `invalid_idempotency_key`.
- HQ stores the answer in the same transaction as the change. A retry gets that answer,
  marked `Idempotency-Replayed: true` over HTTP, and the command does not run again,
  even after a restart.
- The same key with another request is refused `idempotency_conflict`.
- Only a call that ran keeps its answer. After a refusal, or a hold, the same key runs
  once what stopped it has changed.
- A key belongs to its agent, one client as one person, so it replays whether the call
  came by the API or by MCP. It lasts 24 hours.

`run_call` in `hq/platform/application/capabilities.py` is the one place a key is read,
required and kept.

## Contract tooling

The host and controller descriptions pin OpenAPI 3.2.0, the version the controller
generator's parser (kin-openapi) recognizes. Move both to 3.2.1 when it does.

| Run | To |
|---|---|
| `mise run fix:derived` | rewrite the committed `hq-api.openapi.json`. `mise run lint` names it when it is behind |
| `mise run lint:openapi` | validate every description against the specification |
| `mise run test:api-properties` | send generated requests to every operation, and follow every link, through the real WSGI stack. CI's Test job and `mise run check` run it; `fast` does not |

### The document

`hq/platform/api/openapi.py` derives the document from the API's routes and the
capability, resource and domain registries, so one added anywhere appears in it with no
edit. An extension keeps no API document of its own.

- **Each fragment is said once.** A described fragment several declarations share is a
  named type alias (`type Notes = Annotated[str, Describe(...)]`). A repeated one, a
  property that says nothing, or an object naming no field fails `fragments.said_once`,
  in development and in every test that builds the document.
- **A TypedDict that extends another** refers to each inherited field in its base. It is
  never `allOf` the base, which is closed and would refuse the keys added.
- **A playbook's inputs** are an operator's data, so a served document is never refused
  over them: what it says wrong is logged as `api.document.refused`.
- **Links** say what an answer leads to: the next page, a record's read, each command
  that takes it as the target, a held change's approval and a run (`_Builder.links`).
  `tests/fuzz/api_links.py` walks them.
- **Tags** place each operation in the section of the domain that declares it, else of
  the domain whose page it is, else of the resource it acts on
  (`hq/platform/api/tags.py`). What none places fails the build.

### The reference

`/api/docs/` (System > API) draws the document in a vendored viewer
(`static/vendor/scalar`, pinned in `UPSTREAM`). It is a reference, not a client: its
request client is off, and its samples are curl. `static/css/api-reference.css` hands it
HQ's tokens, so it follows the operator's theme. Its Content Security Policy is HQ's,
less what the viewer cannot satisfy (`hq/platform/api/reference.py`). After replacing
the bundle, `hq/platform/api/tests/test_reference.py` says what moved.
`mise run dev:look api/docs` shows it drawn, and no browser gate opens it.

### MCP tools

`hq/platform/mcp/server.py` serves the tools on the SDK's low-level server, and
`hq/platform/mcp/binding.py` validates and calls each. A tool is one handler in
`hq/platform/mcp/services.py`, listed in `HANDLERS` (`declarations.py`), and everything
a client is told of it is derived:

| Told | From |
|---|---|
| `inputSchema` | the handler's signature, as one closed and strict Pydantic model. `get_topology` and `get_findings` declare the query model the API's routes use, so both doors refuse one input in one sentence |
| `description` | its docstring, and for the resource tools each kind's filters and identifier |
| `title`, who may run it, its answer's budget | `@tool(...)` |
| `outputSchema` | its return annotation |
| `annotations` | `declarations.hints`: every tool but `execute_capability` is `readOnlyHint` |

- **Who sees a tool.** `requires` is one rule: `tools/list` leaves the tool out by it
  and a call is refused by it, so the two never disagree. Prompts, fixed resources and
  the API's endpoints (`_endpoint(..., requires=...)`) declare theirs the same way. A
  read behind a door asks nobody's permission again.
- **`execute_capability`** states the worst case for a write. It is also
  `idempotentHint`, since every change carries a retry key.
- **`describe_capabilities`** answers an index, without summaries or schemas, and each
  entry in full once narrowed by `name` or `resource`.
- **An absent `limit`** is each door's own: `list_resource` answers 4 `notifications`,
  and `get_findings` 2 findings, since each carries its evidence.
- `limit` and `page` are `list_resource`'s own arguments, refused inside `filters`.

**Answers.** Every `outputSchema` is an object that is `anyOf` the tool's success and
the refusal envelope. The specification has every structured result meet the schema,
with no exception for `isError`, and HQ's refusals carry `structuredContent`, so the
success alone would be broken by every refusal.

- Each schema is a document of its own, so its definitions are written out where they
  are used, without titles or descriptions (`shapes.answer_schema`). What each field
  holds is in the API document, which types the same answer.
- It is open, so a field an answer gains does not break a client.
- A success leaves out each field that holds its default: the one its type declares,
  else null, empty text, `false`, or an empty list or object. The schema states that
  `default`. A zero is a figure, so it is said.
- The API answers every field, since its readers index each key.

**Lists.** A client may keep the tool, prompt and resource lists for ten minutes
(`CACHE_HINTS`). What a revoked grant opened may stay listed until then, while every use
of it is refused. On a `subscriptions/listen` stream it hears sooner, by
`notifications/tools/list_changed`. On the 2025 transport its session id names the tool
list it was told (`hq/platform/mcp/sessions.py`): once that list changes, HQ answers the
old id 404, and the client initializes again.

**A stream watches resources.** It may name up to 16 `hq://` addresses
(`resourceSubscriptions`), and is sent `notifications/resources/updated` for each whose
answer moved.

- HQ reads one again, as the caller, only when a change writes a table its last read
  used. Each such read spends one of the agent's calls.
- An address the caller may not read refuses the whole listen. One it can no longer read
  later is dropped.
- Events wait while the agent is paused, blocked or on an unapproved device.
- The stream ends when its token expires.

`mise run watch <address>` holds one from a shell
([Development](Development.md#watching-a-resource)).

### MCP prompts and resources

The same server offers what a person reaches through an agent's client: prompts, which
Claude Code lists as `/hq:<prompt>` commands, and resources, which it offers in its `@`
menu (`hq/platform/mcp/prompts.py`, `hq/platform/mcp/resources.py`).

| Prompt | Asks for |
|---|---|
| `notifications` | every page of `notifications` |
| `status-brief` | HQ itself (`hq`), its `health`, and the open findings at `attention` or worse, ten at most |
| `held-requests` | every change of the caller's that waits for a person (`approvals`) |

| Resource | Reads |
|---|---|
| `hq://notifications` | every notification |
| `hq://approvals` | the held requests |
| `hq://hq` | the `hq` resource's list |
| `hq://<kind>/{identifier}`, a template per kind | one record, through `get_resource` |

- A prompt is one message in the user's voice: the ask, and the tool calls that answer
  it. It reads nothing itself, so HQ's records arrive as tool results
  ([Security](Security.md#outside-text)).
- Every kind the caller may read one record of has a template, an extension's included.
  The identifier is percent-encoded, and completes from the kind's own list, at most 100
  values.
- Each read is the application's own, as the caller, so nothing is listed or read past
  its grant. The held requests are the caller's own, or every one for a person.
- A paused agent still reads the lists, so it keeps its connection. `prompts/get` and
  `resources/read` are refused as a tool call is.
- Outside a tool call a refusal is a protocol error, with HQ's code in `data.code`:
  `-32602` where the request names or sends something wrong, `-32603` for a failure, and
  `-32600` otherwise.

### Calls as MCP tasks

A client on protocol 2026-07-28 may declare the `io.modelcontextprotocol/tasks`
extension on a request. A call that HQ holds, or that queues work, is then answered with
a task (`resultType: "task"`) whose `taskId` is the hold's `approval.id` or the work's
`operation.id`. A client that declares nothing keeps the call's answer. The SDK ships no
tasks, so HQ serves the extension's methods itself (`hq/platform/mcp/tasks.py`).

| What became of it | `tasks/get` answers |
|---|---|
| Waits for a person | `working`, polled every 30 seconds, the longest interval Claude Code honors |
| Its work is queued, running or waiting to go on | `working`, polled every 2 seconds |
| Approved with no work, or its work succeeded | `completed`, `result` the call's answer with its operation as it ended |
| A step of its work failed | `completed`, `result` a tool error coded `operation_failed`, whose `details` is that answer, with the step that stopped it as `stopped_at` where that is a later one |
| Rejected | `completed`, a tool error coded `operator_rejected`, with the operator's note |
| Lapsed, or overtaken by a change to what it acts on | `completed`, a tool error coded `expired` or `stale` |
| Withdrawn, or its work cancelled before it ran | `cancelled`, with no `result` |

- `statusMessage` says what was asked and where it stands, with the review page's
  address while it waits.
- `ttlMs` is the hold's window while it waits, then null: HQ keeps the record.
- A refusal is never `failed`, which the
  [extension](https://tasks.extensions.modelcontextprotocol.io) keeps for a JSON-RPC
  error.

Security properties:

- The task is the hold or the operation itself, read afresh each time. Its id is that
  record's random UUID, and one task follows every step its call started
  (`work_runs.call_work`).
- Nothing in the extension approves or rejects a hold. `tasks/update` acknowledges and
  changes nothing.
- `tasks/cancel` runs what the asker could: `approval.withdraw` while no person has
  decided, `automation.run.cancel` while no worker has started the run, each under its
  own rules and audit. Anything else goes on, and the answer is the same empty result.
- A task answers only the client, person and interface that asked. Any other id is
  refused with the same `-32602`, so an agent cannot tell another's task from an id
  nothing holds.
- The task methods are braked as `prompts/get` is, and answer `-32021` to a request that
  did not declare the extension.
