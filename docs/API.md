# API

The machine API is a delivery adapter beside the web UI, the CLI and MCP
([Architecture](Architecture.md)). It lets a phone, a Shortcut or a cron job run
an HQ capability over HTTP.

It adds no capability, no domain model and no business rule. Every command
comes from `hq/platform/application/capabilities.py` and every read from
`hq/platform/application/resources.py`.

To call it, read [Setting up a client](#setting-up-a-client), then
[Using it](#using-it). [Contract tooling](#contract-tooling) is for changing
it, and its [MCP tools](#mcp-tools) section for the door agents use.

```
hq/platform/application/tokens.py   verify a token HQ did not issue, for every door
hq/platform/api/views.py            the transport
```

## HQ verifies; it does not issue

There is no credential table in this repo, no minting UI, and no token to
rotate. Access tokens are issued by **Pocket ID**, which already owns every
other credential in the fleet, and HQ only checks them:

| | |
|---|---|
| **No token to leak** | HQ stores no access token a client sends, so a copy of its database holds none. What the database does keep of a secret: [Security](Security.md#production-checklist). |
| **Revocation is central** | Revoke the client in Pocket ID and it stops working everywhere at once. |
| **Real scoping** | A credential can be granted `example.write` and nothing else. |

A web operator holds every capability HQ has. A token holds less:

| Token | Principal | Holds |
|---|---|---|
| Any client's | an agent, here as on `/api/mcp/` | the permissions the token was granted, never widened, within the role of the person who signed it in, if one did ([Security](Security.md#agents)) |
| A client an administrator gave the `own_device` permission | a person's own device | the permissions the token was granted within its person's role, those held for a person in the browser included; the Agents pause does not stop it |

An agent's call from a tailnet device does nothing until that device is approved
for its client: at once where the device's tailnet owner is the person the agent
acts for, else on the Agents page. Until then it is a 403
`device_awaiting_approval`. From a device a person blocked it is a 403
`device_blocked`, while the client's other devices run. Where the deployment
has a tailnet, a call no tailnet device sent (from loopback, or an address no
peer holds) is a 403 `device_unknown`, and one tailscaled could not answer for
a 503 `tailnet_unavailable` with `retry_after`. Only a deployment with no
tailnet keeps the client's own rules for every call, and a person's own device
needs no approval ([Security](Security.md#agents)).

The catalogs' `permitted` flags (capabilities, resources and connections,
here and on `/api/mcp/` alike), and the `refused` flag of MCP's capability
index, say what the caller may use after that cap, by the same rule its use
is refused by.

A capability held only by a person (an upload, an approval, adopting
playbooks) is out of any token's reach, whatever its grant. So neither the
catalog nor the OpenAPI
document lists it for one. A person's own settings, pins and dismissals are a
token's only where a person signed it in, so the catalog lists them to that
token and never to a machine's own.

## Configuration

| Setting | Meaning |
|---|---|
| `SEVERINO_API_RESOURCE` | The Pocket ID API resource URI. **Empty disables the surface.** |
| `SEVERINO_API_LEEWAY_SECONDS` | Clock-skew allowance: 30 seconds. |

Empty disables the surface because without a resource to check `aud`
against, a token minted for any other API on the same Pocket ID instance
would verify here on its signature alone.

## Setting up a client

HQ writes its own API in Pocket ID. It makes the API with
`SEVERINO_API_RESOURCE` as its **Resource**, lists a permission for each
capability a token could carry and `own_device`, and writes each agent's grant
from the Agents page. The `pocket_id` connection does it: a client of its own
that only the controller holds. Once, in Pocket ID:

1. Register HQ's manager client, which proves itself with a key the
   controller holds and no secret, with the values and steps the Connections
   page shows.
2. With the [features for agents](Single-Sign-On.md#features) enabled, in
   **Administration → Claim mappings**, duplicate the
   built-in policy and, in the copy, mark **Access token** on the `groups`
   mapping, leaving it released with its own scope (`groups`). Make the copy
   the **Default policy**: a client registered by its metadata document, as an
   MCP client is, takes the default. HQ resolves an agent's role from that
   claim
   ([Roles](Security.md#roles)) and refuses a person's token without
   `groups`, so this comes before HQ does.

The resource becomes the `aud` claim and **cannot be changed later**. Pocket
ID stores it without a trailing slash, so HQ reads `SEVERINO_API_RESOURCE`
that way too. `mise run test:pocket-id` walks HQ's clients and this API
against the Pocket ID release mise pins. MCP is
served at `/api/mcp/`, under the same path, so its resource metadata names this
one audience too.

Each sweep declares the API from the catalog HQ runs, extensions included, and
the controller replaces Pocket ID's list with it, so a release that adds a
capability reaches Pocket ID with no step. Pocket ID refuses a sign-in that
asks for a permission it does not list, so `scopes_supported` names only the
permissions Pocket ID accepted at the last apply.

The permission keys are HQ's capability names on purpose. A mapping table
between the two systems would be a third home for the authorization model, and
the first to go stale when an extension adds a capability. So the list is
written from the catalog, never typed. HQ keeps no admin key: Pocket ID's admin
keys carry no scopes, so one could do anything.

Adding an agent, one a person signs in or one that signs in as itself, is done
on HQ's Agents page, under **Add an agent** (`/agents/add/`): each step in
order, and each value to copy. One client per agent, so each has a key of its
own and the token's `client_id`, the actor in HQ's audit log, names it.

An agent's row says whether its tokens are let in, and its **Grant** press gives
them what it may do. A person's agent gets every permission but `own_device` on
behalf of people. An agent that signs in as itself gets the permissions chosen
there, and is listed from when it is registered, so its grant comes before its
first call. A public client, as every agent named by a metadata document is,
cannot use client credentials, so it acts only for a person. The row also names
a permission HQ offers that a person's agent did not carry from its last
sign-in, which its next one asks for. What an agent named by a metadata document
may and may not get: [Security](Security.md#agents-named-by-a-metadata-document).

Removing the last agent of a client takes its grant back in Pocket ID, where
the client itself stays. HQ never gives `own_device`, and keeps it on a client
where an administrator gave it. A registered client holds only what HQ declares
for it: a grant given only in Pocket ID lets no token in, and its row says so.

A person's own device (the phone app, a Shortcut) is a client of its own too,
signed in by that person, and its user-delegated grant on the API also holds
the `own_device` permission. Give that permission to no other client. HQ
never selects it for metadata-document agents, and refuses it on a
client-credentials token and on a client named by a URL.

On a person's own device's client, add the groups that may sign in
under **Allowed groups** on the **Access** tab. Pocket ID refuses anyone else
before HQ ever sees a token, and a client made in the admin UI admits nobody
until a group is chosen.

### An agent of your own

A program you wrote is an MCP client over HTTP, at HQ's address with `/api/mcp/`
after it. Who it acts for decides how it signs in:

| It runs | It signs in | It may do |
|---|---|---|
| with someone at it | as that person: authorization code with PKCE | what its grant holds, within that person's role |
| with nobody at it | as itself: client credentials, proved with a key | the permissions you choose |

**As the person using it.** In Pocket ID, add a client of type **Public**. Give it an
ID you choose, its callback address and the groups that may sign in. In HQ, under
**Connections**, press **Apply HQ's config** on Pocket ID's **Manager client** card, so HQ
knows it. Then open **Agents** and press **Grant** on its row, under **Other clients in
Pocket ID**. It is listed there as an agent from then on.

**As itself.** Press **Add an agent** and open **Service agent**. Its row in
Agents then lists each value to copy. Its assertion is a JWT signed with its
key: `iss` is the row's **Assertion issuer**, `sub` its client ID, `aud` the
issuer Pocket ID's metadata names, with a new `jti` each time and an `exp` a minute ahead.
HQ's metadata offers every permission, and Pocket ID refuses a request for one
the client does not hold, so ask for the row's **Scope** and no more.

With the [MCP Python SDK](https://github.com/modelcontextprotocol/python-sdk), from 2.4 on:

- the first is `BrowserAuth`, set up as [a pre-registered client](https://py.sdk.modelcontextprotocol.io/client/oauth/#a-pre-registered-client).
  Its `ServerSettings` takes `http://127.0.0.1:8765/{issuer_hash}/callback` as `redirect_uri`
  and HQ's address with `/api` after it as `resource`. The callback address to give Pocket ID has,
  in place of `{issuer_hash}`, what `issuer_hash("https://id.example.com")` from `mcp.client.oauth` returns;
- the second is `ClientCredentialsAuth`, with Pocket ID's address as `issuer`, the row's
  **Scope** as `scopes`, the same `resource`, and an [`assertion_provider`](https://py.sdk.modelcontextprotocol.io/client/oauth-migration/#with-a-private-key)
  made by `SignedJWTParameters`: the row's **Assertion issuer** as `issuer`, its client ID as `subject`, the
  text of `agent-private.pem` as `signing_key` and `ES256` as `signing_algorithm`.

Where your own authority signed HQ's certificate, a program trusts it only once told. For Python set
`SSL_CERT_FILE`, and for Node `NODE_EXTRA_CA_CERTS`, to the authority's certificate,
the [`hq-root.crt`](Install-Without-Tailscale.md#4-trust-it) your devices trust.

**For a model with a small context,** give it each tool's name, description and
input schema, about 3,000 tokens in all. The output schemas are six times that, and HQ's
answers read without them. The input schemas use `$ref`, `anyOf` with `null`
and `pattern`: where a model's function calling refuses one, resolve the
references, drop the rest, and HQ still checks each call and says what is wrong with it.

## What policy can do to a call

An operator can allow, hold, or deny each capability per client. Handle all three:

| Outcome | Response | Client should |
|---|---|---|
| Allowed | `200`, the capability's result | carry on |
| Held | `202 Accepted`, since nothing has happened yet: the `AwaitingApproval` the document lists under `202` on every capability that changes something, `status: "awaiting_approval"`, with `approval.review_url`; over MCP, a task to a client of the tasks extension ([below](#calls-as-mcp-tasks)) | report it, then read `approvals` by its id or wait on the task; retrying returns the same request, at `202` |
| Refused | `403`, error code `denied_by_policy` | stop |

With no rules set, changes to gated infrastructure are held, and so is
anything destructive, because an API client is an agent
(`capability_policy.decide`). A procedure run that changes a machine is held
whatever the rules say, since no rule may allow it. The rules themselves are in
[Security](Security.md#what-hq-enforces). A command that asks for a
[passkey](Security.md#passkey) is held for an agent whatever its rule says.

A person's own device is no agent: it stands as its person. So the `/agents/`
rules do not reach it, and nothing it asks for is held. A command that asks for
a passkey answers it `401` `insufficient_user_authentication` with a
`WWW-Authenticate` challenge (RFC 9470): no token carries that proof, so its
person does it in HQ in the browser.

### Finding a playbook, reading a hold and a playbook's run

Every adopted playbook lists at `GET /v2/resources/playbooks/`: its id, the
command that runs it (`automation.<id>.run`), its effect, and in `reachable`
the machines a run of it may name now, the ones HQ's runner has a login to as
the playbook needs. A read of one adds what its Run page states of it. The
newest scan of the repository reads at `/v2/resources/playbook_scans/`: each
playbook it changes, what HQ refuses in it, what adopting it widens, and
whether it waits for a person, who adopts or rejects each change or all of
them in HQ; a token is refused both.

A held call's `approval.id` reads where it stands at
`GET /v2/resources/approvals/<id>/` (MCP: `get_resource` of `approvals`, or
`hq://approvals/{id}`): `done`, `said`, the `operation` its approved call
queued, and once done the call's `answer`, as a task's `result` reads it
([below](#calls-as-mcp-tasks)). Its `change` is what the request's card in HQ
shows, from the same object (`approval_review.review`): `rows`, each value
before and after; `records`, where it changes several; `warnings`; and
`facts`, such as what a preview found, the commits it applies and what it
interrupts, each `said` apart from what stands `beside` it, with its page. A
value HQ withholds is `redacted`, with neither side. A playbook's run reads at
`GET /v2/resources/runs/<operation_id>/` by the `operation.id` its answer
carried, and over MCP a client of the tasks extension waits on it as a task
instead ([below](#calls-as-mcp-tasks)). Each time through a workflow lists at `/v2/resources/workflow_runs/`, by `state`,
and the runs behind them with HQ's jobs at `/v2/resources/work/`, by `kind` (a
playbook's command), `host`, `correlation` and `state`.

- Each is a read under the caller's own `read` grant.
- A hold is its asker's alone (`askers.own`, as a task is): another
  caller's id answers `not_found`, as an id nothing holds does.
- A run shows what Runs shows of it: its machines, who asked and approved it,
  its worker while one runs it, and each task's host, name, outcome and
  message (`run_reads`), never the rest of the worker's report.

## Using it

An agent that signs in as itself asks Pocket ID for a token with an assertion
signed by its own key ([RFC 7523](https://www.rfc-editor.org/rfc/rfc7523),
which MCP's client credentials extension recommends): issued by HQ's address,
which its credential in Pocket ID names, for its client ID, to Pocket ID, good
for a minute and for one use. With the key the Agents page has it make, and
[step](https://smallstep.com/docs/step-cli/):

```bash
ASSERTION="$(step crypto jwt sign --key agent-private.pem \
  --iss https://hq.example.com --sub example-agent --aud https://sso.example.com \
  --jti "$(uuidgen)" --exp "$(($(date +%s) + 60))")"
```

Get a token:

```bash
curl -s https://sso.example.com/api/oidc/token \
  -d grant_type=client_credentials \
  -d client_assertion_type=urn:ietf:params:oauth:client-assertion-type:jwt-bearer \
  -d client_assertion="$ASSERTION" \
  -d resource="https://hq.example.com/api" \
  -d scope="example.write"
```

An MCP client that does this itself is set to `private_key_jwt` by hand, since
Pocket ID takes it and its metadata does not list it.

Ask what it may do:

```bash
curl -s https://hq.example.com/api/v2/ -H "Authorization: Bearer $TOKEN"
```

```json
{"ok":true,"data":{"actor":"example-automation","granted":["example.write"],...}}
```

Run a capability:

```bash
curl -s https://hq.example.com/api/v2/capabilities/example.import/ \
  -H "Authorization: Bearer $TOKEN" \
  -H "Idempotency-Key: $(uuidgen)" \
  -H "Content-Type: application/json" \
  -d '{"payload":{"records":[{"external_id":"sample-1","value":42}]}}'
```

### Routes

Every path, its methods and what each answers are the document's: `GET
/api/v2/openapi.json` (committed as `hq/platform/api/hq-api.openapi.json`),
rendered for the signed-in operator at `/api/docs/`.

`/api/` is exempt from the session-login redirect but **not** from
authentication. An anonymous request gets `401` with a `WWW-Authenticate`
header, never a 302 to an HTML login page: a Shortcut cannot fill one in, and
would record the redirect as success while importing nothing.

### Names

Every capability and resource name, the host's and each extension's, is
dotted snake_case:

- A capability is `<area>[.<noun>…].<verb>`: the area it belongs to, the
  singular nouns it acts on, and the verb last (`contact.submission.review`,
  `infrastructure.resource.restart`, `example.sync`). `list` reads many and
  `read` reads one or a whole (`lookup.address.read`). A plural noun names a
  set the verb acts on whole (`dashboard.panels.refresh`).
- A resource is `[<owner>.]<noun>`: plural for records read one by one
  (`projects`, `contact.submissions`), a mass or singular noun for a whole
  read at once (`tailnet`, `records`). The owner comes first only
  where the noun alone would not say whose records they are, and no resource
  is named `resources`: the path it is served at says so.

A declaration whose name is off these patterns, the host's or an
extension's, does not compose: `hq/platform/application/integration_validation.py`
refuses it as the integration graph is built. A capability's verb is one of
the `VERBS` declared there, so a new verb joins on purpose. A rename moves the rows HQ keeps under
the old name through `hq_sdk.migrations` ([Extensions](Plugins.md#renaming-a-capability)).

### The reference

`/api/docs/` (System > API) renders the document for the signed-in operator in
a vendored viewer (`static/vendor/scalar`, pinned in `UPSTREAM`). It is a
reference, not a client:

- **Structure** is the document's own tags, nothing page-specific. Each
  operation stands in the section of the domain that serves it, the host's core
  and every extension alike (`Tags` in `hq/platform/api/tags.py`). That is the domain that
  declares it, else the domain whose nav item is its page, else, for a command,
  the domain of the resource it acts on. Only the API's own routes, which serve
  every domain (the root, the catalogs, this document and the generic `{name}`
  forms), are the API domain's (`hq.api`, System > API). It is where a client
  starts, so its group leads and it leads its group. The rest stand in the
  order of HQ's navigation, each domain in the group the bar draws its page in,
  which an extension may set for a host page. A group (`kind: nav`) stands
  where its first domain is, each domain under it by `parent`, and a domain
  outside every group in its own place. A domain named as its group is that
  group's section, with the others under it. A group says what it is for.
  `info.version` and the paths say the version, so no tag repeats it.
- **Appearance** is HQ's tokens, handed to the viewer's theme variables by
  `static/css/api-reference.css`. That sheet holds no color, size or face of
  its own, and both of the viewer's modes take the same tokens, so the page
  follows the operator's theme (`data-theme` on `<html>`, else the system's)
  with no toggle of its own. No rule of HQ's own stylesheet reaches the
  markup the viewer draws: its mount carries `data-vendored`, where each of
  HQ's layers gives way (`tokens.css`).
- **Facts are fields.** The permission an operation needs is its `security`
  requirement, the `bearer` scheme listing the HQ capabilities a token must
  carry. A capability's `x-hq-effect` is drawn on its operation
  (`showExtensions`), and each refusal's codes are its `code` field's `const`, or its `enum`
  where there are several.
- **No request is sent from the page.** The API takes a bearer token from the
  identity provider and never the browser session, so the viewer's request
  client and its token field are off. Samples are curl, written against the
  origin serving the page.
- **Search** covers the reference only and says so; ⌘K stays HQ's.
- **Nothing is fetched from, or links to, the vendor.** The policy is HQ's
  minus Trusted Types, which the viewer cannot satisfy.

`hq/platform/api/tests/test_reference.py` holds the configuration, the sheet
and the policy to the bundle (every option and variable is one the bundle
reads, every sample target it ships is hidden but curl, every style it writes
admitted). The viewer is the vendor's, so the browser gate opens none of it:
`mise run dev:look api/docs` shows it drawn. The document it draws is
held by `lint:drift-api-document`, `lint:openapi` and the API's own tests. After replacing the bundle, `test_reference.py` says what moved.

### Descriptions

Each capability description includes the domain `input_schema` and the complete
HTTP `request_schema`, including target and optimistic-concurrency fields,
unknown-field rejection, and whether an idempotency key is required. Clients
can therefore generate and validate requests from the deployed composition's
actual registry. An extension keeps no API document of its own.

A request the schema allows is one HQ accepts, past what only the stored
records decide (a name that matches no record, a conflict). Each rule a schema
keyword states is in the schema: a column's own rules, and the shapes a
command takes as `anyOf` or `oneOf` branches. A rule between a row's columns
that no keyword states (an end after its start) is listed in its own words
under `x-hq-rules`, on the field it is reported beside.

The envelope (`payload`, `target`, `expected_updated_at`, `instance`) is one type,
`CallEnvelope` in `hq/platform/application/call_envelope.py`, and
`request_schema` derives each capability's from it, with the command under
`payload` (required where the command has a required field) and the target
typed by its kind. `target_help` describes the target. An integer target is a
number or its digits, and `expected_updated_at` is a date and time, the
target's `updated_at` as it was read. `instance` is the workflow instance the
call is the press of, `<workflow>:<key>`: what the `sequences` read names in
`instance` and carries in its `press.call`, and a page's link as `?flow=`. A
press its instance no longer offers is refused `precondition`; without one the
call is filed under the one instance that offers it. The capability runner
reads every door's target, `expected_updated_at` and `instance` with it once
the caller's authority is settled. So the API, MCP, `hq_call` and `hq_sdk` refuse one off that shape
alike, `invalid_input` with the same sentence. A caller who may not run the
capability is refused `forbidden` whatever it sent. The API's body is that call
whole, so a field the envelope does not name or one sent as `null` is refused
there too, while MCP and `hq_sdk` read `null` as a field left out.

An update sets the fields its `payload` holds, and every field it leaves
out keeps its value; a new record takes each default its schema shows. An update
requires only its target: its `input_schema` requires no field the record
holds and shows no defaults, and its description says that a field left out
keeps its value. The update's handler declares what it keeps (`integration_specs.Kept`):
the record as a caller would send it, which `capabilities.validate_command`
lays the payload over and validates as one command, so a rule across two
fields reads the record as it will be. The runner hands a handler the names
of the fields the payload held when it declares `sent` (`capabilities._run`),
and `records.saves.written` is the one place a write reads them.

The optional `resource` field names the `ResourceSpec` the operation acts on,
giving clients a stable way to connect discovery, reads, and available writes.

Targeted capabilities also publish `target_label` and `target_help`, and may
publish `target_query`, `execution_notes` and `target_initial_fields`
([Extensions](Plugins.md#the-integration)). They are presentation metadata;
`target` remains the machine identifier contract.

Resource descriptions follow the same rule. A `ResourceSpec` declares its
label, summary, required permissions, list-query model, stable identifier, and
optional search projection once. HQ derives the API catalog and read routes,
the generic MCP tools, and global-search registration from that declaration.
Unknown filters, repeated URL parameters, unregistered resources, unsupported
operations, and insufficient grants fail before a domain query runs.

### Refresh

`infrastructure.controller.refresh` is the freshness loop. It marks HQ active,
rings the credential-free controller doorbell, and lets the pull-based
controller apply its usual cadence. The API process gets no provider
authority, and the caller gets the due decision behind the request.

With subjects it is "Refresh", and takes some connections and kinds together,
or every connection alone:

| Subject | Forces |
|---|---|
| `connection_refs` | every kind each connection's credential reads (derived from the observation registry through its provider) |
| `kinds` | each kind named |
| `every_connection` | the whole sweep |

An unknown ref is `not_found`, an unknown kind `invalid_input`. It needs
`manage_infrastructure`.

The request makes the rows of what it names due at once
([Rows of a controller's pass](Derived-Facts.md#rows-of-a-controllers-pass)),
and is audited once, against its connection. The controller's `sweep-due`
answer says what the rows due then have it read: in `kinds` each kind, in
`subjects` what of a kind was asked for by itself (a repository), and in
`steps` what the pass does beside reading kinds (probing the connections,
reading analytics).
A kind an inbound declaration keeps current (`InboundSpec.complete`) while
its channel is heard is due only after the idle interval, and a page opened
asks nothing for it. Of the repositories every pass still asks which moved, so
one whose delivery never arrived is read at the next pass.

A request is answered once a pass that began after it has read each reading it
made due, failed to, or found nothing newer than HQ holds, and the reading's
age moves only where it was read. One whose read an operation overtook, or
that had nowhere to hand a due run off to, still waits. A page says it went
unanswered after `SEVERINO_READ_REQUEST_SECONDS`. The web form is
`POST /infrastructure/connections/read/`, a `connection_ref` or `kind`
parameter for each subject; a GET is refused.

A finding names the read its check rests on as `read_now`, where one is
involved. A page asks the reads of every finding it shows from one Refresh at
the top of Notifications, and MCP's `get_findings` gives each finding's `check` calls:
that read and the rule's check after it.

### What each surface exposes

Every derived read is a `ResourceSpec`, declared by the host domain that owns it.
One registration serves the API (`/api/v2/resources/<name>/`), MCP
(`list_resource`, `get_resource`), the CLI (`manage.py hq_call` over those
tools) and the SDK (`hq_sdk.resources.list_resource` / `get_resource`). Each
handler calls the function its page calls. All need `read`, which a token
grants like any other permission.

The reference (`/api/docs/`) lists every resource under the domain that
declares it, with what it holds and the query it takes. Topology and findings
are projections with routes and MCP tools of their own (`/topology/` and
`get_topology`, `/findings/` and `get_findings`), which the SDK does not
re-export.

The registry import is the `hq.import` capability. The public registry refresh
is the scheduled `registry.refresh` job (`manage.py refresh_public_registry
--force` by hand). It runs when what it reads is due and when a sweep finds
an image it has not read, and no caller triggers it.

`connections` returns the infrastructure half of the connections page. How the
request being answered reached HQ (network admission, transport, proxy
identity and the caller's first hop) is Your connection's, which
`request.path` reads.

What another read holds, `hq`, `connections` and `request.path` leave to it:
`hq` names its container and its commit, which `containers` and `releases`
read whole, and counts its readings, which `readings` lists. HQ's own path is
the `service.paths` read of its hostname. What a service with no connection
would read is its `credentials` record.

Every list and detail read takes `fields`, a field mask in the AIP-161
convention: `?fields=observed_at,items.waiting` over HTTP, a list of paths to
the MCP tools and the SDK. Absent, a detail read returns the whole record. A
list read keeps each item to its kind's list fields, declared once on its
`ResourceSpec`'s `ListRead` and named by `describe_resources` as the list's
`fields`, so a page costs what it shows. `*` alone keeps the whole item: the
keys of the list's item type, which is the only shape a list answers and the
one the document types its items by. Selection happens after authorization,
and before derivation: a name the type does not declare is refused before
anything is read, and a record built through `records.saves.row` derives only
the top-level fields the answer keeps (`projection.answering`), and a costly
field handed to it as a `Later` is derived only when kept.

| Path | Selects |
|---|---|
| A name | its whole value |
| A dot | a step into an object, or into every element of a list, so that example returns `{"observed_at": …, "items": [{"waiting": …}, …]}` |
| Paths that share a prefix | merged; a whole value wins over a path into it |
| On a list endpoint | each path read in each item; the collection keeps its `count` |
| A segment no record or element at its depth carries, or a path into a scalar | refused with `invalid_input`, naming the names there are |

Every adapter reads `fields` beside the query, so no resource query may declare
a field called `fields`. The registry refuses one at startup.

A masked answer validates against the OpenAPI document. A document cannot say
an answer's shape follows a query parameter. So a read of a record or a row
answers `<Name>Partial`, a copy of the type's schema, and of every part a mask
can reach inside it at any depth, that lists no `required` key and tells no
branch apart by a discriminator. Each field it names keeps its type and stays
closed to keys it does not name. An answer no mask cuts, a command's included,
refers to `<Name>` itself, every field required. The test client validates
every answer it receives, masked ones included.

A list read is one page, asked for by its number as GitHub's sortable lists
are. `page` is 1 first (`?page=` over HTTP, and an argument of
`list_resource` beside its `filters` and `limit`, as `get_findings` takes
`limit`). `truncated` says more follow it, `next` and
`previous` are the numbers of the pages beside it, null past either end, and
`total` counts every match, so a page says where it stands ("2 of 7"). On MCP,
a `limit` or `page` sent inside `filters` is refused, so paging has one place
on every tool. A row added or removed between two reads moves the rows after
it, so one can be skipped or shown twice; a page number holds under any order,
which a key does not. Every list's handler cuts its page through the shared
helper, `projection.page_of`, or the read fails. A list whose query names no
`limit`, one its handler derives whole, takes `limit` and `page` all the same
(`ListRead.cut`): the resource layer reads them around the handler and
`page_of` cuts the derived list by them, and without a `limit` the page is the
whole list. So every list takes both. A list too long
to count on every read declares itself uncounted (`ListRead.counted`), and
its pages say whether more follow with `total` null.

A list that declares its sorts (`ListRead.sorts`) takes `sort`, one of their
names, which its schema lists; absent, it reads in the first. Each filter it
declares (`ListRead.filters`) takes several values, comma-separated
(`?status=active,idea`), which its schema lists where it offers a choice, and each
toggle (`ListRead.toggles`) is a flag. A list that declares a span of time
(`ListRead.span`, a `ListSpan` over one moment of its records) takes `since`
and `before`, each an ISO 8601 date-time, one with no offset in HQ's time
zone, keeping the records at or after the one and before the other. A list that adds up what it matched
(`ListRead.totals`) answers that as `totals` beside its page. A kind that
declares its search takes `query`, looked up in its search scope, the one the
site's search uses, with the best match first unless a `sort` is asked. A
kind whose query has no `page` (search, which ranks each scope apart,
analytics' ranked breakdowns, and an extension's query that declares a
`limit` and no `page`) answers a top
`limit`, narrowed rather than paged, with `next` null.

Readings leave only through their schema: `observations.admitted` drops any
field the record model does not name. `readings` lists each type of reading
and reads one whole; `reading.records` lists the records themselves, each as
`{kind, record}`, of one `kind` or of every type, filtered by `where`: values
of the kind's own record fields. Its filters are derived from the kind's
record model (`ObservationSpec.record`), so a new kind is filterable with no
code of its own. A field holding one text, number, flag or choice matches by
equality, one listing such values matches when it holds the value given, and
one a stored record leaves out holds its default. A value is held to its
field's type, `where` without `kind` is refused, and a field the kind's
records are not filtered by is refused naming the nearest one, or every one
there is. Over HTTP an object is sent member by member (the document's
`deepObject` style), so this repository's runs on `main` are:

```text
GET /api/v2/resources/reading.records/?kind=github.workflow_run&where[repository]=example/hq&where[branch]=main
```

and on MCP `list_resource` with `name` `reading.records` and `filters`
`{"kind": "github.workflow_run", "where": {"repository": "example/hq",
"branch": "main"}}`. Node ids are the topology's:
`machine:<name>`, `service:<hostname>`, `zone:<domain>`, `resource:<key>`.

### Connections, topology and findings

Connection descriptions are generated by `describe_connections` from
`ConnectionSpec`. The contract itself is in
[Architecture](Architecture.md#emit-once-derive-everywhere).
`/connections/` (the `describe_connections` MCP tool) answers `connections`:
the complete static family catalog, each ability by its name, label and
effect, with a token-specific `permitted` flag. `?name=` (`name` on MCP)
answers one family with each ability's summary, scopes, grant, capability
and what it acts on.

A connection's instances are the `connections` resource
(`/resources/connections/`, `list_resource` and `get_resource` on MCP), only
for families the token may inspect. Their state includes ability availability,
granted and missing scope names, targets, dependencies, status, and an ISO 8601
observation time. It never contains secret material. URL userinfo, query
strings, and fragments are rejected before a controller endpoint is stored, and
again at the output contract for instances an extension provides.

Scope coverage reports availability but never synthesizes an unregistered
operation. Adding a credential changes readiness and scope state, never the
shape of the contract. Instance discovery never spends an external API call.

The topology endpoint joins those connection observations to the deployed
ability registry and HQ's managed resources. It is a derived projection, not a
second inventory: nodes and edges disappear when their source declaration or
observation disappears. The projection requires the token's `read` grant, and
contains safe endpoint text, never credentials. Asked with no `lens` and no
`focus`, it answers the counts (`summary.kinds`) and the `lenses` that would
narrow it, with no nodes or edges; an unknown `lens` is a 400 `invalid_input`
naming every lens.

Node `actions` name the existing capability and target behind a possible
change; they do not create a topology-only mutation path. HTTP clients execute
those changes through `POST /api/v2/capabilities/<name>/`, with the normal
schema, authorization, audit and idempotency requirements.

The same endpoint is also HQ's impact engine, "what depends on this" and "what
this depends on" for any client, from the one graph:

| Parameter | Does |
|---|---|
| `focus=<node-id>` | selects a bounded neighborhood; a node the projection does not hold is a 400 `invalid_input` |
| `direction=inbound\|outbound\|both` | `inbound` to what stops when the focus does, `outbound` to what the focus stops without, `both` along every edge |
| `depth=1..5` | limits traversal; another direction or depth is a 400 `invalid_input` naming the choices |

An integer parameter here (`depth`, and the findings' `limit`) is ASCII digits,
optionally after a minus sign, and is refused otherwise with the code,
sentence and `details` MCP's `get_topology` and `get_findings` give for the
same value; each parameter
appears at most once.

The response's `trace.hops` records every selected node's shortest distance
from the focus. Tracing composes with `lens`, and costs no provider reads
beyond deriving the original authorized projection.

Findings are another projection of that same authorized topology. General
reads collapse several stale resource kinds onto their shared controller when
the graph proves one, and expose the explained kinds in `affected_scopes`.
Clients that need the underlying machine facts can request one declared
`rule`; causal presentation never destroys the exact observations.

| Parameter or member | Means |
|---|---|
| `severity` | a floor on the ladder `serious`, `attention`, `neutral`, `good` (`attention` also returns `serious`) |
| `limit` | caps how many are returned, most severe first |
| `summary.findings`, `summary.tones` | still count every finding, `tones` by the tone each one's urgency is drawn in (a notice is neutral) |
| `summary.returned` | how many came back |
| `summary.truncated` | whether the limit held any back |

A severity off the ladder, a limit below one or an empty `rule` is a 400
`invalid_input`. A `rule` no rule of this HQ has is a 404 `not_found`: an
extension's rules are known only once it is composed, so the document cannot
list them. The findings page lists each rule by its name.

Remedies remain references to registered capabilities. Read-only "what HQ can
do now" links come from the subject node's canonical actions, rather than a
second workflow registry.

A finding is told in one shape, `Told` (`hq/platform/application/findings/told.py`),
at every door: a page's row, Notifications, this API and MCP. A door that says less
names the fields it leaves out (`Leaving`).

It carries its help in two lists. `presses` are the registered capabilities the
reader may run, each a canonical `ActionLink`, `held` where the call waits for
an approval. `steps` are what a person does elsewhere, told apart by `kind`:
`run`, a command the operator runs on their own machine; `do`, what to do in
words. `no_help_reason` says why HQ would refuse every press it offers now.
A step is guidance, not a second executor; every mutation still names and
enters a registered capability.

MCP's `get_findings` leaves out what is reached by a web path, which an agent
cannot follow, and tells the same actions as `calls` (its `schema_version` is
`AGENT_FINDINGS_SCHEMA_VERSION`). Each is a tool call, `{label, does, tool,
arguments}`, built from what the finding holds and never read out of a URL.

| `does` | Call |
|---|---|
| `press`, a command that settles it | `execute_capability` with `name`, `target` (null where the capability takes none), `payload` and the command's `effect`, beside its `refusal`: why HQ would refuse it now, empty when it would take it, and `held`: whether the call waits for an approval |
| `read`, its subject's own page | `get_resource` of `relationships`, the subject's node id as `identifier` |
| `read`, an investigation | `get_topology` with the subject as `focus`, and the trace `action_links.INVESTIGATIONS` declares |
| `check` | the read it asks for, through `execute_capability` with its `payload`, then `get_findings` with the finding's `rule` |

A `payload` holds what HQ already knows; the agent adds an `idempotency_key`
for an effect other than `read`, and any field the capability's schema
requires. An action none of these derives is left out, as is a page elsewhere
(a connection's settings, outside documentation). `run` and `do` steps are the
same on both doors.

The `analytics` resource reports `coverage` for the requested completed-day
window. Coverage is recorded even when a healthy site had zero traffic, so
`missing_days` means HQ has not read that site-day, not that no visit occurred.
The controller discovers sites, asks HQ for bounded missing windows, and
backfills them idempotently; API and web readers do not invent their own
freshness policy.

### Compatibility policy

Version 2 is the only contract and requires durable idempotency for state
changes. HQ keeps no older shape beside the current one: a change that removes
a field, tightens accepted input or changes retry semantics moves every caller
in the same change, and the committed document shows it in review.

### Errors

Always `{"ok": false, "error": {"code", "message", "details", "retry_after"}}`,
the last two only where they apply: `retry_after` is the whole seconds until
asking again can succeed, on a refusal whose code waits (`rate_limited`,
`too_many_calls`), and the `Retry-After` header repeats it. The document
declares both only at that status. A refusal the caller gets past by a call or
a field it did not make says which in `details`. `details.next` is the call
that finds what was missing: an MCP tool and its `arguments`, which the API
serves as the route of that name. That is `describe_capabilities` for an
unknown capability, or `list_resource` for a record no identifier matched,
beside `details.identifier`, the field its kind is addressed by.
An `invalid_input` refusal of a value outside its choices names the nearest
choice beside them, a list sent to a text field is told to send its values
comma-separated, and a misnamed MCP argument is answered with the right name
(`kind` sent for `name`).
None of them repeats what was sent.
`details.closest` is the call that reads each of up to three nearest the value
asked for. For a record, it is the `get_resource` of each record near its
identifier on the first page of its kind's list read as the caller, so it never
names one the caller could not list. For a resource name HQ does not serve
(`unknown_resource`, the same refusal on both doors), it is the
`describe_resources` of each resource named near it. A type of managed record
sent as a resource's name (`cloudflare.dns_record`) is answered with
`details.next` the `records` list narrowed by that `kind`, and a type of
reading (`adguard.client`) its read from `readings`. `details.field` is the
argument to send (`Idempotency-Key` on the API, `payload.idempotency_key` over
MCP, `target`). `details.scope` is the
permission an `insufficient_scope` refusal needed: the token lacks it and its
person holds it. `details.grant_url` is the page in HQ where an operator grants
it to the token's client, and signing in again then gets the call through. The
403's `WWW-Authenticate` names the permission too, as `scope` (RFC 6750 section
3.1). A permission the person's role lacks, or one no
token can hold, stays `forbidden`. A flag that takes a permission of its own
beside its command's (deleting what a sync no longer lists) names it in its
`description` and `x-hq-takes`, and the operation's `security` lists that fuller
grant beside the one every call needs. Branch on the status; the code says which
cause. A code has one status wherever it is answered. `Code` in
`hq/platform/application/refusal_codes.py` declares each code once, with what
it means, its status, the doors that can answer it and whether it waits, and
every list of codes is derived from it. Each operation's response for a status
lists the codes it answers there as its `code` field's `const` or `enum`. A
capability's operation lists only what its declaration lets it answer:
`target_required` or `target_not_allowed` by whether it takes a target, and the
retry key's and a held change's codes only for a change. What a handler raises
on its own (`not_found`, `conflict`, `precondition`) no capability declares, so
every one lists those. Operations answering the same codes share one response,
named in words. What every endpoint answers at a status is named for the status
(`Forbidden`), and one code alone for that code (`InvalidInput`). Any other set
is named for the kind of call that answers exactly it, then the status
(`ReadForbidden`, `UntargetedChangeBadRequest`, `ResourceReadNotFound`,
`AnyCallNotFound` for a call by any name). Every refusal of a grant or a
policy, on any endpoint, is recorded once in the audit log as `Denied`.

An `invalid_input` message names every offending field and why, in one
sentence: `project.create: name is required.`, or
`example.decide: verdict must be one of applies, does_not_apply.` It gives field
paths, expected types, declared choices and each rule's declared reason
(`calendar.entry.create: starts_at must be a time of day with no offset.`),
never a value the request carried.
A field a command does not have is refused at any depth, as `extra_forbidden`
at its path (`rules[0].scope is not a known field`), and its `input_schema` is
closed at the same levels; only a part its type declares open takes any key.
A value in a JSON type its `input_schema` does not give it is refused the same
way, never read as another (`0` for `false`, `"3"` for `3`).
`details` holds the structured list the sentence was built from, under the same
rule: `type`, `loc` and `msg` for a schema error, field names and error codes
for a domain one, and no submitted value in either. A field that names a
record HQ does not have (a `type:key` reference, a connection) is refused with
its own code `not_found`, and a call whose only refusals are those is a 404
`not_found` with the same `details`. A resource's read
(`InvalidResourceInput` in `hq/platform/application/resources.py`, the one
place every door's refusal is raised) puts that list under `details.errors`,
beside `details.filters`, what the kind's list narrows by, and `details.next`,
`describe_resources` with the kind's `name`, which answers each filter's type
and choices.

A call whose service outside HQ did not answer (a public resolver, a
registry, the secrets store) is a 503 `upstream_unavailable`: the request was
sound, and asking again may succeed. Every reader of such a service raises
`UpstreamUnavailable` (`hq/platform/core/errors.py`), the one class
`refusal_of` answers so.

### An agent's limits

An agent past its call rate is refused `rate_limited`; past its calls or
listen streams at once, or past every agent's calls at once together,
`too_many_calls`; and a tool call waited on past its timeout answers
`call_timed_out` (the `SEVERINO_AGENT_*` settings in
`hq/config/settings.py`). Each door says how long to wait in the refusal's
`error.retry_after`. The machine API answers a limit with `429` and repeats
it as `Retry-After`. `/api/mcp/` answers a tool call with an error result
carrying the code, the wait repeated in its `_meta.retry_after`, and a prompt
or resource read refused for its rate carries it in the protocol error's
`data`. The door still serves `initialize` and the tool list, since a client
drops a server whose connection is refused. A refused call runs nothing. The
rate is spent before the agent is observed, so a flood writes no row past its
refusals, and those are one audit row an agent a minute, with their count.

### Safe retries

Every capability whose effect is not `read` requires a retry key from every
caller but a person's browser and the host's shell (an agent, a person's own
device, an interface added later). The API takes it in the `Idempotency-Key`
header, which the document requires on each change's own path, and refuses one
in the payload as a field the command does not have. MCP, whose tool calls carry
no headers, takes it as `idempotency_key` in the payload. Generate one opaque
key per logical operation, and keep it unchanged when retrying that operation.
A change sent without one is refused with `400 idempotency_key_required`, after
authority, so a client that may not run it is told that instead. A malformed
key is `400 invalid_idempotency_key`.

HQ stores the actor, canonical request hash and response in the same database
transaction as the domain write. A retry therefore receives the committed
response, marked `Idempotency-Replayed: true`, without running the command a
second time, even after a process restart. Reusing the key with different
input returns `409 idempotency_conflict`.

Only a call that ran keeps its answer. An error, a refusal, or a call held for
approval keeps nothing under its key. So the same key runs once the rule, the
grant or the record that stopped it has changed, and a held call resent under
it is held again, at `202`.

Records expire after 24 hours (`SEVERINO_API_IDEMPOTENCY_TTL_SECONDS`), and
expired records are pruned by the next keyed write.

Domain-level idempotency remains useful. It protects imports arriving through
web, CLI, or MCP, while this contract protects a client that did not receive
the first response.

Every interface reads and keeps the key in one place, `run_call` in
`hq/platform/application/capabilities.py`. A key belongs to its actor, so the
same key with the same request replays whether it came by the API or by MCP.
Over MCP each capability whose effect is not `read` accepts an optional
`idempotency_key` in its payload, and the `input_schema` MCP answers says so,
from the capability's effect, so no command declares it and the schema
requires it of nobody; the browser and the shell may still run a change without
one. Its shape is declared once (`IDEMPOTENCY_FIELD_SCHEMA` in
`integration_specs.py`), so the OpenAPI document's header and MCP's payload
field are one schema, `IdempotencyKey`, the shape the key is validated by. The
generic `/capabilities/{name}/` path runs reads too, so it takes the header
without requiring it.

| Caller | Its key |
|---|---|
| A command form in the browser | generated and kept hidden |
| A `read` capability | none |

## Recipe: a narrowly scoped first-party automation

This synthetic example shows the transport contract. A real extension lives
in its own repository, with its own setup guide, and its capability schema is
the source of truth for its payload.

In an automation client:

1. Produce the source records for one logical operation.
2. Sign an assertion and request a token with it, `scope=example.write`, as in
   [Using it](#using-it).
3. Read `access_token` from the result.
4. Generate a UUID and retain it as the operation's retry key.
5. POST to
   `https://hq.example.com/api/v2/capabilities/example.import/`, with
   headers `Authorization: Bearer <the value from step 3>` and
   `Idempotency-Key: <the UUID from step 4>`, `JSON` body:

   ```json
   {"payload": {"records": [{"external_id": "sample-1", "value": 42}]}}
   ```

6. Interpret the capability's typed result.

The private key sits with the automation client. That is a real exposure and
the reason it receives only `example.write`: someone who extracts it can run
that one extension capability, but cannot read unrelated records, touch a
project, or delete anything.

## Contract tooling

The host and controller descriptions pin OpenAPI 3.2.0, the version the
controller generator's parser (kin-openapi) recognizes. Move both to 3.2.1 when
it does; a patch release adds no features. No compatibility translation is
applied.

Resource filters emit individual query parameters; an unknown one is refused
`invalid_input`.

`mise run lint:openapi` installs the locked Redocly from `tools/lint` and
validates every description against the specification.

### The document

`hq/platform/api/openapi.py` derives the document from the API's routes and
the capability, resource and domain registries, so one added anywhere appears
in it with no edit. It says each described fragment once: a fragment several
declarations share is a named type alias where its meaning lives, written as
the component of that name with every use a `$ref`. A TypedDict that extends
another is the same: the base is a component of its own, and each field the
extension inherits is a `$ref` to the base's property
(`#/components/schemas/MachineRow/properties/name`), so a field is described
where it is declared. It is never `allOf` its base, since a closed base refuses
every key its extension adds. A document holding two identical described
fragments, a property or parameter that says nothing of what it is, or an
object naming none of its fields fails `fragments.said_once`, in development
and in every test that builds it, the composed suite's included, so an
extension's declarations are held too. A playbook's inputs are an operator's
data, so an input several playbooks declare in the same words is written once
by the builder (`_Builder.playbook_inputs`), two playbooks whose ids are one
name in it are refused at adoption, and a served document is never refused:
what it says wrong, or a part claiming a name another holds, is logged as
`api.document.refused` (`fragments.said_wrong`).

Each answer names the requests it leads to as OpenAPI links, derived in one
place (`_Builder.links`) from what the registries say of it: a page links to
the page after it, by its `next` as `page` with the same query; a page's first
item and a record link to that record's read and to each command on its
resource that takes it as the target, sending its `updated_at` as
`expected_updated_at` where the command changes a record that keeps one; a held
change links to its `approvals` read, and a playbook's run to its `runs`
read. A held request's read, a run's and each finding name the workflow
instance they were filed in, or are the row of, as `instance`, and link to its
`sequences` read. There, each step names as `request` the held request it
waits on or was settled by, to its asker alone, and `failed_before` and
`last_failed` count its runs that failed first and name the newest. The
`sequences` list answers what is under way or waits for someone, and
`all=true` every subject. An operation whose answer has links writes its own response beside the
answer's schema component, since a `$ref` response takes no other field.
`tests.fuzz.api_links` walks these links with Schemathesis's stateful phase.

`mise run fix:derived` rewrites the committed `hq-api.openapi.json`, and
`mise run lint` names it when it is behind.

`manage.py test tests.fuzz.api_properties` generates bounded requests through
Django's real WSGI middleware, using Schemathesis from the `fuzz` dependency
group. Each case is called with the authority its operation declares, rolls
back its database changes and blocks outbound connections. A text field that
holds a document of a shape no JSON Schema keyword states (a release report)
names it as its `format`, which the suite draws from that document's own
examples; a rule between two fields is listed under `x-hq-rules`, and a valid
case leaves those fields at their defaults.

`manage.py test tests.fuzz.api_links` runs that walk over the example homelab,
with read authority and the writes of the records that live in HQ's database,
each scenario rolled back. Besides conformance it fails a next page that
repeats a record of the page before it, a read an answer named that finds
nothing, and a write that took an `expected_updated_at` other than the one
read. `mise run test:api-properties` runs both modules, as CI's Test job and
`mise run check` do; `fast` leaves them to those. Production test discovery
does not require development dependencies.

### MCP tools

Each MCP tool's input schema and description is built from its declared
handler and the resource registry, once Django has initialized, without
building the OpenAPI document.

Each tool's `inputSchema` is generated from one Pydantic model, built from the
handler's signature. A call is validated by that same model before entering
application code, and `mise run lint` holds the written document to it. A
resource tool's `name` takes only the resources the registry serves, which are
the ones the document's paths serve. What each resource holds and each filter's
type and choices are `describe_resources`' answer. So the list carries the
kinds as the schema's enum, the names of each kind's filters in
`list_resource`'s description, and the field each is addressed by in
`get_resource`'s. It never carries the catalog itself. The filters are read
from each kind's query model (`list_filters` in
`hq/platform/application/resources.py`), so an extension's kind is described as
it declares itself. With no `name`, `describe_resources` lists every kind with
the `filters` its list narrows by, leaving out `limit` and `page`, which page
it, and whether the caller is `permitted` without the permissions it names. With
one, as `/api/v2/resources/?name=` does, it answers that kind with its
`required_capabilities`, its list's `query_schema`, the filters alone, and `all_fields`, every top-level
field its items and its one record hold, the names a field mask takes, read
from the paths the mask is checked against. Beside it is `paging`, the schema of
the `limit` and `page` the list takes. Those are `list_resource`'s own
arguments, which it refuses inside `filters`, and the machine API's query
parameters beside the filters. A filter that takes only some values (a status,
a dimension, a resource kind, a notification's source) declares them as a
`Literal` read from where they are declared, a model's choices or a registry.
The schema then lists them as its enum. `paging`'s `limit` declares the most a
page may ask for (`MAX_PAGE_SIZE`, unless its kind declares another). A value
outside them is a refusal naming the field, through either door. `get_topology`
and `get_findings` take their read's query model (`TopologyQuery`,
`FindingsQuery`) as their argument model. It is the one `/api/v2/topology/` and
`/api/v2/findings/` read their query string by, and the document lists as their
parameters. A choice (a lens, a direction, a rule, a severity) is a `Literal`
read from where it is declared, and a bound (`depth`, `limit`) is the model's.
So both doors publish one schema and refuse one input in one sentence. What an
absent `limit` means is each door's own: the API answers every finding, and
`get_findings` the most severe few (`finding_actions.FIRST_FINDINGS`), since
each carries its evidence and every call that acts on it, its `summary`
counting every one.

Unknown arguments, mistyped values and stringified JSON objects are rejected.
Validation errors do not include rejected input values. Authorization and
thread-sensitive execution remain on the shared service path.

HQ serves these tools on the SDK's low-level server
(`hq/platform/mcp/server.py`). It lists those schemas and dispatches
to `hq/platform/mcp/binding.py`, which validates and calls the handler. Each
argument model is built from the handler's signature, or is the query model
its tool declares (`hq/platform/mcp/declarations.py`). So nothing depends on the SDK's
internals, and an upgrade is held by the registration and validation tests.

Each tool's entry carries a `title` for a person, declared beside its handler
(`hq/platform/mcp/services.py`) and listed as the tool's own `title`, which a
client shows before `annotations.title`, so the annotations carry the hints
alone. Every tool but `execute_capability` is
`readOnlyHint` and closed-world (`openWorldHint: false`), which a client may
use to call reads without asking or side by side, and a test calls each one and
holds it to writing no row. A year's summary is the capability
`report.year_summary.export`, which records the export in the audit log and
names only the documentation its caller may read, including the document IDs
linked from content; the Reports page's download runs it too. `execute_capability` runs any
capability, so it states the spec's worst case for a write (`destructiveHint`
and `openWorldHint`). It also states `idempotentHint`, because every call that
changes anything carries a retry key. A call without `idempotency_key` in its
payload is refused with `idempotency_key_required`, after authority, by the
same rule the API applies to its header ([Safe retries](#safe-retries)). A
repeat with the same key returns the first answer. A client may then repeat a
call the connection lost.

Every tool lists an `outputSchema`: an object, `anyOf` the tool's success and
the refusal envelope (`ok: false`, `error.code`, `error.message`). The spec has
every structured result meet the schema, with no exception for `isError`, and
HQ's refusals carry `structuredContent`, so the success shape alone would be
broken by every refusal. The success is the handler's return annotation, the
TypedDict the application returns (`hq/platform/mcp/services.py`). The API
document's `data` for the same read is that type too, so the two doors describe
one answer. The exceptions are the shapes that are MCP's own: `get_findings`
(`finding_actions.AgentFindings`) and `describe_capabilities`
(`capability_answer`). `describe_capabilities` answers in two levels, as an API
catalog is read. With no `name` and no `resource`, it is an index of each
capability's name, label, effect and resource, without its summary or schema,
and `refused` on one the caller lacks a permission for. Narrowed, it is each entry in full, as `/api/v2/capabilities/`
answers it. The definitions the entries' `input_schema`s share are held once in
the answer's root `$defs`, which each `#/$defs/<name>` there points to. The API
answers every entry in full with each schema whole, since its readers index one
entry's schema alone and its document and recorded examples hold that shape.
The `dashboard` resource answers what needs doing: a page of Notifications,
most urgent first, with `total` counting it whole, beside the figures and the
cards. For each other list the page shows (the recent activity, the active
projects, the draft and published content), its `lists` names the resource and
filters that read it, and leaves out one the caller may not read. The
`health` resource answers each record domain's count, which only a database
that answers can give. Every domain, an extension's too,
raises items into Notifications, so `list_resource` answers `notifications`, and
`dashboard` at either door, a page of `dashboard_reads.NOTIFICATIONS_PAGE` when no
`limit` is sent, `next` reading the rest; the API's page of `notifications` is every list's default, since what an absent
`limit` means is each door's own. `ok` is the door's own: the API wraps each
answer in `Ok`, and a tool's answer is the type alone, its refusal saying `ok:
false` beside `error`. A capability's result is its runner's answer, so
`execute_capability` alone carries `ok: true`.

Each schema is a document of its own and cannot reference another tool's: its
definitions are written out where they are used, without titles or descriptions
(`shapes.answer_schema`). A tool's shape is open, since a client validates each
answer by it as it comes, and a field the answer gains must not break the
client. No type closes it, one declared with `extra="forbid"` included
(`json_schemas.AnswerSchema`). A part the application writes whole from a dataclass
(`json_schemas.Written`, a topology node, a hop's link or a finding's operator
steps) is typed whole in the API document, every field it writes required, and
left an object in the tool's shape. `json_schemas.as_written` writes it, so a
field the type leaves out (`Field(exclude=True)`) and a `computed_field` it
adds are written as the document says. The
SDK's client checks a success against the schema and never a refusal. So
`test_output_shapes.py` calls every tool both ways on the showcase's data and
checks each answer with the client's own validator. It holds each success, its
left-out fields restored to their defaults, to its handler's type through
Pydantic, so a required key an answer lacks fails. It also fails a field a
shape names that no answer holds or leaves out.

A success leaves out each field that holds its default, as protobuf's JSON
mapping does, so an answer costs an agent only what it says. A field's
default is the one its type declares, or else its empty value: null for a
field that takes null, else empty text, `false`, or an empty list or object.
A number is a figure, so a zero is said. Each such field states its `default`
in the tool's `outputSchema` and is not `required` there. The rule reads the
answer's type, a `Written` part typed whole as the API document types it, in
the one place every success is encoded (`server._answer`, through
`shapes.omitted`). A part its type leaves untyped (a record `get_resource`
reads, a capability's JSON Schema, a map's entries) is answered as it is, and
a refusal is answered whole. `execute_capability` takes an absent `payload` as
an empty one, so a call an answer carries is sent as it reads. The machine
API answers every field: it encodes its answers itself (`views._json`), its
readers (Shortcuts, scripts) index each key, and its document and recorded
examples hold each one.

tools/list names a caller only the tools it may run. Each tool declares who
that is beside its handler (`@tool(..., requires=...)`, an access from
`hq/platform/application/access.py`, in `hq/platform/mcp/services.py`), and the
binding refuses a call by the same rule, `forbidden`, before the handler runs,
so the list and the refusal never disagree. The catalogs
(`describe_capabilities`, `describe_resources`, `describe_connections`) are
listed to everyone, since each says of every entry whether the caller may
use it. `list_resource`
and `get_resource` are listed to a caller who may read some kind each serves,
and `execute_capability` to one who may run some capability. A change is held
for a person only after its caller's grant is checked, so a caller without one
has nothing to ask for. prompts/list and resources/list follow the same rule.
Each prompt and fixed view declares its access beside it (`requires` in
`hq/platform/mcp/prompts.py` and `hq/platform/mcp/resources.py`) and is listed
only to a caller it admits. `prompts/get` and `resources/read` refuse by it.
Each machine API endpoint declares its access the same way (`_endpoint(...,
requires=...)` in `hq/platform/api/views.py`) and refuses by it before its
view runs. A read behind a door asks nobody's permission again: the door's
declaration is the one place its authority is written.
The Agents page lists as an operator's own device, the widest caller, so it
shows every tool.

Each list says how long it stays fresh, through the SDK's cache hints
(`CACHE_HINTS` in `hq/platform/mcp/server.py`). tools/list, prompts/list and
resources/list change with a release or the caller's grant, so a client may
keep them for ten minutes, privately, since only a caller that signed in
reaches them. A client that holds a `subscriptions/listen` stream hears sooner:
HQ sends it `notifications/tools/list_changed` when its tools change, through a
grant change at its admission or its person's role change. A client of the
2025 transport, which has no such stream, holds a session id that names the
tool list it was told at `initialize` (`hq/platform/mcp/sessions.py`): once a
release changes any tool, a request with an older id is answered 404, as the
spec answers a session the server does not know, and the client initializes
again and lists the new tools. A stream that names
resources (`resourceSubscriptions`, each an `hq://` address below, at most 16,
`WATCHES_AT_MOST` in `hq/platform/mcp/listen.py`; more is refused with
`-32602`) is sent `notifications/resources/updated` for each whose answer
moved, as soon as the change that moved it is stored. HQ reads one again, as
the caller, only when a change writes a table its last read read, and each
such read spends one of the agent's calls: past its rate, the read waits for
`retry_after` and counts as a refused call. An answer moves when what it says
moves, so a moment worded "5 minutes ago" and later "7 minutes ago" is no
change. Each is read once as the
stream opens, so one the caller may not read refuses the listen with that
read's refusal, and one it can no longer read later is dropped from its stream.
The ack honors `toolsListChanged` and those resources, since prompts and the
resource list change only with a release. `mise run watch <address>` holds
such a stream from a shell, one line per change
([Development](Development.md#watching-a-resource)). A stream opens under the
brakes a tool call is under. Its events are held back
while its agent is paused, blocked or on an unapproved device, and sent once
the brake lifts. It ends when its token expires, and counts against its agent's
open streams ([An agent's limits](#an-agents-limits)). A
client without a stream keeps its list for up to those ten minutes. What a new
grant opens appears when it lists again, and what a revoked grant opened stays
listed until then, while every use of it is refused. The list
resources/templates/list is the caller's grants and records, so it is stale at
once.

### MCP prompts and resources

The same server offers what a person reaches through an agent's client:
prompts, which Claude Code lists as `/hq:<prompt>` commands, and resources,
which it offers in its `@` menu. Both are the SDK's own prompt and resource
handlers, over HQ's registries (`hq/platform/mcp/prompts.py`,
`hq/platform/mcp/resources.py`).

| Prompt | Asks for |
|---|---|
| `notifications` | every page of `notifications` |
| `status-brief` | HQ itself (`hq`), its `health`, and the open findings at `attention` or worse, ten at most |
| `held-requests` | every change waiting for a person (`approvals`) |

A prompt is one message in the user's voice: the ask, and the tool calls that
answer it with their arguments. It reads nothing itself, so HQ's records
arrive as tool results ([Security](Security.md#outside-text)).

| Resource | Reads |
|---|---|
| `hq://notifications` | every notification, whole |
| `hq://approvals` | the held requests |
| `hq://hq` | the `hq` resource's list |
| `hq://<kind>/{identifier}`, a template per kind | one record, through `get_resource` |

A URI's host is the registry's kind, so the template list is one entry for
each kind that has a detail read and that the caller may read, an extension's
kinds included as the registry holds them. The identifier is the path,
percent-encoded as a template expands it, and parsed by the kind's own
identifier type. The resource list stays the three fixed views, so its answer
does not grow with the registry.

Each template carries its kind's summary as its description. Its identifier
completes (`completion/complete`) from the kind's own listing, read as the
caller through `list_resource`. The completion holds the values that start with
what was typed, at most 100 (the spec's cap on one completion, and the largest page a
listing serves), with `hasMore` when more match or the page was cut off. A
kind the caller may not read, or one with no listing, completes to nothing,
and a prompt, which takes no argument, has nothing to complete.

Security properties:

- Each read is the application's own (`list_resource`, `get_resource`,
  `held_answer.pending`), as the caller and under its
  authorization; nothing is read at a ceiling of its own. A caller without
  `read` is neither listed nor answered a prompt or fixed view, and a kind it
  may not read is neither listed as a template nor read.
- The brake on agents applies to `prompts/get` and `resources/read` as it does
  to a tool call. Outside a tool call no result carries a refusal, so it is a
  protocol error, with HQ's code in `data.code` (`forbidden`, `agents_paused`).
  It is `-32602` for invalid input or a record not found, `-32603` for a
  failure, whose text stays in the log, and `-32600` otherwise. The lists are
  not braked, as the tool list is not, so a paused agent keeps its connection.
- The held requests are the caller's own, or every one for a person, as
  Notifications carries them to that caller, with the request's fields and not
  its payload.

### Calls as MCP tasks

A client on a protocol version the SDK lists in `MODERN_PROTOCOL_VERSIONS`
may declare the `io.modelcontextprotocol/tasks` extension on a request
(`_meta["io.modelcontextprotocol/clientCapabilities"].extensions`). A call of
its that HQ holds is then answered with a task in place of the held answer:
`resultType: "task"`, whose `taskId` is the hold's `approval.id`. A call that
queues work (an answer carrying `operation`, such as a playbook's run) is
answered with a task whose `taskId` is that `operation.id`, while the work is
still to end. The SDK ships no tasks implementation, so HQ serves the
extension's methods over its holds and operations (`hq/platform/mcp/tasks.py`)
through the low-level server's `add_request_handler`, and advertises the
extension in its capabilities. A client that declares nothing keeps the
call's answer.

| Hold | `tasks/get` answers |
|---|---|
| Waiting for a person | `working` |
| Approved, any of its work queued or running, or a step waiting to go on: for its pull request's checks, for a person to approve its server's Caddyfile, or for HQ to try its server again | `working`, polled every 2,000 ms |
| Approved and applied, or approved with no operation to run | `completed`, `result` the call's answer, carrying the operation it names as it ended |
| Approved, and a step of its work failed, or HQ refused to queue the next | `completed`, `result` a tool error coded `operation_failed`, whose `details` is the call's answer with its work as it ended, and the step that stopped it as `stopped_at` where that is a later one |
| Approved, and a step of its work cancelled before it started or while it waited to go on | `cancelled`, with no `result` |
| Rejected | `completed`, `result` a tool error coded `operator_rejected`, with the operator's note |
| Lapsed unanswered, or overtaken by a change to what it acts on | `completed`, `result` a tool error coded `expired` or `stale` |
| Withdrawn by its asker, through `tasks/cancel` or `approval.withdraw` | `cancelled`, with no `result` |

| Queued work | `tasks/get` answers |
|---|---|
| Any of the call's work queued or running, or waiting to go on | `working`, polled every 2,000 ms |
| Succeeded | `completed`, `result` the call's answer, carrying its operation as it ended |
| Failed | `completed`, `result` a tool error coded `operation_failed`, whose `details` is that answer |
| Cancelled before it started, through `tasks/cancel` or `automation.run.cancel` | `cancelled`, with no `result` |

Every answer carries a `statusMessage`, since a client shows the last one it
was sent. A hold's is the sentence the audit log says the
hold by (`approval_review.asked`), then where it stands. Queued work's is how
Runs says the step that decides it stands (`work_runs.call_work`). While it waits, it adds the
review page's absolute address (`site.site_url`, built from the declared
site host, never from the request).

A decline, a lapse, an overtaken hold and a failed apply are tool errors, not
`failed`. The extension's specification keeps `failed` for "a JSON-RPC error
during execution" and says it "MUST NOT be used for non-JSON-RPC errors"
(tasks.extensions.modelcontextprotocol.io, specification, `Task` status). HQ
answers every other refusal as a tool error.

While a person decides, `pollIntervalMs` is 30,000, the longest interval Claude
Code honors. A person answers in minutes or hours, so a sooner poll only reads
the same hold again. `ttlMs` is the hold's own window, from its request to its
expiry. Once it is settled, the controller applies it in seconds, so the poll
is 2,000 ms, and `ttlMs` is null: HQ keeps every settled hold, so the task
never lapses while its change applies. Queued work is polled every
2,000 ms with a null `ttlMs`: HQ keeps an operation as long as the record it
acts on.

Security properties:

- The task is the hold, or the operation its call queued, read afresh at each
  `tasks/get`; no task state is kept apart from it. Its id is that record's
  random UUID. Either's task follows every step of the work its call started
  (`work_runs.call_work`), so a run held for approval is one task across the
  hold and each step after it.
- Nothing in the extension approves or rejects a hold. A hold asks for no
  input, so `tasks/update` acknowledges and changes nothing. `tasks/cancel` is
  the asker withdrawing its own hold while it waits: it runs `approval.withdraw`,
  under that command's rules and audit, and the task then reads `cancelled`,
  with no result. A run nothing has started, the task's own or the one its
  approved hold queued, is cancelled through `automation.run.cancel`, under
  that command's rules and audit. Anything else (a hold already decided, a
  run a worker started) goes on as it was, since
  cancellation is cooperative (tasks.extensions.modelcontextprotocol.io, specification,
  Cancellation); either way the answer is the empty result the specification
  requires.
- The review address carries the hold's id and nothing else; reading it
  takes a person signed in to HQ.
- A task answers only the actor and interface that asked, read from the
  hold's or the operation's own record of who asked. Every task method
  refuses any other id with the same `-32602`, so an agent cannot tell
  another's task from an id nothing holds. A call that repeats what another
  agent already asked is a request of its own, held as its own task, which
  only that agent reads.
- The task methods are under the brake as `prompts/get` is, and answer
  `-32021` to a request that did not declare the extension.
