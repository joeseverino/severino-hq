# Architecture

HQ has one application core and several delivery adapters over it: the web UI,
the `/api/v2/` machine API, MCP, the CLI and the extension SDK. Another
interface adds an adapter, never a second implementation.

This page is for anyone changing HQ's code. Read
[The boundary](#the-boundary) and
[One operation, end to end](#one-operation-end-to-end) first. Each later
section is a reference for one part. Playbooks and the worker that runs them
are in [Playbooks](Playbooks.md).

![Web, MCP, and CLI converging on one application core and the domain-specific sources of truth](diagrams/application-core.png)

<sup>Source: [`docs/diagrams/application-core.mmd`](diagrams/application-core.mmd), pre-rendered with [`diagram`](https://github.com/joeseverino/tools/tree/main/lib/diagram).</sup>

## The boundary

`hq/platform/application/` owns everything that must be identical whoever
started an operation:

| Concern | Owner |
|---|---|
| Request shape | Typed application command |
| Field and relationship validity | Application service and the Django model contract |
| Authorization | Application service |
| Idempotency and stale-write protection | Application service |
| Transaction and locking | Application service |
| Persistence | Django ORM inside that transaction |
| Actor and interface attribution | Shared audit context |
| Returned data | Canonical result object |
| HTML, MCP JSON, terminal prose | Delivery adapter only |

A view may translate a form, an MCP tool typed arguments, the `hq` CLI its
flags into the advertised JSON Schema. None decides what a valid mutation is or
writes around the service.

## One operation, end to end

![A mutation is validated, locked, written, audited, and committed once; any failure rolls the whole operation back](diagrams/operation-lifecycle.png)

<sup>Source: [`docs/diagrams/operation-lifecycle.mmd`](diagrams/operation-lifecycle.mmd), pre-rendered with [`diagram`](https://github.com/joeseverino/tools/tree/main/lib/diagram).</sup>

Every door follows this lifecycle. The adapter parses the request. The service
validates, authorizes, opens the transaction, guards against stale state,
writes, audits and returns one result. The adapter chooses only how it looks.

A view runs a command through a shared write view, never on its own
(`hq/platform/core/writes.py`, `hq/platform/core/command_views.py`,
`hq/platform/application/asks.py`):

| The page | Its view |
|---|---|
| A record's create or edit form | `CapabilityFormMixin` or `CommandFormPage` |
| Another form that posts a command | `CapabilityCommandMixin` with Django's `FormView` |
| A delete | `CapabilityDeleteMixin` |
| A button that runs one command | `CommandPress`, whose `Answer` says how it answers |
| A command's own page | `CommandView` |
| A button that asks for work done later | `AskMixin` |

What a write says is its answer's `message`, worded once by its handler. Every
door shows that.

Reads cross the same boundary. `ResourceSpec`
(`hq/platform/application/resources.py`) registers each readable domain, and
its projection lives in that domain's application service. An adapter filters
or draws the result. It never imports a model or rebuilds a shape.

A list read goes through `projection.guarded`. A relation it forgot to fetch
raises in development and under test. In production the relation is fetched
once for the whole page.

## Projections

Each page that more than one adapter shows is derived once, and every adapter
serializes it:

| Projection | Module | Also served as |
|---|---|---|
| Dashboard snapshot: each domain's cards, notifications, activity | `dashboard.py` | the `dashboard` resource |
| A managed resource's allowed actions, removal mode, machines, services, readout, certificate expiry | `resource_context.py` | the `records` detail, and the record's page |
| The tailnet page | `tailnet_context.py` | the `tailnet` resource |
| The connections page | `connections/context.py` | the `connections` resource |
| HQ's own page: release, machine and container, units, readings, problems | `hq_context/` (`release_part.py`, `work_part.py`, `sight_part.py`, composed in `__init__.py`) | the `hq` resource |
| How HQ reaches a connection: network, machine, tailnet peering | `connections/reach.py` | inside `connections` |
| Days left on anything | `expiry.py` | every page that says it |

A view adds beside its projection the parts no other adapter serves.
Infrastructure reads return public desired state, health and the record of
each operation, never a provider credential.

A projection is assembled inside `projection.projection_scope()`, which reuses
a reading while one answer is made and drops it as the scope ends. Decorate a
read whose arguments are hashable with `@projected`, and pass it the principal
when the answer depends on who asks. Use `read_once` where the key is a name
or a chosen part of the input.

### The dashboard glance

The figures in the dashboard's header are readings like any other: a machine's
CPU and memory from `machine.telemetry`, its disk from `host.filesystem`, the
weather from `nws.forecast`. The operator picks the machine with "Show on
dashboard" on its edit form, and the point in the dashboard's settings.

`GET /dashboard/glance/` only reads. A POST to the same address asks for a
fresh reading: of every panel from the refresh button, or of the due ones as
the dashboard opens (`GLANCE_EVERY` in
`hq/domains/control_plane/observations/glance.py`). The ask is stored on the
panel's row
([Rows of a panel or a record](Derived-Facts.md#rows-of-a-panel-or-a-record))
and starts a pass that reads only the dashboard's panels.

### Notifications

Each domain's finding rules (`PluginIntegration.findings`), the host's and an
extension's alike, raise `Finding`s under that domain. A rule that names no
domain raises under Infrastructure. `domain_notifications()` puts them beside
the held requests in one list, which the dashboard, `/notifications/`, the API
and MCP all read. There is no other way into Notifications. A neutral or good
finding stays out of it.

Every finding says what to do about it. Its `steps` are each one of three
kinds (`hq/platform/application/findings/steps.py`):

| Step | Holds | Who acts |
|---|---|---|
| `Press` | a command, the record it is about and its inputs | HQ, when the reader presses it |
| `ByHand` | a command line, the machine it runs on, and why HQ does not run it | the operator, at a shell |
| `Do` | what to do, in words | the operator, elsewhere |

How a finding is settled is its rule's `remedy`, one of four:

| Remedy | The finding is settled by |
|---|---|
| `Runs` | a command HQ runs on the finding's subject |
| `Plays` | the adopted playbook that lists the rule among those it `fixes` |
| `Outside` | a step on a page outside HQ, which the finding links |
| `Yours` | a judgment HQ cannot make |

The stored finding holds its presses with no reader in them. `offered_finding`
decides each one for the reader being answered, on every page and door. A
press that cannot run now is refused with the reason. A reader who may not run
it is told an operator can, and is never handed the call.

A rule is declared beside the detector that decides it, in its module's
`RULES`. `RULE_MODULES` in `hq/platform/application/findings/rules.py` lists
the host's modules. Every detector runs through `findings.rules.detected`, so
one that raises costs only its own findings, and a `check-could-not-run`
finding stands in their place. A finding about a name that serves no site is
left out unless its rule declares `unserved_names`.

A rule that reads HQ's own records runs before the derivation
(`findings.gathered`), so deriving stays pure. How an extension writes a rule
is in [Extensions](Plugins.md).

## What a request costs

### What a process loads

Every HQ process imports lazily (PEP 810). `manage.py` and the ASGI
application call `hq.config.imports.lazily()` first, so a module loads when a
name it binds is first used.

Registration is therefore never an import's side effect. HQ's lives in each
app's `ready()` and in Django's autodiscovery. A library that registers as it
loads, or reads its own namespace then, is named in `EAGER` in
`hq/config/imports.py`. `test_lazy_imports.py` boots HQ lazily and eagerly, and
fails on anything the lazy boot does not register.

A process that judges what HQ reaches by what it loaded calls
`imports.eagerly()` first.

### A page while HQ writes

SQLite has one write lock, so the cost that matters is a page's while
something else writes. `manage.py bench_contention` measures it: threads browse
every page alone, then beside the controller's report and an import job. It
reports each lock wait, what each writer writes, and the slowest pages.

```bash
DJANGO_STATIC_ROOT=/tmp/hq-static mise run manage -- bench_contention
```

Six rules keep a page from waiting on a writer:

- **The lock is taken at the first write** (`database.serialized`), never as
  the transaction opens. The transaction reads one snapshot. Where another
  writer committed after that snapshot, it never commits, and runs again
  holding the lock from the start. The controller's report is several such
  transactions: one for what it records, and one for each step derived from
  that (`sweep.record_sweep`).
- **A request stores an answer it derived only while the lock is free**
  (`database.without_waiting`). Otherwise the answer is held in memory and
  stored later.
- **Writers take the lock in the order they asked.** SQLite keeps no queue, so
  each takes a place in one beside the database
  (`hq/platform/core/sqlite/write_queue.py`).
- **Work nobody waits on writes `database.ROWS` rows at a time**, and deletes
  through `database.delete_by_rows`, so a person's write waits for one short
  transaction. What is slow to derive is derived before `serialized` opens.
- **Nothing outside the process is waited on while the lock is held**
  ([What a request waits on](#what-a-request-waits-on)).
- **A request never waits on the keeper's pass.** It derives what it does not
  find stored.

A running HQ reports the same per request. Each response's `Server-Timing`
carries its time and the longest of the answers the request `ran`, `awaited`
from another thread, or was served while `refreshing`. A request that takes
`SLOW_REQUEST_MS` (`hq/platform/core/middleware.py`) or longer logs a warning
that names them.

### Derived once per change

The topology, the service catalog, the findings and the notifications are
functions of a few tables, of who is reading, and of the clock. Each is
declared that way and computed once per change of those inputs:

```python
@derivation("infrastructure.topology", reads=ESTATE_READS, vary=estate_variant)
def _derive(principal): ...
```

`hq/platform/application/derivations.py` answers a call from the first place
that has it:

1. the projection in progress;
2. the answers waiting in memory to be stored, then the `derived` cache, where
   the answer there still stands;
3. another thread deriving the same answer, waited on;
4. the stored answer the keeper is refreshing
   ([Served while refreshed](#served-while-refreshed));
5. running the function, whose result is held.

The cache is Django's database cache in the same SQLite file, so every process
reads one copy. Its key carries a digest of the running code
(`hq/platform/application/code_identity.py`), so a deploy starts from an empty
cache. An answer derived inside a transaction commits or rolls back with it. A
read writes nothing.

**Revisions.** `core.Revision` holds one counter per table. Triggers on every
model table move it inside the writing statement, so `save()`,
`QuerySet.update()`, `bulk_create()`, a cascade and raw SQL all count. An
answer is stamped with the revision of each table in its `reads` and stands
while they are current. The revisions are read before the rows, so a stamp is
never newer than what the answer was made from.
`hq.platform.core.revisions.install` restores the triggers after each
`migrate`. A table without its triggers has no revision, and its derivations
run on every call.

**The clock.** A threshold asks `answer_clock.reached` (and through it
`expiry.days_until` and `moments.today`), which records when the answer stops
being true. The answer is a miss from that moment, with no write. An age in
words is `Fresh`: it is worded again each time the stored answer is read, and
copying one into plain text inside a derivation raises `moments.FixedWords`.
An age a template prints (`|when`) is worded per request.

**Who is reading.** `vary` returns what the answer differs by. `estate_variant`
gives the reader, the address HQ was reached on, and whether HQ is in use.
People who hold the same grants share one answer
(`derived_inputs.shared_reader`), and a credential's is its own. Pins and
dismissals are applied after the derivation.

**It fails toward deriving.** An unreadable revision, a missing trigger or a
stored value that does not load means the function runs.

**What it reads.** A table read beyond `reads` is learned, and keyed on from
then on. A derivation that calls another must declare the other's tables, or
the call raises, unless its own reads are learned. What an answer reads, and
how long it stands, passes to whatever asks it.

**Compared answers.** Some tables, such as the heartbeats, are written every
minute while what a reader says of them seldom changes. `reads` may then name
a `compared` derivation in place of its tables, and the reader is derived again
only when that answer differs. A compared answer is a frozen dataclass or tuple
of plain values. Its reader may use its tables directly only for what the
answer says. The host's are in `hq/platform/application/derived_inputs.py`.

**An extension's part** of a shared page is asked through a derivation the host
declares for it, whose tables are learned. The rules an extension keeps are in
[Extensions](Plugins.md#derived-reads).

`derivations.DERIVATIONS` lists every derivation by name. The page walk
(`test_rendered`) runs each one the host declares, and fails on one no page
asks. `derivation_testing.uncached()` bypasses the store, for a budget on what
a derivation itself costs.

**Asked again when the change lands.** One thread, the keeper
(`hq/platform/core/ahead.py`), derives again what a change made stale, so the
next visitor does not. It remembers each question a page asked. It wakes when a
commit writes the database's log, or when a remembered answer's moment comes.
It asks again whatever no longer stands, then tells the open pages which
answers changed (`core.live`).

| Of a pass | Rule |
|---|---|
| Where it runs | for the life of the web application, never inside the writing transaction |
| A write from another process | wakes it as one from this process does |
| Nothing written and nothing due | the thread sleeps, with no timer |
| Writes that land together | one pass, once none has landed for 50 ms and no later than 0.5 s after the first; it waits longer while writes keep landing during passes |
| Requests in flight | it waits for them before each question, two seconds at most |
| `ahead=` on a derivation | how many ways of asking are kept current; one nobody asked for in a day is forgotten |
| What an agent, a job or the controller asked | is not remembered, since no person waits on it |

The same thread settles the keeper's duties (`core.duties`): it rings the
controller when a pass is due (`cadence.ring_when_due`) and starts scheduled
work as it comes due (`host_work.start_scheduled`). A web that is starting
serves without waiting for either. After its first pass, the thread visits
each page of the menu once as the last operator to sign in
(`page_costs.visit_listed`), so no reader's visit is a page's first.

HQ's own page and the `hq` resource say what the last hour's passes cost, by
answer.

<a id="served-while-refreshed"></a>
**Served while refreshed.** While the keeper refreshes an answer, a request is
served the one stored, and the page draws again once the new one is in.
`hq/platform/application/derived_flight.py` allows it only where all of these
hold:

- the question is the request's own, outside a transaction and outside another
  derivation;
- the keeper has finished its first pass and remembers the question;
- the answer was stamped after the keeper started and after the reader's own
  last write, so what a person changed is there on the next page;
- no row that decides who may read what has changed since, so a revocation or
  a role change is never answered from before it. Four last-seen fields that
  grant nothing are left out (`derivations._ACCESS_STAMPS`);
- the keeper is still moving on, so a stuck one holds no page to an old answer.

Anything else derives. An answer derived from one served this way is served
too, and is never stored. A reader's own writes are marked in the web
process's memory, which is right only while HQ serves every reader from one
process.

### What a request waits on

Nothing outside the process. A page or a button answers from what HQ holds.
Work that reaches a network, starts a process or sleeps runs elsewhere:

- **A reading of the outside world is the controller's.** The web side asks
  through `cadence.ask`, which stores the ask on the reading's row and rings
  the controller once the write commits. The answer arrives with the
  controller's next report. How a reading is declared is in
  [Derived Facts](Derived-Facts.md#readings).
- **Long local work is a job** (`hq/domains/jobs/`), with its own thread,
  progress notes, a heartbeat, and one live job per kind.

The request answers at once with how the work stands, in one shape for both
(`hq/platform/application/asks.py`). The control follows the work while it is
live.

The interpreter holds the rule (`hq/platform/core/outbound.py`). Python raises
an audit event when any library opens a connection, resolves a name, starts a
process or sleeps. During a request that event raises `OutboundInRequest`, and
while the thread holds the write lock it raises `OutboundInWrite`. Both raise
in development, under test and in a release's rehearsal. Production lets the
call go and keeps it as an error.

A place a request must wait is an entry in `outbound_allowed.ALLOWED`, with its
reason and what bounds the wait. An extension that must reach out declares
[outbound work](Plugins.md#outbound-work).

`hq/platform/core/tests/test_action_budgets.py` holds each action in `ACTIONS`
(`hq/platform/core/bench_requests.py`) to its number of queries, and to
answering before the work it asked for.

### An agent's call

Each MCP request runs on a thread of its own
(`thread_of_its_own` in `hq/platform/core/outside_requests.py`), so one slow
call never holds up another agent's. The agents' limits are counted in the
serving process's memory, which is right only while the image serves from one
process (`hq/config/serve.py`).

## Search

`hq/platform/application/search.py` is the search boundary for the web, the CLI
and MCP. It takes a scope and a query, and returns a domain's own identifiers.
Every entry point requires a `Principal`. A scope the principal may not search
is left out of a search of everything.

`global_search`, behind `/search/`, ranks hits within each scope by FTS5's
`rank`, then the newest first. A scope's `SearchDefinition`, on its
`ResourceSpec`, says its identifiers, its words, and how a hit is drawn. A
query matches a record's title, its identifiers and its words. The passage
shown is cut from the words alone.

A record reaches the index one of two ways:

| Record | How it is indexed |
|---|---|
| One whose words are its own text columns | **In place** (`hq/platform/search_index/in_place.py`): the index holds no copy, and triggers file each row whatever wrote it, `bulk_create` and raw SQL included |
| Any other | **Drawn**: a `SearchDocument` row, kept by the model's signals, which `bulk_create` does not send |

The in-place indexes are checked against their declarations after each migrate
and built again where they differ. After a migration of `search_index` the
`search.reproject` job draws the drawn rows again, while search answers from
the rows as they stand. To rebuild by hand:

```bash
mise run manage --scratch -- rebuild_search_index
```

Contact submissions live in Cloudflare D1. The search page adds the matching
rows of the controller's last read, by the sender's name.

`ListPageMixin` (`hq/platform/application/list_pages.py`) draws a table page
from its resource's list read, which holds the search, filters, sorts and
paging. The page works as plain links and forms, and the script only enhances
them.

## Emit once, derive everywhere

![One typed command declaration deriving JSON Schema, validation, MCP and CLI surfaces, and parity tests](diagrams/emit-once-capabilities.png)

<sup>Source: [`docs/diagrams/emit-once-capabilities.mmd`](diagrams/emit-once-capabilities.mmd), pre-rendered with [`diagram`](https://github.com/joeseverino/tools/tree/main/lib/diagram).</sup>

Three registries declare everything an adapter offers. What an extension
declares in each, and the fields it sets, is in [Extensions](Plugins.md#contract-boundary).

**Capabilities.** The registry binds each typed command to one operation name,
effect, required permissions and handler. From it:

| Surface | What it derives |
|---|---|
| `describe_capabilities` | each command's JSON Schema |
| `execute_capability` | the check of a JSON object, and one success or error envelope |
| The API and the MCP endpoint | the same catalog and executor |
| Search | an authorized form for every capability, with no view of its own |
| Tests | their contract assertions |

The executor runs only registered operations, each through the typed principal,
the capability check and the application transaction.

**Resources.** A `ResourceSpec` says whether a resource is searchable, listable
or addressable, binds its capabilities, and gives its query a strict Pydantic
schema. The API, MCP and the search index read the same specs.

**Connections.** A `ConnectionSpec` says which family exists, what it can do,
who may see it, and how to read the instances HQ holds. An instance has no
secret field, and its links are local or HTTP(S). What each part of the
contract means is in [Extensions](Plugins.md).

A permission is something proven. An ability says how its authority is proven,
and an instance reports what was observed. HQ fails closed on a permission it
has not seen proven. How a connection stands is one function,
`connections.lifecycle.connection_standing`, or
`connections.catalog.instance_standing` for an extension's instance. A
connection no probe reads stands as HQ's last use of it proves.

**One graph.** At composition HQ compiles the specs into one frozen
`IntegrationGraph`, indexed by name. The compiler holds the contract, each
name's uniqueness and every edge between specs, and reports every violation in
one pass. The graph lives as long as the process, since the installed set is
fixed at boot.

Search is a projection of that graph:

| Edge | Declared by |
|---|---|
| A page | the navigation (`Offering.menu`), and `ResourceSpec.web_route` for one it leaves out |
| The words a page is found by, beside its name | each `ResourceSpec` it shows |
| An operation to its domain | `CapabilitySpec.subject_resource` |
| An ability to the command it runs, shown as the command's "via" | `ConnectionAbility.capability` |

That ability is the only authored edge from a connection to a command. A
capability keeps no list back.

A command's form is derived from its JSON Schema, and its choices come from
HQ's own records, so opening one never calls a provider. An infrastructure or
destructive effect asks for confirmation.

**Topology.** The Topology page draws the same declarations and readings as one
graph of nodes and edges, which the web, API and MCP share. It stores no
snapshot, and its actions are registered capabilities. How readings become
edges is in [Derived Facts](Derived-Facts.md#topology).

**Retries.** How every write is made safe to retry, in every interface, is in
[API](API.md#safe-retries).

## Source of truth

Each domain has its own source of truth, and HQ's database holds only what
nothing else is the authority for.

| Domain | Source of truth | What HQ stores |
|---|---|---|
| Authored documentation | Obsidian vault | Validated metadata, relationships and vault pointers |
| Projects, assets, expenses, workflow state | HQ database | The authoritative records |
| Credentials and tokens | 1Password | Nothing secret, with one exception below |
| Which connections exist, what they permit and reach | The owning provider, or 1Password and the controller | A typed, timestamped `ConnectionInstance`, never the credential |
| Mutation behavior | `hq/platform/application/` | The one executable business contract |
| Interface presentation | Web, MCP, the `hq` CLI | No business state |
| Which machines exist, and what reaches them | Sweeps, plus a declaration for what nothing sweeps | Derived first; declared only where nothing can observe |
| Desired infrastructure state | HQ database | The only copy |
| What a provider actually holds | The provider | A timestamped cache, never reconciled from |
| Provider authored and resolved contracts | Provider definition registry | No parallel resolver schema |
| Controller actions and automation | Validated controller capability document | Queued operations and observations |

The exception is a secret a person hands HQ, such as a calendar feed's address,
sealed to the controller ([Secrets](Secrets.md#sealing-to-the-controller))
and opened only there. The vault emits
a validated manifest; HQ never walks the vault or stores Markdown bodies.

## Record use cases

Projects, assets, content, expenses and documentation are record domains. Each
declares its model, command and save function once, as `records` on its
`DomainDescriptor` ([New Domain](New-Domain.md)), and every door calls that
save function. A save validates through the model, runs in one transaction,
locks the row on update, and refuses a stale `expected_updated_at`.

What each adds of its own:

| Use case | Owner | Its own rule |
|---|---|---|
| Projects, assets, content | `projects.save_project`, `assets.save_asset`, `content.save_content` | references resolve before writing, and one that is missing refuses the save |
| Expenses | `expenses.save_expense` | money is a string in every result |
| Documentation | `docs_index.save_documentation` | an agent's result leaves out a restricted record's pointers |
| Receipts | `receipts.upload_receipt`, `receipt.update` | a file enters only through a signed-in web upload; the command changes metadata and links, and never returns a file or its path |
| Deletes | `deletion.delete_record` | the exact target is confirmed, and a receipt's file is removed only after commit |

`hq/platform/application/sensitivity.py` is the one place that says who may
read a sensitive or restricted document.

**Documentation sync.** `hq sync` sends the vault's manifest as one
`documentation.sync` call, applied in one transaction and safe to repeat. It
holds at most `MAX_MANIFEST_ITEMS` records and never a document's text. It
removes records only with both `prune_orphans=true` and `confirm_prune=true`.

## Security inside the core

A typed `Principal` carries its capabilities into the service, which
authorizes, and `capability_policy.decide` allows, holds or denies a command
before it runs. Every success and every refusal leaves an attributed audit
event. The whole design is in [Security](Security.md).

## Adding a capability

1. Define the typed command and result in `hq/platform/application/`; a plain
   record domain declares `records` instead ([New Domain](New-Domain.md)).
2. Implement validation, authorization, locking, persistence and audit there.
   It refuses by raising a host refusal from `record_errors.py` (`not_found`,
   `conflict`, `precondition`, `invalid_input`), which
   carries the one typed value of a refusal, `Refused`: its code, its words,
   what gets past it and how long to wait. The runner answers that value, and
   each door turns it into its own answer once. The words are a `Sentence`,
   which mypy holds to what HQ wrote (`tools/lint/mypy_sentence.py`), never a
   request's or a dependency's text. Any other exception's text stays inside
   HQ.
3. Register it: its module's `capabilities` function returns its
   `CapabilitySpec`, and its domain's entry in `HOST_DOMAINS`
   (`hq/platform/application/host_sections.py`) names that function. The web
   form, API, MCP and CLI derive from the registry; add an adapter only where
   one needs translating.
4. Where it declares what its record must meet, show it at work in
   `hq/platform/application/tests/command_examples.py`, which
   `test_command_needs` walks. Prove what is its own beyond that
   ([Tests](../AGENTS.md#tests)).
5. Regenerate the API document (`manage.py api_openapi`).

Business logic in a view, an MCP registration function or a management command
is an architecture regression.

## Infrastructure control plane

![Infrastructure control plane](diagrams/infrastructure-control-plane.png)

<sup>Source: [`docs/diagrams/infrastructure-control-plane.mmd`](diagrams/infrastructure-control-plane.mmd), pre-rendered with [`diagram`](https://github.com/joeseverino/tools/tree/main/lib/diagram).</sup>

**HQ owns the topology.** A machine is derived from what a credential reaches
and what a sweep found, and declared only where nothing can observe it (a
printer, an offline CA). A certificate states its names and the targets it
installs on. How a target takes a certificate is stated once on the target,
because that is a property of the place.

Desired state therefore spans two resources. Saving a target recomputes the
desired state of everything installed there, and advances the generation of
whatever resolved differently. Otherwise a certificate would report itself in
sync against a world that moved.

HQ stores typed intent, resource generations, public observations and audited
operation requests, and no provider credential. Each provider definition owns
its authored schema, reference resolver and resolved runtime schema, and the
web, MCP, scheduler and controller consume the same resolved output.

### Providers

A provider is one module in `hq/domains/control_plane/provider_adapters/`: its
spec models, its kinds and their declarations (`ProviderSpec`, whose fields
`hq/domains/control_plane/provider_spec.py` explains one by one). A declaration
also says how its kind takes part in the pages above it: which facet of a
service it supplies, how to read hostnames from a spec, and how to rebuild a
spec from the record a sweep reads. The service view, the forms and adoption
are written once and name no provider.

![Provider registry: one declaration derives the schema, validation, controller contract, forms, service view, and adoption](diagrams/provider-registry.png)

<sup>Source: [`docs/diagrams/provider-registry.mmd`](diagrams/provider-registry.mmd), pre-rendered with [`diagram`](https://github.com/joeseverino/tools/tree/main/lib/diagram).</sup>

Beside its kinds, a provider module brings:

| Declaration | What it says |
|---|---|
| `CONNECTIONS` | the connection its credential arrives through, a `ConnectionKind` for each; what it holds only for an optional menu group is under that group in its `sections`, and is not read while the group is off |
| `OBSERVATIONS` | its readings, a module in `hq/domains/control_plane/observations/` ([Derived Facts](Derived-Facts.md#readings)) |
| `WORKS_WITH` | in a few words, what HQ reads and changes there; README's table is written from it |
| `INBOUND` | the events it sends HQ ([Inbound events](#inbound-events)) |

Adding a provider is writing its modules and adding one name to `ADMITTED`
(`hq/domains/control_plane/provider_adapters/__init__.py`), and
`test_admission.py` holds that to be enough. Removing one is deleting both: the
next sweep forgets every declaration of a kind no admitted provider declares
(`inventory.retire_departed`).

**One record, one declaration.** Which provider record a declaration stands for
is its kind's `identity`. It is declared apart from the hostnames, because one
name can carry several records. A unique rule refuses a second declaration of
one record, and `inventory.hold_apart` names the one that already manages it.
Where a change at the provider makes two declarations one record, the sweep
stops tracking the younger.

**A reference is a derived link.** A declaration names another thing in its
`spec`, such as a DNS record's domain or its connection. The database derives
each into a column of the same name (`ManagedResource.zone`,
`ManagedResource.connection_ref`), which cannot differ from the spec. A name
that matches nothing is allowed, since HQ may only read the thing it names. The
`names-nothing` finding reports it.

**One address-to-machine resolver**, `hq/platform/application/locate.py`, joins
a proxy to the machine it forwards to, a credential to the machine it opens and
a service to where it runs. It joins on addresses, readings and connection
endpoints, never on a label. Names and addresses are separate, since a machine
may be named like another's address. `hq.platform.core.network.split_host_port`
is the one parser of an endpoint, IPv6 included.

Three verbs exist beyond reconciliation:

| Verb | What it does | Why |
|---|---|---|
| **Delete** | removes the record at the provider, and only then lets HQ forget its declaration | dropping the row alone would abandon the record |
| **Rename** | works where the provider keeps an id of its own, which the contract carries as last seen | without one another name is another record, so the kind holds that field fixed (`fixed_fields`), and an edit that would change its identity another way (an internal name's IPv4 answer made IPv6) is refused the same |
| **Adopt** | writes a record the provider holds into a new declaration with its live settings | the first reconciliation after adopting changes nothing |

A **service** (one hostname and everything that must be true for it to answer)
and a **domain** (one zone and everything published in it) are derived from the
declarations and the last sweep. There is no Service or Zone model, so the two
cannot disagree. A domain page states a zone's settings and calls none of them
drift, because HQ declares no policy for them.

**GitHub's hourly allowance is shared** with the deploy pipeline and the
dependency update run, so the controller spends little of it:

- each sweep asks one GraphQL query which repositories changed
  (`controller/providers/github_probe.go`), and reads in full only those, or
  one that is due;
- a fuse caps what one sweep spends, and stops every read when the installation
  runs low (`controller/providers/github_limit.go`). A repository it stopped
  keeps its last reading and is read first in the next round;
- a read refused for an allowance says when the limit lifts, and an operation
  it refuses is queued again.

Each sweep reports what it spent as the `github.allowance` reading, and HQ
derives what everything else spent between two sweeps of the same hour
(`observations.github.with_others_spent`). What a large one means is in
[Security](Security.md#a-leaked-github-app-credential).

### Inbound events

A provider tells HQ something changed through the events Worker (`worker/`),
never by dialing HQ. The provider's `INBOUND` declaration (`InboundSpec`) is
the one source of each route: its path, how the Worker verifies it, and the
readings each event makes due. `manage.py inbound_worker` writes from it what
the Worker runs from.

An event whose signed body already says what a page shows declares an
`EventFact` (`hq/domains/control_plane/inbound_spec.py`). The Worker forwards
the values the fact names, never the body. HQ lays them over the reading they
belong to until the next read of that subject.

The same Worker runs on Cloudflare for senders on the internet, and in workerd
on HQ's host for senders beside HQ. Each serves only its own senders' routes,
and `inbound.apply_events` is the one door both report through. What each may
reach, and why, is in [Security](Security.md#the-inbound-events-worker).

### The controller

The controller is the Go program that holds the providers' credentials
(`controller/`). It claims operations from HQ, reads and changes the outside
world, and reports public status. Its half of each provider is in
`controller/providers/`, registered by `providers.New`.

**A claim is a lease.**

| Rule | Held by |
|---|---|
| Untried work is claimed first, then the oldest | `claims.QUEUE_ORDER` |
| One operation at most is active per resource and action, except a `run` or a `publish`, which queue for their turn | a constraint on `OperationRequest` |
| A claim names the `kind:action` pairs its claimant can do, and is offered only those | `claims` |
| A claim retried under the same `attempt` name is answered the same operation | `claims` |
| Long work keeps its lease with `renew`, which only the claimant may call | `LEASE_SECONDS` in `hq/platform/core/lapses.py` |
| Work whose lease lapsed is queued again, and is tried `claims.TRIES` times at most | `claims.release_lapsed` |
| A stop or a restart is never repeated: the second would undo what a person did since | `claims` |
| A refused report ends its work with the refusal | `claims.refuse_report` |
| Every operation ends in one place, which writes the audit row and closes its workflow | `resource_operations.end` |

A playbook run has a rule of its own for a lapsed lease
([Playbooks](Playbooks.md#running)). A worker HQ does not answer goes on with
its work and sends its report until HQ does, so a restart of HQ stops nothing.

**A pass.** `hq-host controller` starts a disposable container from the image
HQ runs ([Units](Deployment.md#units)). It drops every capability, with a
read-only root and capped memory and processes
(`controller/host/container.go`). Credentials are copied into that container
alone, never into HQ's database or environment
([Secrets](Secrets.md#where-each-secret-lives)). An applying pass schedules
what is due, then claims. A probe pass, the one with no flag, asks each
connection whether it answers and claims nothing. Each pass logs one line,
`event=host.controller.pass`, with why it ran and what each phase took.

**The bridge** is how the controller reaches HQ: HTTP on a Unix socket the web
process serves (`hq/domains/control_plane/bridge_application.py`).

- **The socket is the authorization.** Its directory admits only the web
  account, each side asks the kernel who the other is, and it serves no web
  route.
- **Each socket has its own lane** (`bridge_actions.Lane`). The controller's
  socket and the automation worker's refuse each other's work. The socket a
  call arrives on decides, never what the call says.
- **No credential or key crosses it.** Every secret in a payload is struck
  before an action reads it ([Security](Security.md)).
- **It is bounded.** A message over the contract's size is refused, and each
  call has a deadline.
- **A refusal is kept** until the next accepted call of that action
  (`hq/platform/application/refused_reports.py`), and `report-refused` says so.
- **With no bridge there is no pass.** While the web restarts, the pass fails
  with that reason and the next one runs.

**The contract is generated.** Each fact in it is declared once in Python:

| Part | Declared in |
|---|---|
| The paths, one `Action` each | `hq/domains/control_plane/bridge_actions.py` |
| The messages | the domain module that owns each type |
| Kinds, records, specs, action names and shared values | `hq/domains/control_plane/bridge_registry.py`, from the registry |

`manage.py bridge_contract` writes the OpenAPI document, and `go generate`
writes the controller's types from it. HQ validates each payload with the
action's own type. The controller refuses a member the contract does not name,
and a renamed kind fails its build.

**A connection is a typed value.** The shapes a credential arrives in are
declared in `hq/domains/control_plane/connection_shapes.py`, and a
`ConnectionKind` names its shape. The same command writes the renderer's
registry and the schema the Go types are generated from. A provider is handed
its own connection (`runtime.Connections.For`), so it cannot read another's
settings.

**No secret reaches a log or a report.** Each settings type redacts its secret
settings when printed. Each binary also learns every secret value as it enters
the process, and strikes it from its logs and from what it sends HQ
(`controller/internal/mask`).

**Calling a vendor.** Requests and answers use types generated from each
vendor's API description (`controller/api/vendor/`). An answer other than a
success is worded in one place (`ProviderError.Of`). A read the service failed
is asked once more (`controller/runtime/repeat.go`), and a query sent as a POST
carries `runtime.OnlyReads` to be one of those reads.

**What applies on its own.** The scheduler queues a reconcile where a
declaration changed or its last reading differs. Two kinds have rules of their
own:

- **The tailnet policy** always waits for a person, or is that person's own
  act in the browser. It is written over the version it read (`If-Match`), and
  Tailscale runs the document's own tests on the write.
- **Public DNS** acts only where the deployment allows it. A declaration is
  still taken while its every action is locked, since it records what HQ is
  responsible for.

**Certificates.** HQ issues from an ACME authority over DNS-01, then renews and
deploys what it issued. An operator may instead hand HQ one signed by an
offline CA, whose key never leaves that machine.

- A certificate is due when its authority says so (ACME Renewal Information),
  else by its remaining life (`controller/providers/tls_renewal.go`).
- Each order uses a fresh key. The certificate is checked against its names
  and key before it replaces the saved pair, in one rename.
- The challenge records are removed once the order ends, whether or not it
  succeeded. The Cloudflare token is never written to disk.
- HQ asks each target which pair it holds, and gives the certificate where it
  is missing. A target that does not come to serve it is put back to the pair
  it held and named in the certificate's status, and the others keep it. A
  cPanel account gives no key back, so it may keep the new one.
- A deploy fails only where no target has the certificate.

**The contact form's inbox** lives in Cloudflare D1, which only the controller
reaches. It takes the `cloudflare.contact_submission` reading and applies the
reviews and deletions in the `cloudflare.contact_inbox` declaration. Both are
`withheld`: every generic surface counts or names them, and none shows what
they hold.

### A container its unit runs

A container that a systemd unit keeps running names that unit in its
`severino-hq.unit` label. Stop, Start and Restart on it go through the unit,
which would undo a stop asked of Docker. Root's `hq-host unit --serve` answers
those requests, on a socket only the controller's container mounts, on the
machine HQ runs on. Elsewhere the verbs are disabled, with the reason. What
root checks before it acts is in `controller/host/unit/unit.go`.

### HQ's own units

Each unit HQ's release installs is a `host.unit` declaration
(`hq/domains/control_plane/provider_adapters/host.py`), taken on and forgotten
by the sweep. Its verbs are Start, Restart, Clear failure and Enable, asked of
the same socket, which takes them only for a unit the installed release ships.
No verb runs on its own. The socket refuses while a deploy holds the units.
