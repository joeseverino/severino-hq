# Architecture

HQ has one application core and several delivery adapters over it: the web UI,
the `/api/v2/` machine API, MCP, the CLI and the extension SDK. Another
interface adds an adapter, never a second implementation.

This page is for anyone changing HQ's code. Read
[The boundary](#the-boundary) and
[One operation, end to end](#one-operation-end-to-end) first: together they
are the shape of the whole. Each later section is a reference for one part,
from what a request costs to the
[infrastructure control plane](#infrastructure-control-plane), its controller
and its automation worker.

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

A browser submit, an API call, an MCP tool call and a CLI command follow the
same lifecycle. The adapter parses and steps aside. The service validates,
authorizes, opens the transaction, guards against stale state, writes, audits
and returns one result. The adapter only chooses how it looks.

A view runs a command one way: it is a shared write view
(`hq/platform/core/writes.py`, `command_views.py`, `asks.py`). A page that
posts its form is `CapabilityCommandMixin` with Django's `FormView`, a record's
create or edit page `CapabilityFormMixin` or `CommandFormPage`, a delete
`CapabilityDeleteMixin`, a button that runs one command `CommandPress`, which
answers back where it was pressed, quietly, in place for a script, or with the
file the command hands over (`Answer`), and a command's own page `CommandView`.
An ask answered at once is `AskMixin`. Each runs `execute_capability` through
`run_posted` (`hq/platform/application/web_writes.py`), which only those
modules call, and `test_architecture_pages` refuses a routed view that takes
a post without one of them among its bases. `test_view_writes` follows every
call made from the module of each view the URL configuration routes, and of
its bases. An audit row, a refusal or an agent's identity observation is not
a domain write. What a write that ran says is its answer's `message`, worded
once by its handler: the API and MCP answer carry it, the audit log keeps it
for a write with no row of its own, and the write view puts it on the next
page's messages.

A job whose process stopped and an approval nobody answered in time are
computed by the read that shows them, and marked by the keeper as their moment
comes (`host_work.start_scheduled`).

Reads cross the same boundary. `hq.platform.application.resources.ResourceSpec`
is the registry of readable domains. Query projections live in their
application services. Adapters filter or render those results; they do not
import models or rebuild result shapes. An import contract (`lint:imports`)
keeps the MCP service adapter off every model.

Projections declare their `select_related()` plans and read through
`projection.guarded`. Under `DEBUG` and in tests, Django's `FETCH_RAISE` mode
makes an omitted relationship fail at the projection. In production,
`FETCH_PEERS` fetches it once for the whole page instead of once per row.

## Projections

Each page that more than one adapter shows is derived once and serialized by
every adapter:

| Projection | Module | Also served as |
|---|---|---|
| Dashboard snapshot: each domain's cards, notifications, activity | `dashboard.py` | the `dashboard` resource |
| A managed resource's allowed actions, removal mode, machines, services, readout, certificate expiry | `resource_context.py` | the `records` detail, and the record's page |
| The tailnet page | `tailnet_context.py` | the `tailnet` resource |
| The connections page | `connections/context.py` | the `connections` resource |
| HQ's own page: release, machine and container, units, readings, problems | `hq_context/` (`release_part.py`, `work_part.py`, `sight_part.py`, composed in `__init__.py`) | the `hq` resource |
| How HQ reaches a connection: network, machine, tailnet peering | `connections/reach.py` | inside `connections` |
| Days left on anything | `expiry.py` | every page that says it |

A view renders its projection and composes beside it the parts no other
adapter serves: the dashboard adds the domains' highlights, the setup steps
left, the glance, the controller's standing, the inbox, its reader's calendar
and how this browser reaches HQ. So what a page costs is held on its whole
response ([A page while HQ writes](#a-page-while-hq-writes)). Infrastructure
reads return public desired state, health and operation evidence, never
provider credentials.

### The dashboard glance

The page-head glance is a projection, never an owner. A machine's CPU and
memory are its record of the `machine.telemetry` reading, and its disk is the
root filesystem of the `host.filesystem` one, so the machine page, the resource
API and the dashboard say the same words of the same records. The operator picks the machine with "Show on dashboard" on its edit form;
the choice lives in `DashboardConfiguration`. Weather is the configured point's
record of the `nws.forecast` reading, the point edited in the dashboard's
Settings popover. Every value HQ reads from outside is an observation kind's,
stored in the inventory; one kept per subject (a machine, a point, an address)
is written a subject at a time by `inventory.keep`
(`hq/domains/control_plane/observations/glance.py`).

`GET /dashboard/glance/` only reads. A refresh is a CSRF-protected POST to the
same address:

| Who asks | For what |
|---|---|
| The refresh button | every panel |
| The dashboard, opening on a reading that is due again (`observations.glance.GLANCE_EVERY`), or on an ask that went unanswered | the due panels only (`scope=stale`) |

Either way the ask is stored on the panel's own row
([Rows of a panel or a record](Derived-Facts.md#rows-of-a-panel-or-a-record)),
which holds no credential, and the glance doorbell rings. That starts a glance pass, the only reader of a dashboard
panel ([Units](Deployment.md#units)), and the controller derives target and
connection from the machine graph. The browser follows that one request for a
bounded interval and keeps no page-lifetime polling loop.

A machine is measured through the Portainer environment that is it, and its
figures are labeled as container and Docker scope, not machine utilization. An
SSH connection is to a receiver, which answers its own operations and measures
nothing, so one beside it changes no reading.

Machine and weather readings show their observation time in their panel; the
glance itself says nothing of it while it is current. A
glance is read only when the dashboard opens, so its age is no fault: it is
marked out of date only when an ask went unanswered for a minute
(`freshness.ANSWER_WITHIN`) or its last reading failed. That is presentation
freshness, separate from the provider's reported health, and a refresh keeps
the previous reading visible until a new one arrives.

Dashboard cards are grouped by contributing domain. Card providers run once per
projection scope and are still checked for cross-domain collisions. A
contributor with several metrics may supply a typed `DomainOverview`. The host
never infers a domain from a card ID or invents a contributor's reporting
window.

A domain holds a highlight card of its own when it has a chart to lead with or
at least three figures (`dashboard.CARD_FIGURES`). One with fewer reads its
figures in the compact strip. Below the highlights, each domain's leading chart
takes a row of its own. The calendar, recent projects and the rest share the
next row, as many to a row as fit. The machine snapshot keeps flat cards; the
grouping is presentation.

### Notifications

Every domain's finding rules (`PluginIntegration.findings`), a host
section's and an extension's alike, raise their `Finding`s under the domain,
composed with the held requests by `domain_notifications()`, and each row is built from its finding by
`findings.told`, with nothing between the two.
The dashboard preview, `/notifications/` and the machine snapshot project that
one list. Each item carries its finding's `presses`, `steps` and
`no_help_reason` beside its title, evidence, severity, count and URL. Neutral and good
findings stay out of Notifications; the contributing domain decides whether a
reading needs a decision.

The dashboard and the Notifications page share one row partial, whose steps are a
`{% steps numbered=True %}` list of `_operator_step.html`. A press keeps its
action URL, method and CSRF protection; drawing one neither runs it nor grants authority.

Every item HQ raises carries help. `Finding.steps` holds it, each step one of
three kinds told apart by `kind` (`findings.steps.Step`):

| Step | Holds | Who acts |
|---|---|---|
| `Press` (kind `press`) | an HQ capability, the record it is about and what it is given, from the finding's `fixes` and its rule's remedy, and no reader | HQ, on the reader's press |
| `ByHand` (kind `run`) | a label, a command HQ never runs, why HQ does not, the machine it runs on, notes | the operator, at a shell |
| `Do` (kind `do`) | what to do in words, the short words on its row's control, notes | the operator, elsewhere |

A `ByHand` with no command or a `Do` with no words or no short words cannot be
built, so a closed notification row with nothing to press offers its first step.
How a finding is settled is its rule's `remedy`, one of a closed set
(`findings.steps.Remedy`): `Runs`, a command HQ runs on the finding's subject;
`Plays`, the adopted playbook that lists the rule among those it `fixes`;
`Outside`, a step done on a page outside HQ, which it links as the finding's
primary; `Yours`, a judgment HQ cannot make. A finding that names a command
itself (a `Press`) is settled as `Runs`. Resolution
(`findings.derived._resolved`) gives a `Runs` or `Plays` finding its press,
refused with why where it cannot run now (held by a run, refused by its
record, no playbook adopted on that machine). What is derived and stored holds
presses; `offered_finding` asks `action_links.offer` of each for the reader
being answered, on a page, Notifications, the API and MCP alike. One who may not
run it is told an operator can, and is never handed the call.
`no_help_reason` is that refusal, while every press has one; `check` is the
link that reads it again. A group of findings keeps one press where their
rule `Plays` the same playbook on each machine, one run over all of them. An extension's finding
with no step, remedy, page, reason or held decision is refused when its source
is read (`plugins.judged_notifications`), so the source reads as unreadable. The
API's findings and MCP's `get_findings` carry the same steps, MCP writing each
press as the tool call that runs it, `held` where that call waits for a person.

Every item also says why it is as urgent as it is, in one sentence on what HQ
read and what makes that this urgent. The panel behind a card's
urgency leads with it, then lists in view what raised it (the domain, a
finding's rule, and the key), and closes on when its reading was taken and
since when, in the modal's quiet foot line
(`templates/partials/_origin_panel.html`, from `notification_table.raised_by`). A
finding's is worded once, by `notification_sources.finding_why`: its first readings, then
the bar of the level it crossed (`FindingRule.levels`, each `Level` worded from the
detector's own constants and refused at import with no bar), as in "Free on /: 400 MB of 30 GB (1.3%). Free space is under
512 MB and 3% of the disk." A why never names its rating ("urgent once",
"which needs attention") or its rule, which the badge beside it already says.

An item a threshold raises also says what clears it (`FindingRule.clears`,
or `Level.clears` where one level's differs), worded from the same constant as its
bar, for whoever reads the item through the API or MCP. A page draws one panel, and what it says is
asked of the item's own address as it opens.

A rule is declared beside the detector that decides it: each module that raises
findings (`findings.perimeter`, `findings.controller`, `docker_estate`,
`findings.dns` and the rest) exports `RULES`, built from the vocabulary in
`hq/platform/application/findings/model.py`. `findings.rules.RULES` is
derived from the closed `RULE_MODULES` tuple there; `finding_rules()` adds
each domain's own (`PluginIntegration.findings`), raised under that domain,
and `findings.derived`
keeps only the pipeline: gathering, derivation, suppression, resolution,
serialization.

Every detector runs through `findings.rules.ran`, so a rule that raises costs only
its own findings. Where a developer sees it (`SEVERINO_STRICT_PRINT`), the
error raises; served, it is logged with its traceback, which Errors keeps as
the request's server error (`display_words.refused`), and one finding of
`check-could-not-run` stands in the rule's place, under Errors. There too, a
finding about a name that serves no site HQ knows of
(`FindingEstate.unserved`: a service that only redirects or has a DNS record
alone, a domain none of whose services serves one, each with no visitor counted) is never
raised, unless its rule declares `unserved_names`, as a domain's mail and
registration rules do.

A domain, host section or extension, puts an item in "Notifications" only as a
finding of a rule raised under it (`FindingRule.domain`: a rule it declares in
`PluginIntegration.findings`, or one naming it, as `findings.repository`
does), or, under Approvals, as a held request. A rule with no domain raises
under Infrastructure. Its findings are gated by what the domain's resources
need to be read, and `notification_sources.raised(domain)` is what Notifications reads for
each. There is no second way into Notifications.
A rule that reads HQ's own records rather than the projection is
`gathered`: it runs before derivation (`findings.gathered`), only for a reader
of its section, so deriving stays pure.

Findings group downstream symptoms under a shared controller when the topology
proves one, while each exact resource and kind fact stays addressable. The
frontend renders the subject's already-authorized actions as "what HQ can do
now"; there is no second action catalog. Focus and dependency-trace links come
from one canonical topology address (`action_links.topology_url`). Contextual
command links carry a same-origin return path through Search's result
screen.

A stale-controller finding derives the registered controller-refresh
capability from its node. Running it rings the credential-free doorbell, and
the controller still pulls and decides what is due. "Refresh" is that
capability with a subject: what it names is due at once, and HQ's `sweep-due`
answer turns that into the kinds read next ([API](API.md#refresh)).

Analytics freshness has the same shape. A read site-day is a fact, HQ derives
the missing windows, and the controller backfills them without a backfill
policy of its own.

Large projections run inside
`hq.platform.application.projection.projection_scope()`. A reading is reused
while one answer is assembled and discarded when the scope exits, so no
process-cached state reaches a later request.

Use `@projected` for a read with hashable inputs. The function and its
arguments identify the answer. Pass the principal when visibility depends on
who asks. Keep `read_once` for a named seed, a result shared between different
loaders, or a key that deliberately projects an input to a stable identity.
Both read whole records even inside a field mask. In a capability's checks
and transaction, a write or rollback invalidates earlier reads, including
a rollback to a savepoint. Each retry starts with a fresh scope.

The dashboard's contact rows, unread total and upstream health come from the
controller's `cloudflare.contact_submission` reading. Pages, the header count
and search read the stored result. A review or deletion waits in the
`cloudflare.contact_inbox` declaration until the controller applies it.

## What a request costs

### What a process loads

Every HQ process imports lazily (PEP 810). `manage.py` and the ASGI
application call `hq.config.imports.lazily()` before anything else. A module
loads when a name it binds is first used, so a process holds only what its work
reached.

Registration is therefore never an import's side effect. HQ's lives in each
app's `ready()` and Django's autodiscovery (apps, URLconfs, template
libraries), which import by name and so load at once.

A library that registers as it loads, or reads its own namespace as it loads,
is named in `EAGER` there, and its imports run at once. So does every import of
another library that loads while it does, so a library an entry pulls in needs
no entry of its own. The rest of the entry's own library stays lazy.

`test_lazy_imports.py` boots HQ three ways, each eagerly and lazily: through
the ASGI application, through `manage.py`, and through `manage.py` once a test
overrides a setting. It fails on:

- any model, URL, check, receiver, lookup, template tag, capability, resource
  or navigation entry a lazy boot lacks;
- any receiver that overriding a setting connects;
- a package that binds a name one of its submodules has (loading the submodule
  rebinds it).

Some processes judge what HQ reaches by what it loaded: the image checks that
name a package or a part of Django shipped and never loaded, and the eager boot
above. Each calls `imports.eagerly()` first, so an entrypoint's `lazily()`
leaves its imports as written. Lazily, a module-level import its own run never
used would never load.

Python's `-X lazy_imports` and `PYTHON_LAZY_IMPORTS` only set the mode a
process starts in, which `lazily()` replaces. The module budgets in
`test_startup.py` measure the lazy start on purpose.

### A page

`mise run perf <page> --seed scale --base <ref>` times a page on two trees in
turn over the same data: `hq.platform.core.bench.seed`, a few years of one
operator's records. `manage.py page_costs` prints a page's queries, how many
repeat a statement already sent in the request whatever its values, its rows
and its size, with no browser. It counts an ask that derives nothing, after
another that did not; a page that never settles within `page_costs.ASKS` says
which derivation kept running and what moved it, or that nothing did, so the
release never keeps its answer. An empty database hides every cost that grows
with rows. Timings move with the machine and query counts do not, so read the
counts first.

`pages` in `hq/platform/core/bench_requests.py` reads the pages to hold from
the URL configuration. A route with arguments is asked for with the seeded
record `SAMPLES` names for it, and one with no sample fails.

### A page while HQ writes

SQLite has one write lock, so the cost that matters is a page's while
something else writes. `manage.py bench_contention` seeds the same records and
browses every page from several threads twice. First it browses alone. Then it
browses beside the two writers production has: the controller's report
(`--sweep-every` seconds), and an import job run by the runner, batches back to
back.

It times every statement. So it reports the lock waits behind each page, report
and batch against the busy timeout, what each writes, derivations, and the
slowest pages.

```bash
DJANGO_STATIC_ROOT=/tmp/hq-static mise run manage -- bench_contention
mise run manage -- bench_contention --no-ahead --seconds 10
```

Six rules keep a page from waiting on a writer:

- A capability's transaction takes the write lock at its first write, never
  as it opens (`database.serialized`), so what it reads and derives first
  holds no other writer back. The controller's report is one such
  transaction for what it records and one for each step derived from that
  (`sweep.record_sweep`), so a writer waits for a step, never the report. It reads one snapshot, so what it decides
  without writing is consistent too. Where another writer committed after that
  snapshot, what it decided may be stale: it never commits, and runs again
  holding the lock from the start (`hq/platform/core/sqlite`). An answer
  it derives before its first write is stored once it commits, never in
  it, where the store would take the lock early. A
  writer that gives up names the work that last took the lock, in the error
  the server error log keeps.
- A request stores an answer it derived only if the write lock is free
  (`database.without_waiting`). It already has the answer; the pass stores it
  once the writer commits.
- Writers take the lock in the order they asked. SQLite keeps no queue for it:
  a waiting connection retries up to 100 ms apart, and an import that begins
  its next transaction within a millisecond of the last would win every time.
  So each writer first takes a place in a queue beside the database
  (`hq/platform/core/sqlite/write_queue.py`), and a save during an import
  waits for the transaction in progress and one retry.
- Work nobody waits on writes `database.ROWS` rows in one transaction, and
  deletes through `database.delete_by_rows`, so a person's write waits for one
  short transaction. What is slow to derive is derived first and handed to
  `serialized`, since work that runs again holds the lock throughout.
- Nothing outside the process is waited on while the write lock is held: work
  asks first, then opens the transaction that stores the answer
  ([held by the interpreter](#what-a-request-waits-on)).
- A request never waits on the derive-ahead pass: it derives what it does not
  find stored, and the pass then finds it stored. While writes keep landing
  during passes, the pass waits longer for them to settle
  (`ahead.SETTLES_LONGEST`), since what it derives would be unsettled before
  anyone read it.

A running HQ reports the same per request. Every response carries
`Server-Timing: app;dur=<ms>`, and the access log line (`severino.request`,
`duration_ms`) is written from the same measurement. A request at or over
`SLOW_REQUEST_MS` (`hq/platform/core/middleware.py`) logs a warning, which
names every derivation it `ran`, `awaited` from another thread and was served
while `refreshing`.

`hq/platform/core/tests/test_page_budgets.py` pins what each page's whole
response costs against the same seed, at two sizes where a per-row read would
show: on the visit that derives, and on the next, which derives nothing and
sends no statement twice. A repeat is a statement sent again by its text
before its parameters (`page_costs.repeats`), as the release record counts it.

The first request after a change derives what it needs and stores it, about
five statements per derivation on top of the reads. One change of a record
costs five derivations in all, whichever pages ask first: Notifications, the
catalog, the relation graph, the topology and the findings.

`test_page_budgets.py` pins both: each page's queries at two sizes, and the
derivations a change costs.

What a stored page still costs is its own reads and its template: the findings
page renders 700 KB, and the forms that offer every expense as an option (new
receipt, new documentation, new content) render 4,000 `<option>` elements.
Those are changes to the page, not to a derivation.

### A part of a page

A region is found by its id in what its address answers. It asks for its part
by name (`X-Fragment`), so a view that has that `{% partialdef %}` renders it
alone instead of the page, and a part whose inputs are known by revision
answers "unchanged" with 304
(`hq.platform.application.fragments`; the contract is in
[Design](Design.md), "A read is a fragment").

### Derived once per change

The topology, the service catalog, the findings and the notifications are
functions of a few tables, of who is reading, and of the clock. They are
declared that way and computed once per change of those inputs:

```python
@derivation("infrastructure.topology", reads=ESTATE_READS, vary=estate_variant)
def _derive(principal): ...
```

`hq.platform.application.derivations` answers a call from the first place that
has it:

1. the projection in progress;
2. the answers held to be stored, then the `derived` cache, when the one there stands;
3. another thread deriving the same answer, waited on (single flight);
4. the answer stored there that the keeper is refreshing
   ([below](#served-while-refreshed));
5. running the function, whose result is held.

The cache is Django's database cache in the same SQLite file. So every process
reads one copy. What a request, a tool call or a pass derives is held in
memory, where every thread finds it, and stored in one transaction as it ends
(`derived_store.together`); a request that finds the write lock taken leaves
it held for the next to store. An answer derived inside a transaction is
stored in it, and commits or rolls back with the rows it came from. A read
writes nothing, and only the keeper's pass deletes, only what has expired
(`core.derived_cache`). A page's next visit reads its own
questions' answers in one statement (`page_seed`).

Each name and variant has one entry: its key is the derivation's name and what
`vary` returns for the arguments. The entry is stamped with the revision of
every table in `reads` (and the compared answers it is keyed on, below), and
stands while that stamp is the current one. It is also stamped with the sum of
every table's revision, which orders snapshots, since every counted write moves
it up, and with a digest of what the tables that decide who may read what say
([below](#served-while-refreshed)). The
key sits behind the cache's
`KEY_PREFIX`, the identity of the running code
(`hq.platform.application.code_identity`): a digest of the interpreter, the
installed distributions and the source of the host and every extension.

A value is pickled, so it is served only to the code that stored it. An edit a
development server reloads on, or a deploy that changes any of that code,
starts from an empty cache.

**Revisions.** `core.Revision` holds one counter per table. Insert, update and
delete triggers on every model table move it inside the writing statement. So
`save()`, `QuerySet.update()`, `bulk_create()`, a cascade and raw SQL all move
it, and a counter never commits apart from its rows. A projection reads them
before the first read it shares (`projection.table_revisions`), so an answer is
never stamped with a revision newer than what it was made from.

`hq.platform.core.revisions.install` restores the triggers after every
`migrate`, since SQLite drops them when a migration rebuilds a table. It also
creates the cache table, and deletes the triggers and revision of a table no
model owns any longer. Reading the revisions also reads which triggers exist,
in one statement. A table without its triggers has no revision, and its
derivations run on every call.

**The clock.** A threshold is asked of `answer_clock.reached` (and through it
`expiry.days_until`, `moments.today`), which records the moment the answer
stops being true. The value is stored with the earliest such moment and is a
miss from then on, so a certificate crosses its warning threshold on
time, with no write. An age `when`, `since_when`, `length` or a container's
uptime words is a `moments.Age`, and text that quotes ages (a finding's gist
and why, `last_read`, `expiry_words`) is a `moments.Reworded`, which
`labels.say` answers for a sentence whose t-string holds one: each is worded
again each time a stored answer holding it is read back, so it holds nothing.
Each is a `moments.Fresh`, which inside a derivation refuses to be copied
into plain text (an f-string, `+`, `str()`) and raises `moments.FixedWords`,
since words fixed there would be stored stale. The text helpers (`say`,
`ended`, `prose`, `capfirst`, `lower_first`, through `moments.rewords`) answer a
`Reworded` of themselves instead, and a run (`labels.Listed`) holds an age as
the value it is. A served page, where `SEVERINO_STRICT_PRINT` is off, logs the copy
and leaves that answer unstored.
Ages a template prints (`|when`) are rendered per request from the stored
timestamp.

**What else it varies by.** `estate_variant`: the reader (a projection is
narrowed to what they may see), the address and port the request reached HQ
on, and whether HQ is in use, which sets the sweep interval a finding quotes.
An answer that offers its reader nothing, as the topology and the findings do
(a press is offered as it is read), is derived for
the host's shell holding what a person holds (`derived_inputs.shared_reader`),
so every person who holds the same shares it. A credential reads only what it
asked for, so its answer is derived for it alone.
A derivation that composes every domain varies by `composed_variant`, which
adds the providers composing it. A person's pins and dismissed items are
applied after the derivation.

**It fails toward deriving.** Unreadable revisions, a missing trigger, an
unreadable cache or a value that does not load all mean the function runs.

A table a derivation reads beyond its `reads` is learned and keyed on from then
on. One derivation that calls another must declare the other's tables, or the
call raises, unless its own reads are learned. What one derivation reads and
how long it stands passes to whatever asks it, on every call. Who did an act
is read from the audit row written in the transaction that wrote its record,
so that read moves with the record's table, which the derivation declares
(`written_with`).

**A write that changes nothing it says leaves it stored.** A read set may name
a `compared` derivation in place of the tables it reads, and that answer, not
those tables, keys the reader: early cutoff, as Salsa backdates a query whose
value did not change. A heartbeat, a read asked and a look at what is open
each write every minute or so, while what a finding says of them (a worker
overdue, a run asked, when an item was first seen) changes far less often, so
the findings and everything composed from them name those three
(`derived_inputs`). GitHub tells of every run and job of every branch, and
they draw few of them, so the map is keyed on what it draws of each repository
(`infrastructure.repositories_told`), and the findings on what they draw beside that
(`infrastructure.repositories_judged`): a job no page draws derives neither, and
`test_repositories_told` holds each to saying what was told. Who a row names is read through the accounts as one
answer (`people.accounts`: each one's name and whether it may sign in), so a
sign-in, which moves when its account last signed in, leaves them stored. A
derivation keyed on a compared answer may read that answer's tables directly,
and what it reads there must be what the answer holds. A compared answer is a frozen dataclass or tuple of plain
values, refused otherwise, and passes no moment to its reader: it stands until
its own moment, and the next key read after that moment asks it again. Inside
a derivation keyed on the heartbeats' judgment a heartbeat's moment is
withheld until it is overdue (`readings.heard`). A run's renewals are kept
from the findings the same way (`derived_inputs.leased`): they are keyed on
whether each lease ran out and whether a task is under way, and which task
that is is a `work_runs.Doing`, `Fresh` words read from the lease each time a
stored answer holding them is read back.

`test_derivations` writes a row every way Django can to show the revision
moves. The page walk (`test_rendered`) begins with nothing stored and runs every
derivation the host declares, which holds each to its `reads`, to an answer
that is stored and read back equal, and to reading the clock only through a
function that holds what it reads: `reached`, `as_of` (the instant, held until
the first of some rows lapses), `today`, a `Fresh` or `Elapsed`, and
`expiry.days_until`.

**An extension's part.** What an extension contributes to a shared composition
(dashboard cards, overview, each calendar source's events) is
asked through a derivation the host declares as it meets the provider,
`extension.<plugin id>.<provider>`. It declares no reads: its tables are
learned from the statements the provider runs, in a projection of its own. It
varies by whether the reader asked for a demo and by which function answers.
A section's finding rules, a host section's or an extension's, run as the
records are gathered, through `findings.<section id>`, which learns the tables
they read the same way, apart from the host's own reads and every other
section's, and varies by the reader and the rules asked. They read their
records and the reader, never the topology: which of their findings name a
site that serves nothing is read after, so a change elsewhere composes
them as they stand.

An extension reads the clock through the same functions, from `hq_sdk.reads`
(`today`, `reached`) and `hq_sdk.ui` (`when`), so its answer is held as the
host's is. What reads Django's clock directly stands until a table it reads is
written. Whatever asks a derivation stands no
longer than it does. The rules an extension keeps are in
[Extensions](Plugins.md#derived-reads).

**Asked again when the change lands.** The controller reports what each event
and each opened page asks for, and every report moves a revision HQ's answers
read. The first request after each would otherwise derive while a person waits.

So every top-level question a page asks is remembered, with its arguments,
context and seeded projection. What an agent, a job or the controller asks is
not: no person waits on it, so it is derived as it is asked. One thread, `hq.platform.core.ahead`, sleeps
on a kernel file watch of the database's write-ahead log (inotify on Linux,
kqueue on the Mac, `core.wal_watch`). In WAL mode every commit writes that
log, from any connection in this process or another, so the watch needs
nothing from the writer; it is the wake alone. Woken, the thread takes the
write lock and lets it go, which waits out the writer: the log's last write
comes before its commit is visible. It then reads SQLite's
`PRAGMA data_version`, which moves when any other connection commits, and
the revisions' sum, which moves with its own duties' writes too. Once either
moves, the thread reads the table revisions and finds the
tables written since its last pass. `derive_ahead` looks at the remembered
questions that read one, reads what keys their answers once for them all, and
asks again, in a projection of its own, whatever no longer stands. Only then does it tell the pages open on HQ which read sets
changed (`core.live`), so a page asking again finds its answer stored. The same
thread wakes when the earliest remembered answer's moment comes.

HQ's own page and the `hq` resource say what the passes of the last hour cost:
how many ran, their CPU, and the answers they derived, costliest first (the
page draws five), each with how often it was derived and how often it came out
unchanged. The thread counts
them in memory (`application.passes`), so they start again with the process.

The same wake settles each of the keeper's duties, work that is no derived
answer (`core.duties`), before it derives anything, and settles one asked
meanwhile between two questions, so a ring never waits on deriving. It takes
them up once its process answers for HQ, so no pass is rung for before the
bridge it asks is there. Whether a controller pass is due is one
(`cadence.ring_when_due`): asked when a write to queued work, a managed record
or a reading's next moment commits, when the moment the last ask named comes
(`cadence.next_due`), and when a capability's write asks for it
(`cadence.ask_soon`), so the request that wrote pays for none of it. Where no
keeper runs (a management command, a test) the caller asks itself. The work
whose cadence (`every=`) has come round, the host's and the extensions', is
another (`host_work.start_scheduled`): each piece starts on a job of its own
once that long has passed since it last succeeded, or an hour after an attempt
that failed since (`runner.due_at`), and a job whose process stopped or an
approval nobody answered in time is marked as its moment comes. The registry
refresh starts when one of its subjects' stored rows is due
([Readings HQ takes itself](Derived-Facts.md#readings-hq-takes-itself)). It is
settled when a job, an approval or such a row is written and at the earliest of
those moments, so no timer asks for it. The last is what a boot leaves to derive and to read
(`host_work.LEFT_BY_START`), settled on the first turn: each piece of the
host's own work that says it is due then (`due_at_start`) starts on a job, and
one whose kind a job of the last process still holds is tried again as that
job lapses.

A web that is starting serves once the thread has read the revisions, and
waits for no duty: a deploy stops the old web first, so whatever a start waits
on is time nobody is served. A write from then on is found by a later pass.
Until the first pass ends a request derives for itself, as below.

A new process has remembered nothing. It has loaded none of the modules a page
needs and compiled none of its templates, and after a release no answer is
stored for it either, since the cache's key carries the code's identity
(`code_identity`). So once its first pass ends, the thread visits each listed
page (`page_costs.visit_listed`), wherever templates are cached. It visits as the
active operator who signed in last, through Django's test client in this
process: where HQ opens first, then the pages its header opens, then the
navigation in its order, and never the API reference, which costs the most and
is opened least. Between two pages it settles its duties. A visit gives way to
requests (`derived_flight.behind_requests`): before each statement it sends, it
waits for those in flight, unless it is deriving, which a request may be waiting
for. What the pages ask is stored and remembered like any
reader's, so the first visit a person makes finds it warm. The walk, the one
`manage.py page_costs` measures pages with in perf and a release's rehearsal, reads
through a session of its own because a page reads its session from the store
by its cookie, and with single sign-on on, `oidc.HQSessionRenewal` ends a
session that is due and holds nothing to renew with. That session is
written without `login()`, which would record a sign-in in the audit log and
move the operator's last sign-in on every start. It expires in five minutes
and is deleted when the walk ends.

<a id="served-while-refreshed"></a>
**Served while refreshed.** A request that comes while the keeper has a change
in hand is never made to derive what the keeper is deriving. When the stored
answer for its question no longer stands, the request is served it (stale while
revalidate) and the keeper's pass stores the new one, after which the pages
open on it are told (`core.live`) and draw it again. `derived_flight` decides,
and only when all of these hold:

- the question is the request's own, outside a transaction and outside another
  derivation, never one the pass asks or a key is read from;
- the keeper runs, its first pass has ended, and it remembers the question;
- the answer was stamped after the keeper started and after the reader's own
  last write, so the request after a person's own press always derives;
- no row that decides who may read what (accounts, groups, roles, linked
  sign-ins, the agents' pause, grants and devices, capability rules) says
  anything else since, so a revocation or a role change is never answered from
  before it;
- the keeper has not finished a pass past what the request read, and its pass
  is still moving on: it began a question within its longest settling wait,
  plus the longest it gives way between questions, plus the longest a thread
  waits for another's answer. A stuck keeper holds no page to an old answer.

Those rows are compared by a digest of every field but four: an account's last
sign-in, when a role was last resolved, and when an agent and its device were
last seen. A sign-in, a renewal or an agent's call writes one again while what
its row grants stays the same. No answer is derived from one. Only the role's
bears on what a reader may read, by whether a token's groups are newer than the
role HQ keeps, and that is settled as the token is let in. The digest is
kept in the process by each table's count, so a request reads again only the
tables written since, then the counts once more: where they moved meanwhile,
or in a transaction whose rows may yet roll back, the answer is derived.
Sessions are not among the rows, since each request's own is read before it
asks anything, and an ended one is answered signed out.

The pass gives way to every request in flight, until its answer is made and
never while its body streams: before each question it waits for those in
flight then, for `GIVES_WAY` (two seconds) at most, and asks beside any left.
Meanwhile a page is served the older answer, and is told once the pass ends.

A request whose stored answer qualifies takes it before it would wait on
another thread deriving the same answer, so it never waits on the keeper's
own derivation of it. An answer the request then derives from one it was
served so (Notifications from the findings, a count from the readable notifications) is
served the same way: neither stored nor handed to a thread waiting on it, so
no answer built from what no longer stands is ever kept as current. The
keeper's pass asks every question first asked while it runs as well, so the
pass that is refreshing derives and stores it.

An answer is only served to the variant it was derived for, since the variant
is its key, and every reader-narrowed derivation's `vary` carries the reader's
actor, door or capabilities. Anything else derives, as where no keeper runs (a
test, a management command).

A reader's own writes are marked by who they are and through which door
(`derivations.reader`): the sum of the revisions once their change commits, recorded
as the change's audit row is written (`audit`). A page that asks for its due
readings as it opens (`visit.refresh`) marks nobody, since no one pressed it. The
marks live in one process's memory, and that holds because HQ serves every
reader from one process, web, API and MCP alike, and a change made in a
request records its row there. A process started afresh knows nobody's writes,
so no answer stamped before its keeper's first pass is served this way.

Each response's `Server-Timing` names, beside `app`, the longest of the
derivations the request ran itself, as `ran` with its time, the answers it
waited for another thread to derive, as `awaited` with the time it waited, and
those it was served while refreshed, as `refreshing`: ten at most
(`middleware.TIMED_DERIVATIONS`), so the headers fit a reverse proxy's buffer.

| Of the pass | Rule |
|---|---|
| Where it runs | for the life of the web application (the ASGI lifespan), never inside the writing transaction |
| A rolled-back write | says nothing: its revisions never moved |
| A writer in another process (`manage.py hq_call`, the `sqlite3` shell) | heard as one in this process is || A checkpoint that truncates the log, or a last close that deletes it | the log is watched by its name in its directory, so the next commit still wakes the thread |
| Nothing written and nothing due | the thread sleeps, with no timer |
| Writes that land together | one pass, which starts once none has landed for 50 ms and no later than 0.5 s after the first |
| Writes during a pass | answered by one more |
| How often a question is derived | at most once per state of its tables, and by one thread when two want it |
| A request | never waits on the pass: it derives what it does not find stored, and the pass waits between questions while a request is deriving |
| `ahead=` on a derivation | how many ways of asking are kept current (eight by default); a way nobody asked for in a day is forgotten |
| A question asked ahead | counts as HQ being in use |

Every declared derivation is in `derivations.DERIVATIONS`, by name, and one the
host declares that no page asks fails the page walk, so a new one is a
decorator and a page that reads it.
`derivation_testing.uncached()` bypasses the store. It is for budgets on what a
derivation itself costs, and for tests that replace an input no stored answer
varies by.

**The header's count** (`/notifications/count/`) is `notifications.count`, so
asking costs the table revisions and one stored number. Its `ETag` names the
answer (the count and whose it is), not its inputs: a browser holding it gets
`304` while the count is unchanged, whatever was written in between, with every
extension installed.

### What a request waits on

Nothing outside the process. A page or a button answers from what HQ holds;
work that reaches a network, starts a process or sleeps runs where waiting
costs nobody:

- **A reading of the outside world is the controller's.** It holds the
  credentials and the egress, and reads concurrently. The web side asks
  through `hq.platform.application.cadence.ask`, the one way HQ asks a worker
  outside its process: it stores the ask on the reading's row and rings the doorbell
  once the write commits, and the capability runner rings each doorbell its
  handler asked for once (`cadence.ringing`). The reading arrives through the
  sweep's ingest. A
  reading whose provider rations calls keeps its own clock
  (`ObservationSpec.every`), and a pass reads it when its row is due.
  `github.profile` is the example (`hq/domains/control_plane/observations/github.py`); a reading's
  procedure is in [Derived Facts](Derived-Facts.md#readings).
- **Long local work is a job** (`hq/domains/jobs/`): its own thread, progress
  notes, a heartbeat, one live job per kind. A project's refresh is one.

The request that asks answers at once, in one shape for both
(`hq.platform.application.asks`): how the work stands. `partials/_ask.html`
draws the control from what is stored, and while the work is live the control
is a region its page asks for again as the live stream says what it is drawn
from changed (`partials/_ask.html` in [Shared UI](Shared-UI.md#each-parts-rules)).

The interpreter holds the rule (`hq/platform/core/outbound.py`). Python raises
an audit event whenever any library opens a connection, resolves a name,
starts a process or sleeps. While a request is served, that event raises
`OutboundInRequest`, so the call never leaves. It raises where a developer sees
it (`SEVERINO_STRICT_REQUESTS`): in development, under test, and in the walk a
release's rehearsal makes of its pages. Production answers the page, lets the
call go and keeps it as that request's error, with the calls that led to it.

The same events raise `OutboundInWrite` while the thread holds the write lock,
on a request or off it. HQ's own HTTP read (`http_read.fetch`) raises one of
its own as it begins, so a read a test answers is judged too. In production a
job's call goes and is logged once for its operation.

A place a request must wait is a named entry in `outbound_allowed.ALLOWED`
with its reason, entered with `outbound_allowed.allowed("name")`. Each entry
says why a request may wait there and what bounds the wait. A job's
own thread leaves its request with `outbound_allowed.off_request()`. A
protected contract (`lint:imports`) lets only those places and the job runner
import the module.

An extension that must reach out declares the work as
[outbound work](Plugins.md#outbound-work).

`ACTIONS` in `hq/platform/core/bench_requests.py` names each converted action
and what it is posted, inside a rolled-back transaction, with the doorbell
unrung and a job's work held.
`hq/platform/core/tests/test_action_budgets.py` pins each one's
queries at two sizes of data, and asserts it answers before the work it asked
for.

### An agent's call

Each MCP request runs its synchronous work on a thread of its own, as Django's
handler gives each web request, so one slow call never queues another agent's.
The door enters `thread_of_its_own` (`hq/platform/core/outside_requests.py`),
the one way HQ's work outside Django's request cycle gets that thread and its
connections checked before and closed after; `lint:ruff` holds that nothing
else does it. A listen stream gives its request's thread and connections back
once admitted, so an open stream holds neither; its brakes each borrow a thread
for the moment they are asked. The agent limits' counts are kept in the serving
process's memory, and the listen bus (`hq/platform/mcp/listen.py`) reaches
every stream from there. That is right only while the image serves from one
process (`hq/config/serve.py`). An agent not calling holds nothing
there. The Agents page reads each agent's open streams from those counts, and
says when it holds all of them, since its next is refused `too_many_calls`.

## Search

`hq.platform.application.search` is the search boundary for web tables, the
CLI and MCP. It takes a named scope and a query and returns stable domain
identifiers; adapters do not know how text is indexed.

Every entry point requires a `Principal`. Ordinary scopes need `READ`; the
`audit` scope needs `READ_AUDIT_LOG`, which least-privilege principals (MCP)
do not hold, so a new adapter cannot expose search without deciding whose
authority it acts under.

`global_search`, behind `/search/`, returns relevance-ranked hits per scope
with FTS5 `snippet()` extracts as `(text, is_match)` parts, so each renderer
escapes and marks up independently. Presentation metadata (group label, title
field, badge, timestamp) lives on the `SearchDefinition` its `ResourceSpec`
carries. Scopes a principal cannot search are omitted, not rendered empty.

Contact submissions live in Cloudflare D1, not the local database. The web view
adds the matching rows of the controller's last read (by submitter name) as a
group beside the registry scopes. Email and message text are searched on the
contacts page.

Ranking is stated once, in the backend: FTS5's `rank` (bm25, lower is better),
then the newest first, numbered per scope with `ROW_NUMBER()`.

`global_search` asks it about every permitted scope in one statement and keeps
each scope's first hits. It reads their `snippet()` from a second reference to
the FTS table, because an FTS5 auxiliary function is only valid in the query
that reads the table with `MATCH`. A scope with no hit costs no record fetch.

A searched list annotates each row with its position among the hits
(`_search_rank`, NULL for a non-hit). It does so through a subquery whose
ranking is materialized once, so the statement has the same few parameters
whether three rows match or five thousand.

**What the index reads.** Three columns: a record's title, its identifiers
(`SearchDefinition.identifiers`: a slug, a path, an account's digits) and its
words (`SearchDefinition.fields`). A query matches any of them, and a hit's
snippet is cut from its words alone, so an identifier is found and never shown
as the passage that matched.

A record named by its own text columns, in a table SQLite numbers itself, is
searched **in place** (`search_index.in_place`): the index holds no copy of its
text. `SearchDefinition.words` says each column as SQL reads it from the row,
and works that out from the declaration, so a new log is searched in place
unless its author writes words of their own in Python. A log whose words are
worked out from its columns (the audit log's, an event's) says them there. HQ
makes of it a view, an FTS5 table that reads the view (external content), and
triggers on the table that file each row as it is written. A row is therefore
found whatever stored it, `bulk_create` and SQL by hand included, and it and
its words commit or roll back together. A row an audit guard refuses to change
stays filed as it was, since the refusal takes the whole statement back.

These are made after each migrate, as the audit log's guard is. Each is
compared with what the database holds, and one that does not stand exactly as
declared is built again from its table in the same transaction: on a database
restored from before it, after an older release's, after a migration that made
its table anew, and when its declared words change. It reads the whole table,
so a declaration that changes the log's words costs that start a few seconds.
A schema change that takes something of a table away drops the views of that
table and their triggers first, since SQLite refuses to rename a table while a view names one that is
gone (`sqlite.base.DatabaseSchemaEditor`).

Any other record's words are Python's (a declaration's spec, a name through a
relation): `search_index.SearchDocument` holds a row **drawn** of each, kept by
the model's signals, which `bulk_create` does not send. A migration of
`search_index` leaves every drawn row to be drawn again from its record, since
a migration's own models know only the schema of their moment. No boot waits on
it: once HQ serves, the host's own `search.reproject` job draws the rows in
batches, each in a transaction of its own, as Discourse rebakes its posts, while
search answers from the rows as they stand (`search_index.services.reproject`).
It removes the rows of a record no longer drawn the same way. It is due from the
latest `search_index` migration's apply until a reprojection asked for after it
succeeds, and at any start that finds a row no signal keeps, such as an older
release's copy of the audit log (`OutboundWork.due_at_start`).

Every index scrubs a word a change takes out as the row is written (FTS5's
`secure-delete`). On a large index that is nearly all a redraw costs, so a
redraw builds the index of the drawn rows again at its end
(`SQLiteFTS5Backend.scrubbed_after`).

```bash
printf '%s' '{"tool":"list_resource","arguments":{"name":"projects","filters":{"query":"certificate automation"}}}' | mise run manage --scratch -- hq_call
mise run manage --scratch -- rebuild_search_index
```

`hq.platform.application.list_pages.ListPageMixin` draws a table page from
one page of its resource's list read, which composes indexed search with
multi-value filters, toggles, a span of time, declared sorts and paging by page number, over
a queryset, a union of several (Runs) or a list derived whole. The browser enhances that GET contract with debounced, cancelable
requests; plain links and forms remain the complete fallback.

## Emit once, derive everywhere

![One typed command declaration deriving JSON Schema, validation, MCP and CLI surfaces, and parity tests](diagrams/emit-once-capabilities.png)

<sup>Source: [`docs/diagrams/emit-once-capabilities.mmd`](diagrams/emit-once-capabilities.mmd), pre-rendered with [`diagram`](https://github.com/joeseverino/tools/tree/main/lib/diagram).</sup>

Three registries declare everything an adapter offers. What an extension
declares in each, and the fields it sets, is in [Extensions](Plugins.md#contract-boundary).

**Capabilities.** The allowlisted registry binds each typed command to one
operation name, effect, required permissions and handler. From it:

| Surface | What it derives |
|---|---|
| `describe_capabilities` | deterministic JSON Schemas |
| `execute_capability` | validates a JSON object and returns one success or error envelope |
| The API and the MCP endpoint | expose that catalog and executor |
| Search | an authorized form for every capability, extensions' included, with no capability-specific view |
| Management commands | remain an in-process break-glass adapter |
| Tests | their contract assertions, from the emitted schemas |

The executor is not generic database access. It runs only registered
operations, each through the typed principal, the capability check and the
application transaction.

**Resources.** One `ResourceSpec` says whether a resource is searchable,
listable, addressable, or any combination, binds its capabilities and supplies a
strict Pydantic query schema. The API and MCP readers run only registered
handlers, and the search index derives its definitions from the same specs.
Managed infrastructure is in that projection, so `tailscale` or `cloudflare`
finds the stored resources and the connection family that reaches them; a
keystroke in Search never calls a provider.

**Connections.** `ConnectionSpec` says which family exists, the abilities and
provider scopes it can carry, which principal may inspect it, and how to read
locally cached instances. Static discovery never calls instance providers; the
Connections workspace and machine list do, after authorization.

Instances have no secret field, and links are local or HTTP(S). URL userinfo,
query strings and fragments are rejected when controller inventory enters HQ
and when an extension's instance leaves its provider.

A permission is something proven. An ability declares how its authority is
proven, and an instance reports the credential observed. HQ derives
per-ability evidence and a per-connection lifecycle from the two. It fails
closed on a missing permission, and an ability that does not say how it is
proven cannot be made. Every page, count, finding and answer says a connection's state
through one function: `connections.lifecycle.connection_standing` for a connection a
controller reports (its probe, its age, a credential its service refused, and
whether it is still reported), `connections.catalog.instance_standing` for an
extension's instance, both composed by `connections.lifecycle.standing`. A
connection no probe reads stands as HQ's last use of it proves
(`connections.lifecycle.Use`): an authority by the newest certificate its kinds
hold (`issued_by`), an event socket by its channel's heartbeat (`hears`),
silent past that channel's cadence.

The controller's connection providers carry their credential model beside the
providers, so reach a sweep reports is never mistaken for permission. The
The credential and security checks are a query-free projection over the authorized
catalog and the current request. They do not claim to attest the router and
firewall the process cannot observe.

The gateway that owns an endpoint owns its declaration: a host domain attaches
a connection callable to its domain integration, an extension emits connections
beside its capabilities and resources through one `PluginIntegration`. A
keyless service is a connection too when it is a real external boundary; it
reports its reduced mode, and a credential upgrades the observation rather than
creating a second kind of integration.

**One graph.** At composition HQ compiles the emitted specs and standalone
search projections into one frozen `IntegrationGraph`, indexed by name. The
compiler owns contract validation, uniqueness and every cross-spec edge. It
collects every violation in one pass, so a failed composition reports the whole
repair list. A direct compiler caller gets the same guarantees as runtime
composition.

The graph is memoized for the process, since composition is fixed at boot. The
one reset of the extension composition clears both extension identity and the
graph. The test runner applies it between fixtures, and isolated composition
proofs use an explicit graph override. Reversible web routes remain a Django
startup check, because URL resolution belongs to that adapter.

Search is a projection of that graph:

| Edge | Declared by |
|---|---|
| A page | the navigation (`Offering.menu`), and `ResourceSpec.web_route` for one it leaves out |
| The words a page is found by, beside its name | each `ResourceSpec` it shows |
| An operation to its domain | `CapabilitySpec.subject_resource` |
| An ability to the command it runs, shown as the command's "via" | `ConnectionAbility.capability` |

That ability is the only authored connection-to-capability edge. Capabilities
keep no reciprocal list, and no command is invented from a credential scope.
A connection's row aims the command at the connection only when the command's
`subject_resource` is unset; a command about a resource's records opens its
form, which chooses one.

The form is derived from the JSON Schema. Unknown and repeated fields are
rejected, and targets use the registered label. Eligible choices come from the
authorized local `ResourceSpec` query, so opening a command never calls a
provider.

A zero-network preview shows the selected target and reason beside the
handler, resource, authority, effect and execution notes, then calls
`execute_capability`. Retry keys are generated and hidden. Infrastructure and
destructive effects require confirmation, and successful writes use
POST/Redirect/GET.

**Topology.** The Topology workspace is the relational projection of the same
declarations and observations: `ConnectionSpec` supplies abilities,
`ConnectionInstance` observed targets and dependencies, controller readings
their observer, `ManagedResource` the desired-state nodes. One function emits
the node-and-edge graph the web, API and MCP use, and it stores no snapshot. Its
actions point back to registered capabilities, so changing a node crosses the
usual authorization, validation, audit, transaction, policy and retry
boundaries. How readings become edges is in
[Derived Facts](Derived-Facts.md#topology).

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

Projects, assets, content, expenses and documentation are record domains: each
declares its model, command and save function once as `records` on its
`DomainDescriptor` ([New Domain](New-Domain.md)). The web form, API, MCP and
CLI all call that save function.

Every save validates through the model contract, runs in one transaction and
locks the row on update. It takes an optional `expected_updated_at` for
stale-write protection, and records the interface, actor and operation. Every
adapter answers with the one result `execute_capability` returns, so none has
a shape of its own.

| Use case | Owner | Its own rule |
|---|---|---|
| Projects | `projects.save_project` | Relationship-safe serialization |
| Assets | `assets.save_asset` | Project slugs resolve before writing; one missing slug rolls back; deductible values normalize through the model |
| Content | `content.save_content` | Project, asset, expense and documentation references resolve before writing |
| Expenses | `expenses.save_expense` | Deductible calculation; money as a string in every result |
| Documentation | `docs_index.save_documentation` | Restricted records stay manageable on the web; MCP and CLI results redact their vault, repository, URL and notes pointers |
| Receipts | `receipts.upload_receipt`, `receipt.update` | Files enter only through an authenticated web upload and the shared file policy; JSON and MCP get `receipt.update`, which changes metadata and links but never reads, uploads or returns file bytes or a storage path |
| Deletes | `deletion.delete_record`, built per domain by `records.deleter` | A `destructive` capability with an exact target confirmation, a row lock and optional `expected_updated_at`; receipt storage is cleaned only after commit; MCP needs both the write and delete switches |

MCP results omit sensitive and restricted documentation identifiers throughout.
A person reads them whole, on the doc's page and where another record's page
links one, through `read_sensitive_documentation`, which `HELD_ONLY_AT` keeps
from every agent door; `application.sensitivity` is the one place either rule
is stated. A kind whose text not every reader may be told says which records in
its search's `SearchDefinition.untold`, which leaves them out of the match.

**Documentation sync.** `documentation.sync` is the one external sync. The
local vault MCP emits the manifest and `hq sync` sends it as one
`documentation.sync` capability call, applied in one transaction. The vault
describes documentation and nothing else; HQ derives the infrastructure.

The sync is safe to repeat and preflight-validated against the frontmatter
contract. It is bounded to 2,000 records (`MAX_MANIFEST_ITEMS`) and never
imports Markdown bodies. It prunes only with `prune_orphans=true` and the
separate `confirm_prune=true`.

## Security inside the core

The security design is in [Security](Security.md). Inside the core:

- tools expose task-shaped capabilities, never SQL or arbitrary model mutation;
- a typed `Principal` carries explicit capabilities into the service, which
  authorizes;
- `capability_policy.decide` answers allow, hold or deny before a capability
  runs, from the agent's own rule or else the default hold;
- services revalidate every input and own their transactional writes;
- restricted documentation is removed from AI-facing results;
- every success leaves an attributed audit event, and every refusal a `Denied`
  one: a write whose handler recorded no row of its own leaves the act of
  running it (`capabilities._run`).

The `hq` CLI reaches HQ through the authenticated MCP endpoint. In-process
management commands are break-glass recovery, not a second transport.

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

A provider definition also declares how it takes part in the surfaces above it:

- which facet of a service it supplies;
- how to read hostnames out of a resolved spec;
- how to describe itself in one line;
- the record a sweep reads for it (`record`, an `ObservationRecord`);
- how to rebuild a spec from that record.

The service view, the generated create and edit forms and adoption are written
once and name no provider, so a provider added to the registry appears on all
of them. A container a systemd unit runs is stopped, started and restarted
through that unit ([A container its unit runs](#a-container-its-unit-runs)).

![Provider registry: one declaration derives the schema, validation, controller contract, forms, service view, and adoption](diagrams/provider-registry.png)

<sup>Source: [`docs/diagrams/provider-registry.mmd`](diagrams/provider-registry.mmd), pre-rendered with [`diagram`](https://github.com/joeseverino/tools/tree/main/lib/diagram).</sup>

Each provider is one module in `hq/domains/control_plane/provider_adapters/`:
its spec models, kind constants, the functions its declaration names, and the
declaration. The vocabulary (`ProviderSpec`, `ProviderModel`, action policies,
`NameContext`) is `hq/domains/control_plane/provider_spec.py`, which imports no
registry. `hq.domains.control_plane.providers.PROVIDERS` is derived from the
package's closed `ADMITTED` tuple, in its order.

A provider module also declares the connection its credential arrives through
(`CONNECTIONS`, a `ConnectionKind` per provider name).
`hq.domains.control_plane.connection_kinds` gathers them from the admitted set.
A kind naming a connection provider no admitted module declares fails at
import, and so does a connection HQ does nothing through: each is a kind's
`connection_providers` or `issued_by`, a reading's provider, or names what it
`observes`, which together are the abilities its row on the Connections page
lists (`USES`).

What a connection holds only for an optional section (a reading, a write, the
words of what it gives) is declared under that menu group's name in its
`sections`, and HQ does not load where that group has no switch.
`connection_kinds()`, `provider_reads()` and `unread_kinds()` answer for the
sections enabled now, so a disabled one's reading is not taken and its
permission not asked for. A write a credential already holds for a disabled
section is not called unused.

`WORKS_WITH` says in a few words what HQ reads from a provider and changes
there, each phrase naming the kinds it stands for. README's table is written
from it, and `lint:drift-connections-reference` fails on a kind no phrase holds.

A provider's readings are a module in
`hq/domains/control_plane/observations/`, which its adapter brings as
`OBSERVATIONS`; a source HQ reads with no connection a person makes (the
controller's own machine, HQ's own requests, the keyless public registries) has
no adapter, so its readings module is admitted alone. Only an admitted module's
readings are registered, in admission order
([Derived Facts](Derived-Facts.md#readings)). The edges its declarations
produce are in [Derived Facts](Derived-Facts.md#topology).

Adding a provider is writing its modules and adding one name to `ADMITTED`.
`hq/domains/control_plane/provider_adapters/tests/test_admission.py` holds that
to be enough.
Removing one is deleting its name and modules: the next sweep forgets every
declaration of a kind no admitted provider declares, as it forgets a container
its machine no longer lists (`inventory.retire_departed`).

**GitHub's hourly allowance is shared**, so the controller keeps its own reads
far from it. The installation's allowance (5,000 requests an hour) also pays for
the deploy pipeline's reports and the dependency update run. Four promises
follow, each held by `controller/providers/github_spend_test.go`:

- A sweep where no repository changed spends next to nothing.
  One GraphQL query a sweep, on GraphQL's separate points budget, asks
  whether each repository changed
  (`controller/providers/github_probe.go`). The controller reads in full only
  a repository whose answer moved from the fingerprint its held record was
  read under, or one whose row is due, `observations.github.FULL_READ_EVERY`
  after it was last read. Every
  pass asks the query, so a repository whose event never arrived is read at
  the next one, as an informer relists. A pass a repository was asked for in
  leaves those merely due to a later one. Any other repository is sent carried,
  and HQ keeps its record
  (`ObservationSpec.from_last`). A conditional request would not do this job:
  GitHub's ETag follows the token's text, and every sweep mints a new token.
- A full read spends on what moved, not on how many pull requests are open.
  Every open pull request's head checks come from one GraphQL query, the
  deployments with their statuses, commits and the latest release from
  another, and every app's Compose files from a third. The rest are asked
  beside each other, `githubAtOnce` under way at most, once the head commit is
  read; the first that is limited, or that the read cannot do without, ends
  it, and nothing more is asked. HQ's
  plan hands back each job failure it holds by the job's id, and each pull
  request's code scanning counts with the head and checks they were read at,
  so a job's log is read once and a settled head's alerts once. Why a job
  failed is read last, and waits for a later read once the round has spent
  half its ceiling, so no read of one repository nears it.
- A fuse caps each installation's spend
  (`controller/providers/github_limit.go`). It counts each answer GitHub
  counts, and stops the sweep's reads under that installation once what it
  counted and has under way reaches a ceiling per sweep, and every read, an operation's too, when GitHub says the
  installation has fewer requests left than a floor. What is still to read is
  carried where HQ holds it. The repositories' read spends what a round
  leaves (`Registry.leftover`), so it comes after every other kind of its
  provider, and it reads what moved in HQ's plan order, read longest ago
  first: what the ceiling stopped leads the next round. It reads in waves,
  each starting once the one before has ended, and every repository HQ
  holds no record of before any it holds, so the ceiling never stops a read
  while one in a later wave spends. A part the ceiling stops refuses the
  whole repository, so a partial record never stands as read.
- A read refused for an allowance names it, with when it lifts ("rate limited
  until 18:06 UTC, the last reading is kept"), never as a permission to grant.
  The report carries that moment as `retry_at`, as it does any provider's
  `Retry-After`, and names each repository the allowance left unread
  (`left_unread`).
  An operation it refuses is reported `limited` over the bridge, and HQ
  queues it again under the same key, held until a read is next asked
  (`controller._next_round`), so its pass ends cleanly and the round after
  tries it once more.

Each sweep reports the hour it spent from as the `github.allowance` reading,
one record per installation, from the fuse's own count. A record holds the
limit, used and remaining before the sweep's first request, the reset, and what
the sweep spent. The first three are GitHub's first free `/rate_limit` answer,
less what the sweep had spent before asking. A reading read from what the
others did is a tally (`Registry.tally`), read after every other kind of its
provider and with any of them. HQ derives, as it stores the reading
(`observations.github.with_others_spent`), what everything else spent between
two sweeps of the same hour: used at the second's start, less used at the
first's and the first's own spend. A pair across a reset is not judged.
`controller/providers/github_spend_test.go` holds the controller's half to
GitHub's own count, and the finding that reads it is
[Security](Security.md#a-leaked-github-app-credential).

**One address-to-machine resolver**, `hq/platform/application/locate.py`.
Every surface that draws a line between two things asks it: a proxy and the
box it forwards to, a credential and the machine it opens, a service and where
it runs. Surfaces differ only in the evidence they hand it. A rendered label is
never a join key; the resolver joins on declared addresses, sweep readings and
connection endpoints.

Names and addresses are separate namespaces. A machine may be named like an
address while another answers at it, and one dictionary keeps whichever was
written last.

Endpoints are parsed in one place, `hq.platform.core.network.split_host_port`.
Splitting at the last colon is right for `host:port` and wrong for every IPv6
form.

**Identity is declared separately from hostnames**, because one name can carry
several records. A zone apex routinely carries several TXT and CAA records and
two MX records. Identified by hostname they would collapse into one, and
adoption would keep whichever the provider listed first. Types that carry
policy rather than an address declare no hostname, and would be invisible to
the screen that finds unmanaged records.

A provider that holds several records per name says what makes each itself.
What it serves is answered separately: for many record types, nothing.

Which surface offers creating a resource is declared too: a kind that only
makes sense inside something else names that surface, so the generic "what do
you want to add?" page keeps no list of kinds to leave out.

Three verbs exist beyond reconciliation:

| Verb | What it does | Why |
|---|---|---|
| **Delete** | removes the record at the provider, and only then lets HQ forget its declaration | dropping the row alone would abandon the record |
| **Rename** | works where the provider keeps an id of its own, which the contract carries as last seen | without one another name is another record, so the kind holds that field fixed (`fixed_fields`), and an edit that would change its identity another way (an internal name's IPv4 answer made IPv6) is refused the same |
| **Adopt** | writes a record the provider holds into a new declaration with its live settings | the first reconciliation after adopting changes nothing |

Two surfaces read those declarations and store nothing:

| Surface | What it is |
|---|---|
| A **service** | one hostname and everything that must be true for it to answer, the question asked when something is broken |
| A **domain** | one zone and everything published in it. A DMARC policy, a CAA restriction and an MX record are not services, yet getting them wrong stops mail or lets anyone obtain a certificate for the domain |

Both derive from the same declarations and the last sweep, so they cannot
disagree. That is why there is no Service model and no Zone model.

A domain page states a zone's settings descriptively, not as drift. HQ's DNS
credential reads and writes records and nothing else, so it cannot change a
zone's TLS settings and holds no opinion on it. "DMARC: p=none" is true and
useful; calling it drift would invent a policy nobody declared. The exception
is a record wrong by its own definition: a left-over ACME challenge outlived
its issuance and is garbage whoever asks.

Certificates arrive two ways. HQ issues one from Let's Encrypt over DNS-01 and
keeps it renewed and deployed. Or an operator generates one against the offline
CA, whose root key never leaves that machine, and hands HQ the result to
install and hold.

**A reference is a derived link.** A declaration names another thing in its
`spec`: the domain a DNS record is in, the connection a record is read and
changed through. The database derives each into an indexed `GeneratedField` of
the same name (`ManagedResource.zone`, `ManagedResource.connection_ref`). So a
filter or join reads a column that cannot differ from the spec.

One declaration stands for one provider record. What makes it that record is
declared once per type (`ProviderSpec.identity`) and written to
`ManagedResource.identity` at every save, where a unique rule over type and
identity refuses a second. It leaves out the connection unless a type's
identity names it, since a declaration may name none. A save says which
declaration already manages the record (`inventory.hold_apart`), one whose own
change has not been read back included. Where a change at the provider makes
two declarations one record, the sweep that reads it stops tracking the
younger.

A name that matches nothing is allowed, because a declaration may name what HQ
only reads. The `names-nothing` finding
(`hq/platform/application/findings/reference.py`) reports a record whose
connection no controller has, or whose domain HQ neither expects nor has read.

### Inbound events

A provider tells HQ something changed through the events Worker
(`worker/`), never by dialing HQ. A provider's `INBOUND` declaration
(`InboundSpec`) is the one source of each route: its path, how the Worker
verifies it, where each event's name is, and the readings each event makes
due. `manage.py inbound_worker` writes from it everything the Worker runs
from, and the drift gate holds each file.

An event whose signed body already says what a page shows declares an
`EventFact` (`hq/domains/control_plane/inbound_spec.py`): the Worker forwards
the values at its pointers, never the body, an author's free text (`Text`,
such as a commit's message) as its first line cut to the contract's bound,
and HQ draws them as told the
moment the event is stored, as a controller applies a watch event before its
resync confirms it. A fact is a partial of the record its reading declares:
it names that reading and the fields its body says, never a shape of its own,
so what HQ shows between an event and the next read is what the read will say.
What an event says of the change alone, such as the label it added, goes
`beside` it. A told fact stands only until the next read of its
subject, which holds what the body cannot carry, and an event asks for that
read only where its fact says so (`asks_when`). GitHub's
pushes, workflow runs, check suites, pull requests, jobs and deployment
statuses are laid over the repository's reading by
`github_estate.Repository`.

The Worker runs in two places, the same code in both, so verification,
routing, event naming and delivery have one implementation:

- **On Cloudflare**, for senders on the internet (`Sender.REMOTE`), from
  `wrangler.jsonc`. HQ's listener holds a socket to it over TLS.
- **On HQ's host**, in workerd, for senders beside HQ (`Sender.HOST`, Pocket
  ID's audit stream and back-channel logout), from
  `deploy/workerd/hq-events.capnp`. workerd is the binary the Worker's tests
  already run in, at the version `worker/package-lock.json` locks, so
  Renovate moves both together. The image carries the Worker's bundle and the
  runner image workerd, as npm installs it from that lock, and every setup,
  an install's and a deploy's, copies it onto the host. A new one alone
  restarts the Worker. systemd binds its sockets
  (`severino-hq-workerd.socket`), and the same listener process holds a
  socket to it over a Unix socket.

Each copy serves only its own senders' routes, by the `SENDERS` it is given.
The listener names each batch's channel (`InboundSource`: `worker` or
`local`, beside `host` for HQ's own host jobs), and `inbound.apply_events`
is the one door every channel reports through. A reconnect on one channel
asks again only the readings that channel carries. What each piece may
reach, and why: [Security](Security.md#the-inbound-events-worker).

### The controller

Controllers claim operations with an expiring lease and receive a minimal,
versioned, desired-only JSON contract. A controller resolves connection
references, runs provider adapters, verifies each declared consumer, and
reports only public status and conditions. The queue takes untried work first, then
by when it was asked (`claims.QUEUE_ORDER`). Expired claims return to it,
all but a run's (below); only one queued or claimed operation may exist per
resource and action.

A claim names the `kind:action` pairs its claimant has a handler for, and one
naming none is offered nothing, so no worker takes work only another has a
handler for. A claim may carry an `attempt` name: retried under the same
name, as Amazon SQS's receive attempt id is, it is answered the operation it
already leased rather than a second one. A claimed run's answer carries its
`input` (`RunInput`), what it was asked and approved to run, and a claimed try
of the logins its machines (`LoginsInput`); a claim of other work
carries none.

Long work keeps its lease through `renew`, which only the claimant may call. A
lease (`LEASE_SECONDS`) is longer than the longest restart a deploy allows, and
a worker HQ does not answer goes on with its work, tries the renewal again and
sends its report until HQ answers, so a restart of HQ stops no run. A run's renewal also carries its tasks so far
(`RunProgress`), each a `RunEvent` that reads `started` while its task is under
way and then how it ended; they replace what its lease held of them,
so a renewal sent twice holds the same, and one that carries none keeps them.
The lease and those tasks are an `OperationLease`, a row beside the run, as
Kubernetes keeps a node's heartbeat in a `Lease`: it exists exactly while the
run is claimed, and the tasks go to the run's result as the claim ends. So a
renewal never writes the runs, which most answers read
([Derived once per change](#derived-once-per-change)).
That is the one record of a run's tasks, written only through the claimant's
live lease, within the contract's bounds and struck at the bridge's door, and
the run's page draws it as it changes, as AWX streams ansible-runner's events
into a job's rows. It answers `continue: false` once the asker is
held by the pause or a block (the lease is still extended, so the worker has
time to stop and report) or the operation was cancelled. A run whose lease
lapses, its worker unheard, may have changed machines. So the next claim, or the next ask for a
run (`claims.release_lapsed`, the one rule for a lapsed lease), ends it
`cancelled` with `reason: OutcomeUnknown` instead of queuing it again, unless
its playbook's `retry` is `safe`. A stop and a restart never repeat either, on
any container: a second would undo what a person did since the first. HQ says it
can't tell how one ended, except its own container's, which succeeded where HQ
started after the claim. Work claimed `claims.TRIES` times without an end
ends when its lease lapses again: a run the same way, anything else `failed`. A playbook worker does one thing at a
time and names its claims, so its claim under a new name also lets go of what it
claimed before, however long that lease had to run. A report HQ refuses, for its
shape or for what it says, ends its work with the refusal
(`claims.refuse_report`): a run as one whose outcome is unknown, since its
machines may have changed, and anything else `failed`. A worker never sends a
refused report again, so the claim's name is let go with it, and the worker or the controller claims the next. `observe_first` ends the same way, and the
observation is the worker's to make. A worker that reports
`OutcomeUnknown` itself ends its run the same way, so a run that stopped
reporting reads "Stopped early", its result "Stopped reporting"
(`run_evidence.STOPPED_REPORTING`), before HQ ends it and after. Its own
worker's report may still come, from the worker or from its journal once the
host starts it again (`controller.waiting_profiles`): the run then reads as it
really ended, and the audit log keeps both. A run's report
writes nothing to its playbook's record: a `status` is refused, and it
carries no tasks, which its renewals already said. Each changed or failed
task is an audit row under the run's own id that leads back to the ask, and
the run's end is one DONE or FAILED row (`audit.work_ended`), as a job's is,
never a change to its record's state. Every operation ends through
`resource_operations.end`, which writes that row, closes its workflow and rings
the next run. A cancelled one is DONE and says "Cancelled", and why where HQ
called it off, whoever cancelled it and whether or not it had started.

A run ends when its playbook does, as an AWX job does. A playbook that
starts a long unit waits for it (`systemctl start --wait`), under its
declaration's `timeout_seconds`, and states what the unit did itself.

A provider's declaration is Django's. Its controller half is Go, in
`controller/providers/`: one file set per integration, each registering its
readers, actions and probes in its `admit…` function, which `providers.New`
calls.

The controller asks HQ for its declarations through the bridge's `registry`
action. It claims only declared actions it has a handler for, and refuses a
locked action with the registry's reason.

Vendor responses decode into types generated from each vendor's OpenAPI
description (`controller/api/vendor/`). AdGuard, Cloudflare, GitHub, Pocket
ID and Tailscale are called through clients generated from it too, so a
path or query the description does not hold cannot be written. Each client
sends through `vendorDoer`, which hands every request to the registry's
transport with the vendor's own rules around it (Cloudflare's refusals and
breaker, GitHub's allowance fuse), and reads a sweep's GETs once. A generated
call goes through the vendor's `ClientWithResponses`, which reads and closes
the answer's body. GitHub's GraphQL queries are outside its REST description
and pass the same fuse by hand. Bridge messages decode into types generated
from `controller/api/hq-controller.openapi.json`.

**The bridge contract is emitted, and each fact in it has one owner.**

| Part | Declared by | Holds |
|---|---|---|
| The paths | `bridge_actions`, one `Action` per path | each action's name, summary, query (a closed model), payload type and answer type |
| The messages | the type HQ reads or answers each with, in the domain module that owns it | claims, reports, sweeps, readings, plans, verdicts, problems |
| Everything the registry owns | `bridge_registry`, from the registry's declarations | resource kinds, swept kinds, connection providers, failure classes, reading parts, the job states HQ answers a unit with, the host units and secret renderers HQ names, the record of every swept kind (from the Pydantic model HQ validates it with, the only declaration of it: a controller's reader returns the generated type), the resolved spec, the reported status and the name of every action the controller may run (`ProviderSpec.reports`), and the values both sides check |

A module that owns such a value (a Caddyfile token pattern, a certificate
name) declares it once in `SHARED`. The controller registers each handler under
a generated action constant and decodes its spec strictly: a member the contract
does not name is refused.
It uses the same type in its own models. A message's member typed with an
alias named for a registry component (`ResourceKind`, `FailureClass`) refers
to that component.

`manage.py bridge_contract` writes the document from one schema pass over every
action's types; `--check` is a gate. `go generate` regenerates the controller's
types under its own no-diff gate. A reference to a schema nothing declares
fails the build of the document.

HQ never reads the written file. Its bridge application routes each action and
reads its query through the action's model, and holds the payload to the
action's type with its `TypeAdapter`, strictly, before the action sees it; a
refusal is worded by `input_errors`.

What the Go generator does not emit (a pattern, a default, a bound) the
controller reads from the copy embedded in its binary
(`controller/api/contract.go`). A keyword the contract does not state stops the
controller at start. A constant's name is a function of the registry name it
stands for (`bridge_registry.go_name`), so a renamed kind fails the
controller's build wherever the old constant was used.

**A connection is a typed value.** The shapes a credential arrives in (a login,
an API token, an OAuth client, an SSH transport) are declared once, in
`hq/domains/control_plane/connection_shapes.py`. Each declares its settings'
names and whether each is required or secret. A `ConnectionKind` names its
shape.

The same command emits two files from them:

- the renderer's registry (`hq/config/controller-connections.json`);
- the connections document's schema
  (`controller/api/hq-connections.openapi.json`), from which the Go types the
  renderer and the controller share are generated
  (`controller/connections/document.gen.go`).

The controller decodes the document once into one typed value per connection,
and hands a provider its own (`runtime.Connections.For`).
`runtime.Environment` is a struct of the facts that are not connections.

No setting is looked up by a name spelled at the call, which a test in
`controller/providers` holds. So two connections cannot collide, and a provider
cannot read a setting of a shape it was not handed. A vendor's base URL is the
`servers` entry of its vendored description, generated as a constant. The
document itself is in [Secrets](Secrets.md#where-each-secret-lives).

**No secret reaches a log or a report.** Two mechanisms hold it, so no message
has to be worded around a credential:

- Each generated settings type with a secret setting prints and logs with that
  setting redacted (`String`, `Format`, `LogValue`). The generator emits these
  methods from the `secret` tag, so a new secret setting gets them too.
- Each binary learns every secret value where it enters the process
  (`controller/internal/mask`). Those are a connection's secret settings, a
  sealed value opened, a token minted or sent in a request header, and the
  Connect token. So are a concealed field, each application variable the
  renderer reads, and a hand-off's token. Every form of a learned value (plain,
  quoted, JSON, URL and base64 encoded) is then struck from each log line
  (`mask.Logger`, the only logger a binary builds). It is struck from clipped
  text such as a report's failure (`runtime.Clip`), and from every payload the
  bridge sends HQ.

**The run.** `hq-host controller` (the units are in
[Deployment](Deployment.md#units)) starts a disposable container from the image
HQ runs. It drops every capability and sets `no-new-privileges`, with a
read-only root, a `noexec` scratch tmpfs, caps on its memory and processes,
and `--pull never`. Every container `hq-host` makes is one declaration
(`controller/host/container.go`) whose zero value is that confinement. Its
entrypoint is `/usr/local/bin/hq-controller`, the static Go binary the image's
`controller` stage built, so the host needs no toolchain and cannot drift from
the deployed application. It runs as the web process's unprivileged UID, which
is what lets it reach the bridge socket.

| What | Enters |
|---|---|
| Owner-scoped connections and SSH identities | copied into the run by the launcher |
| Provider variables, the ACME lineage and deployment identities | only that container, never HQ's database or application environment |
| The private keys HQ seals secrets to | only that container: the launcher writes the first one as root and lends the directory read-only; HQ is given only the public half, as root's file ([Secrets](Secrets.md#sealing-to-the-controller)) |

The binary reaches HQ through the bridge: the contract's actions as HTTP on a
Unix socket HQ's running process serves (`SEVERINO_BRIDGE_SOCKET`). Django is
already started, so a call costs the work it asks for. With the real Django
side on a development machine, a call takes about a millisecond, and an idle
applying pass of ten calls about 40 ms.

`go test -bench BridgeCall ./runtime` and the pass in
`hq/domains/control_plane/tests/test_bridge_live.py` reproduce it. A budget in
each fails if a call comes to cost a process again.

Each pass ends with one line in its unit's journal, `event=host.controller.pass`:
why it ran (`pass-due`'s reason, or the grant whose token is due) and what each
of root's phases took, the container's whole run among them. An idle applying
pass's own output line splits the container's time (`phases`, in milliseconds),
and each sweep's reads log `event=controller.sweep`: how many kinds, how long
they took together, and the slowest kind with its own milliseconds.

- **One listener, one application.**
  `hq/domains/control_plane/bridge_application.py` is an ASGI application of its
  own, served by a second listener in the web process
  (`hq/platform/core/unix_server.py`). It is not a route of the web
  application, it refuses a request that arrived on a network listener, and it
  serves no web route. The automation worker's bridge is the same application
  built with three actions, served on a third listener
  (`SEVERINO_AUTOMATION_BRIDGE_SOCKET`, [The automation worker on the
  host](#the-automation-worker-on-the-host)).
- **Each socket its own lane.** The worker's socket serves claim, renew and
  report alone, of the automation kinds alone (`AUTOMATION_KINDS`); the
  controller's refuses those kinds' claim, renewal and report. The socket a
  call arrives on decides its lane (`bridge_actions.Lane`), never what the call
  says, and work of another lane is answered as not found. The two run as one
  account and may name one host, so the socket is all that tells them apart.
- **The socket is the authorization.** It sits in a directory only the web
  account can enter (a volume mounted read-only into the controller's
  container), owned by that account with mode 0600. Each side asks the kernel
  who the other is (`SO_PEERCRED`). HQ drops a connection from any other uid
  before reading it. The controller refuses a directory, socket or listener
  that is not its own account's, a link, or a wider mode.
- **No credential or key crosses it.** No provider credential crosses the
  bridge in either direction, and no key either. The account both sides share
  means anything the bridge carries has only the web's own integrity, so the
  public sealing key reaches HQ from root instead.
- **Bounded.** A request or answer over the contract's `BridgeBody` size is
  refused on both sides, every call has a deadline (`BridgeTimeout`), and a
  refusal is an RFC 9457 problem the controller reports as a `BridgeError`. A
  call the controller gave up on may still finish in HQ; a claim never received
  expires with its lease.
- **Held to the contract.** Every payload is validated against its operation's
  schema (`bridge_contract.Operation.violation`, JSON Schema 2020-12) before an
  action sees it, so an action coerces nothing. A report with one departing
  member is refused whole with 422 and the JSON Pointer of that member, naming
  the member and keyword, never the value.
- **A refusal is kept until the call is accepted.** A refused call runs nothing
  of its action, so the bridge keeps it apart, in one `RefusedReport` row per
  action and controller (`hq/platform/application/refused_reports.py`). The
  `report-refused` finding says so, and a reading too old to judge names it as
  the reason it was not replaced. The row holds what the controller was already
  answered: the action, the controller its query named once the query passed
  the contract and held no secret, and the problem's detail, struck of secrets
  and cut to its length. Never the payload. A repeated refusal replaces its
  row, the next accepted call of that action by that controller deletes it, and
  the controller is answered whether or not it is kept.
- **An error of HQ's own is on Errors.** Each call has an id of its own, under
  which an error logged while it runs is kept with its traceback
  (`core.server_errors`). A step that fails after a sweep is stored is kept so
  too, and the sweep's other steps run (`sweep.record_sweep`).
- **Calls may run together.** Each runs on a thread with its own database
  connection; transactions begin `IMMEDIATE` and a writer waits up to the busy
  timeout for the one ahead.
- **No bridge, no pass.** While the web container restarts there is no socket,
  or nothing listening. The pass fails with that reason and the next one runs;
  nothing weaker is tried.
- **Scheduled work is one more action.** What the host asks HQ for by name is
  declared once, as outbound work offered to nobody, in
  `hq/platform/application/host_work.py`, whose `outbound()` lists every
  piece. HQ starts each piece as a job on its own clock, so every
  run has a row, and sooner when it learns something is due.
- **The rehearsal runs it by name.** The release rehearsal runs
  `hq-controller job NAME` inside the rehearsed web container, which does the
  work as a job and answers how it ended. The bridge does only the host's own
  work by name, never an extension's or a capability's.

What a provider answers other than a success is worded in one place, by its
status (`ProviderError.Of`): the service failed, asked HQ to slow down, or
refused, with its own words kept as the detail. A read it failed (500, 502, 503,
504, or a connection dropped before its answer was whole) is asked once more by
the transport every provider's client shares (`controller/runtime/repeat.go`). A
query sent as a POST carries `runtime.OnlyReads` to be one of those reads.

A probe pass, the one with no flag, asks every connection whether it answers
and claims nothing. `hq-controller try` asks the same of a connection HQ does
not hold yet, for `hq-host connect`, and reaches no HQ. An apply pass schedules due work, then claims only
supported kind and action pairs.

The validated capability document declares which actions are automatic. A
generic scheduler derives reconciliation for generation and health drift, and
the TLS provider adds renewal once a certificate is due. Every declared action
dispatches through one kind-and-action map.

| Provider | In apply mode |
|---|---|
| AdGuard | reconciles |
| TLS reconciliation | installs the saved certificate wherever it is missing, orders none, and asks its authority when it is due |
| TLS renewal | issues through DNS-01 only when needed, deploys to every consumer that lacks it, and verifies the fingerprint at each |
| Tailnet policy | writes the approved document over the version it read (`If-Match`); Tailscale runs the document's own tests on that write and refuses one that fails them |

The tailnet policy's security property is consent: every change to its
document waits for a person (`requires_approval`), or is that person's own act
in the browser, and the apply writes only that change (`controller.over_live`).
What the document opens, or which of its tests it drops, is judged by that
person, from the approval's own words for it. HQ keeps no rule of its own on
top of the document's tests.

Issuance runs on lego, which speaks ACME to the certificate authority
(`controller/providers/tls_acme.go`). It signs in with one account key per
certificate authority, kept 0600 under `account/` in the ACME state. Without
one, it registers a new P-256 key with the ACME connection's email.

Each name is proved with a `_acme-challenge` TXT record created through the
`cloudflare_api` connection, in the zone that connection lists. The records
are given 30 seconds to propagate, one wait for
the whole order in place of lego's own check, since a resolver on a
split-horizon network does not answer as the public one does. They are removed
once the order ends, whether it succeeded or not. The Cloudflare token is
never written to disk.

A certificate is due when its authority says so (ACME Renewal Information, RFC
9773), which `controller/providers/tls_renewal.go` alone decides and reports in
the certificate's status, for HQ's schedule, its page and the calendar to read.
The authority is asked in the reconcile that checks the certificate anyway, no
sooner than its Retry-After allows. Where it names no window, the certificate is
due with a third of its life left, or half where that life is under 10 days. An
order names the certificate it replaces, which its authority can exempt from
its rate limits.

The certificate gets a fresh P-256 key, and is saved only after it is checked
against its names and key. `fullchain.pem` and `privkey.pem` are written beside
`certificate/<name>/` and exchanged with it in one rename, so a reader sees the
old pair or the new one.

A certificate goes to Caddy servers and cPanel accounts, and its facts to
1Password. The controller first asks each Caddy server whether its Caddy runs
and which pair it holds, and gives the certificate to each that holds another,
none, or a chain and key that do not match. What answers at a server's names
never stands in for either, since another proxy may still answer there. A server
that holds the certificate is given it again only where its running Caddy serves
another, which reloads it. One whose receiver is older than HQ needs is given
none, and the error says which release to install.

Each place stands alone. One that cannot be asked, refuses the certificate or
does not come to serve it is put back to the pair it held and named in the
certificate's status, as degraded, and the others keep the certificate. HQ
offers it there again at once, as a run that changes a server it is on ends,
and at least every 12 hours, as the certificate falls due to be checked. A
server HQ could not ask is no urgent finding while every site there serves the
certificate. HQ offers the saved certificate, so one place out of
reach neither stops a renewal nor has another issued. A deploy
fails only where no place has the certificate, and none is issued where no place
can be asked.

A cPanel account gives no key back, so it is put back only where one of the
servers' pairs is the certificate it was serving; otherwise it keeps the new
one, and the error names it. A server whose Caddy is not running takes the pair
and serves it once it starts: the deploy succeeds, and the certificate's page
names the server as not serving yet.

Public DNS records reconcile and delete; their zone is declaration-only,
because changing a zone's settings needs a credential the controller does not
hold. Before an action reads a payload,
the bridge strikes every secret in it to `[redacted]` and logs where. A secret
is a string shaped like a credential the controller handles, or the value of a
member named as one where the contract leaves the shape open
(`hq/domains/control_plane/secret_shapes.py`). The names that mark a secret
are declared once, in `hq_bridge/secret_words.py`, which the automation
worker's strike and the repo rules read too. It strikes rather than refuses
because an outsider writes some of those strings, such as a contact form's
message. A query holding one is refused, since only the controller writes it.
The strike is the action's own read (`Action.read`), so a report a test or the
example homelab sends meets the same door. One member passes it: a member whose
type carries `VERIFIED_TOKEN` keeps a string that is one JSON Web Token whole,
and has anything else struck. Only a back-channel logout's token carries it
([Security](Security.md)).

Public DNS is also gated by a deployment switch, which governs acting rather
than being visible. A declaration whose every action is locked changes nothing,
so refusing it would only stop an operator recording which domains HQ is
responsible for.

The contact form's D1 table is reached only by the controller, through the
`cloudflare_api` connection. The web process holds no Cloudflare credential.
DNS-01 uses its own least-privilege connection.

| Part | What it does | Grant |
|---|---|---|
| The `cloudflare.contact_submission` reading | reads every database holding the table | D1 Read |
| The `cloudflare.contact_inbox` declaration | carries HQ's reviews and deletions for the controller to apply | D1 Edit (D1 Write in the API), and the connection must manage |

The records are people's names, addresses and messages, so the reading is
`withheld`. The generic readings resource counts them and lists none, and only
the contacts capability reads them.

The declaration is `withheld` too, because reviews carry the operator's notes.
The records API, MCP, record pages, reports, search and the audit log show its
status and never its contents, and the generic writer refuses it.

### A container its unit runs

A container a systemd unit keeps running would be started again by that unit
after a stop asked of Docker. A start asked of Docker would skip what the unit
runs first.

Such a container names its unit in the label `severino-hq.unit` (`unit.Label`,
beside HQ's `severino-hq.run` and `severino-hq.role`), and its record carries
the unit. Stop, Start and Restart on it go through the unit and never through
Docker. `portainerCycler` hands them to `providers.UnitControl`. Where no unit
control reaches the container's machine, it refuses.

HQ shows the same. On the machine HQ runs on, the verbs name the unit.
Elsewhere they are disabled with the reason, and a request is refused.

The one unit control is root's `hq-host unit --serve` (`controller/host/unit`),
behind `severino-hq-unit.socket` on the machine HQ runs on. Each connection
starts one `severino-hq-unit@.service`, which reads one line, `VERB NAME`, and
answers one line of JSON. The controller dials it at `SEVERINO_UNIT_SOCKET`. A
machine reached over SSH would be a second carrier of the same line.

What decides whether root acts is read from the machine, never from the
request:

- **A closed grammar.** The verb is stop, start or restart, the name a plain
  `.service` unit: no template instance, path or option, at most 256 bytes.
- **The directory is the boundary.** The socket sits in `/run/severino-hq-unit`,
  which only the controller's account and root may enter, and only the
  controller's container mounts it, never the web container's. The two share
  an account, so the socket's peer check (root or that account, by
  `SO_PEERCRED`) is defense in depth.
- **The label is not trusted alone.** Portainer's credential can create a
  container with any label. So at least one container on the machine, running
  or stopped, must name the unit. And the unit's own `ExecStartPre` and
  `ExecStart`, which are root's, must run docker on every container that names
  it.
- **A container is named where docker reads its name.** That is the container
  `docker start`, `stop` or `restart` names, or the `--name` of `docker run` or
  `create`. Or it is one that `docker compose up`, `create`, `start` or
  `restart` brings up, named as compose names it from the project's own files
  (`docker compose config`: a service's `container_name`, or
  `project-service-N`).
- **What the creator chooses counts for nothing.** The container's creator
  chooses its name and every other label. So an argument that only spells the
  name, or a copied `com.docker.compose.project.working_dir`, counts for
  nothing. A command with an option the tables do not know names no container.
- **The unit is loaded under exactly that name**, so an alias cannot stand in
  for another unit.

An account that takes over the controller gains a stop, start or restart of
units that already run a labeled container on that machine, which its
Portainer token can already do to those containers through Docker. Planting a
labeled container can only block a real unit from being acted on: a refusal,
never an action.

### HQ's own units

Each unit HQ's release installs on its machine is a `host.unit` declaration
(`provider_adapters/host.py`). The set is derived: a sweep takes on each unit
the `host.unit` reading lists that is not `foreign`, and forgets one the
reading no longer lists (`ProviderSpec.listed_whole`), so nobody adopts or
removes one. A unit of any type that systemd holds as failed reports it in its
record's `failure` (`ProviderSpec.reported_fields`), so the record has a
problem from the pass that reads it until one finds it running again, and
`unit-failed` says it once. Its verbs are Start, Restart, Clear failure (`reset-failed`) and
Enable. Each is queued like a container's and handed to the same socket. The
kind acts on its controller's own machine (`ProviderSpec.controller_machine`),
so no connection's manages switch gates a verb: the socket's checks below do.
A kind may instead act through a key its controller holds, registered at the
provider by hand (`ProviderSpec.enrolled`, HQ's API in Pocket ID): no
connection is between, and the registration is the switch. A
finding about a unit offers the verb as a press, and its command line only to
a reader who may not press it.

The socket takes these in a second grammar, beside the container's:

- **The installed release decides.** The verb is start, restart, reset-failed
  or enable, and the name one of the unit files `host.Shipped` lists in the
  tree, read for each request. Drop-ins and templates are not units to ask
  for. Any other name falls to the container grammar, which takes neither of
  the new verbs.
- **Nothing starts on its own.** The kind's reconcile is locked, and no verb
  is automatic: only a person's or an agent's request changes a unit.
- **A deploy holds the units.** The socket takes `host.DeployLock` shared
  while it acts, and refuses when it cannot. A deploy takes it exclusively
  while it holds the timers and replaces the release, so a timer the deploy
  stopped on purpose is not started under it. The lock is `host.Lock`'s: in
  a directory only root can change, opened without following a link, and
  waited for no longer than the longest unit request, so no other account can
  swap it, plant a link in its place or hold it to stall a deploy.
- **A start does not wait.** `--no-block` queues the job and returns, so the
  controller's own pass can ask for its unit without waiting on itself. The
  next reading says how it went.

An account that takes over the controller gains these four verbs on units
root already installed, and none on any other unit.

### Adopted playbooks

An automation procedure (an Ansible playbook a worker runs against a host) is
declared beside its playbook, in the repository the worker reads
([Declaring a playbook](#declaring-a-playbook)). HQ learns a repository's
procedures by a scan, which proposes them as that repository's tip declares
them, and runs one only once a person has adopted the proposal. Each procedure of the adopted commit is then an `AdoptedProcedure`
(`hq/platform/application/automation_procedures.py`), stored as it is read, and
`operation_registry` holds them by id. No extension supplies one, and the
host's source names no procedure.

It is frozen and strict: an unknown field, a value of the wrong type or one
out of range is refused when it is built. What it holds, and why:

| Field | What it holds | Why |
| --- | --- | --- |
| `id` | A dotted name, `example.service_logs` | A run, an approval and a grant name the procedure by it. |
| `revision` | The adopted commit, 40 lowercase hex | What was reviewed is what runs. A new commit is a new procedure, and an approval of the old one no longer holds. |
| `playbook` | The playbook's path inside the project at that commit, `playbooks/service_logs.yml`: relative, each part starting with a letter, digit or underscore, ending `.yml` | It names what runs, in only one spelling, so an approval pins it. The repository and the project's directory come from the host's root configuration, never from a sidecar or a claim. |
| `inputs` | Each input its roles' argument specs declare, by name, with its type, its choices or its sidecar's bound | `input_type` is the closed model made of them, so a run's parameters refuse a field they do not name, as every capability's command does. |
| `target_kinds` | The resource kinds it may act on, at least one | A run's target is held to what the procedure was written for. |
| `hosts` | The hosts it may act on, empty for any of those kinds | A procedure written for one machine says so. |
| `delegates_to` | The machines its tasks may be delegated to (`delegate_to`) beside the one each runs for; empty by default | A run carries the login of each, as its profile, and of no other machine, so delegation reaches only what was reviewed. A run is offered and accepted only while the worker reaches every one. |
| `privilege` | `None`, or the reviewed profile it escalates through | Escalation is reviewed per procedure, since Ansible's `become` bounds nothing. |
| `effect` | `read`, `infrastructure_change` or `destructive` | The capability effects, so approval and grants treat a run as they treat any command. |
| `timeout_seconds` | 1 to 3600 | A stalled run holds what it acts on for a bounded time. |
| `preconditions` | What must hold before it runs | A run that cannot start safely stops before it changes anything. |
| `verification` | What shows it did what it says | Success is the intended postcondition, observed. |
| `recovery` | How to recover from a partial run | A cancel or a failure cannot undo what was applied. |
| `retry` | `never`, `observe_first` or `safe` | After an uncertain failure, whether the run may repeat, or must be observed first. |
| `fixes` | The finding rules a run of it fixes, `filesystem-nearly-full`; empty by default | A finding of one about a machine it may run on offers its Run page, the machine chosen, as a remedy. It grants nothing: the run is authorized, approved and held as any other, and it is left out of what a run binds to. |
| `readings` | The kinds of reading a run states through `set_stats`, `apps.pull`; empty for one that states its result alone | Whoever asks for a run knows what to read back. Each is a kind HQ declares the words of (`run_evidence.wording`), so an adoption refuses one it does not, and it is left out of what a run binds to. A read that asks for no input and names a reading only a run takes (`read_by` `run`) is run by HQ itself on that reading's clock, on every machine it reaches, as the scheduled `automation.reads` job: the playbook keeps no schedule of its own. |
| `previews_head` | Whether HQ previews it at each new head of its repository's default branch; false by default | A merge reaches its machines only through a person's press ([Applying each head](#applying-each-head)). Its preview waits for a press too where no person HQ knows merged the head. Only a change written for named hosts whose one required input is `revision` may say so, one of them in a repository, and it is left out of what a run binds to. |
| `paths` | Files of its repository, as GitHub Actions' `on.push.paths` writes them: globs of relative paths, `**` crossing directories, a leading `!` leaving out what an earlier one took, the last that matches deciding; `["**"]` by default. With `previews_head`, the files whose change makes a commit a head to preview. Without it, what its run reads that HQ cannot tell by itself ([Adopting the playbooks](#adopting-the-playbooks)) | With `previews_head`, a commit that changes none of them is no head for it to preview, and they never ask for an adoption. A playbook whose paths take a file in the folder of an app its repository holds sets up what the apps stand on, so its apply goes on to release them; the default `**` takes every folder, so a playbook that sets up something else names its own paths. Without `previews_head`, a commit that changes none of them, nor what HQ binds by itself, leaves the playbook as adopted. It is left out of what a run binds to. |

`admits(kind, host)` says whether a target is one the playbook names.

Two declarations are refused as over-privileged. A read names no privilege
profile, since check mode is no sandbox and a read that escalates is not a
read. And an input is a scalar or a list of scalars, never a free-form value,
and none has the name of one of Ansible Runner's or Ansible's own execution
settings, however it is spelled: a playbook, an inventory, extra-vars, a limit,
tags, a module, SSH options, `become` (`automation_manifest.EXECUTION_FIELDS`).
A playbook that names one can't be adopted. A run's playbook, inventory and
connection come from the playbook as adopted and HQ's facts, never from the
caller.

### Declaring a playbook

A procedure is a playbook, `<name>.yml`, with a sidecar beside it,
`<name>.hq.yml`, anywhere in the repository. The sidecar says what HQ needs to
know that Ansible has no word for. That is its `id`, `target_kinds`,
`hosts`, `delegates_to`, `privilege`, `effect`, `timeout_seconds`, `recovery`, `retry`,
`fixes`, `readings`, `previews_head` and `paths`, as the table above has them. It also holds `inputs`, which gives each text input
its roles' argument specs declare a `pattern` and a `max_length`. The rest is
Ansible's own, read from the playbook and its roles at the commit ([Scanning
the playbooks](#scanning-the-playbooks)), and a sidecar names no playbook,
revision or repository.

A read-only playbook may declare `investigates` with the finding rule names it
helps explain. Notifications offers its existing Run command when the adopted
playbook can reach the finding's machine and the reader may run it: its
subject, or for a finding about something on a machine (a controller, a
connection, one of HQ's own jobs) the machine its detector names. The link
names the finding. Opening the form reads that finding again for the current
reader and selects the machine. Where the finding names one of each, HQ fills
the declared inputs that accept its exact value: `service_unit`, a systemd
service by its full name, `mount`, a filesystem by where it is mounted, and
`revision`, the merge commit an image update waits to be applied at
(`findings.model.LookInto`). A finding that names several leaves the field for
the reader to fill. A playbook with an optional input the finding does not
fill is not offered, since left to its default it reads what it picks (the
host's newest pull) rather than what the finding is about. The form still
validates every input and a run still goes through the canonical capability.

### Applying each head

A playbook whose sidecar says `previews_head` reaches its machines the way
Argo CD's manual sync does: a diff of each commit, then one press. As a
reading of the repositories or a scan is stored, and as a playbook change is
adopted or rejected, HQ queues a preview of it, as itself, at the head of the
source's default branch, on the hosts it names, once for each head that changes one of its `paths` since the
head it was last previewed at, as the scans of the two list their files
(`automation_heads.preview_heads`). A head not yet scanned waits for its
scan, and the way stands on the head last previewed. The preview is the run in check mode,
so it applies nothing, and it runs the playbook as adopted now, whatever the
commit changes of HQ's playbooks. One playbook of a repository previews each
head: a scan that finds two refuses both, since a head's approval takes its
whole scan ([Adopting the playbooks](#adopting-the-playbooks)). Every run of the playbook, however asked, is filed on
its way at the revision it runs (`automation_heads.head_flow`), so the
newest preview at the head is the one its way reads, and one asked again
after a failed one replaces it. Its way (`automation_heads.HEAD`, on the playbook's record)
stands at Approve while that preview's `host.recap` says a task would change,
or tells nothing of a machine the preview ran on (`host_recap.would_change`,
on Ansible's counts alone, never on the `changes` a recap may name),
and it is still a preview of the playbook as adopted now
(`automation_verdict.outdated`), and raises a finding until its head is applied or turned down.
That step takes one press, `automation.run.apply` of the newest preview, which
its page, its row in Notifications and an agent's held request each are. It queues
the same playbook as adopted then, on the same machines with the same inputs,
acting, once for that preview, as AWX runs a check job's template. An apply that
ended without succeeding is spent (`automation_runs.spent`): the way stands at
Apply, the same press is offered once more, on its row, its page and that run's page
(`automation_heads.again`), and it does all the approval did, the adoption and
the release after it included. A second press is told from a repeat of the first
by that run alone: while it is under way or once it succeeded, the press is
refused, and once it is spent the press queues another. A preview
that found nothing to change, that a newer one replaced, or whose playbook was
adopted anew since is refused, wherever it is drawn or asked; one that could
not tell is offered. The preview's page draws what each machine would change,
and so does a held apply's, beside the commits it brings since the playbook
last succeeded there (`automation_heads.commits_applied`). The way's own page
says the same at every step and once it ended (`workflow_pages`): what its
newest run to state a `host.recap` (the preview, then the apply) changes on each
machine (`host_recap.changed_on`), each change the playbook names, then the files
and the steps Ansible's output shows beside them (`run_preview.Touch`), by path
and name alone, never a file's lines. The way is called by its playbook, then the
commit it brings and how many more came with it (`automation_heads.brings`), so
two playbooks one commit moves read apart.

HQ asks for that preview by itself only where it can vouch for the head
(`head_moves.judged`): each move of the branch to it, back to a commit a run of
the playbook started at, merged a pull request, by the GitHub account of an
active person who may run the playbook or as work of HQ's own such a person
decided. The moves are GitHub's own activity list, read with the repository
(`RepositoryRecord.moves`), never what an event told, which only asks for the
read. Any other head, by a push, an app's or a stranger's merge, or a list with a
gap, one that ends too soon or one GitHub refused, runs nothing: its way stands
at Preview approval, says who moved the branch and why that waits, and takes one press,
`automation.preview.start`. That is judged once per change of what it is read from, for every page and
finding that asks (`automation_heads.judgments`). A head whose read is under way raises nothing and is
judged as that read is stored. The same press asks again for a preview that
failed. Beside either press, and an apply's, a link to the git host shows what
changed (`head_moves.compared`). The rule stands where every run is queued
(`head_moves.vouch`), so an agent's run at such a head is refused until a person
approves it.

`automation.run.reject`, beside it, turns that preview down with a reason, and
an agent may press it on any preview that waits, since only applying needs a
person. The offer is stored then as the request it is, an `ApprovalRequest` of
the apply that HQ asked, rejected (`approvals.turn_down`), so the two decisions
read, audit and refuse alike, and rejecting an agent's held apply turns the head
down the same way. From then on the way ends at Approve, saying who and why;
nothing raises it, HQ previews the head no more, each request held there is
answered rejected, and an apply of any preview of that head is refused in those
words where it is authorized (`head_rejection.rejection`), until a newer head
is previewed. A reject and an apply asked at once are each a capability's one
transaction, so whichever commits first refuses the other. A person may still run
the playbook itself at that commit. The note on an agent's own held request is
told to that agent alone, so the way then says only who.

A preview is applied with no press of its own only for one path of a machine's
firewall changed in HQ (`firewall.path.set`, `firewall.path.remove`). The
controller commits that path's lines alone and refuses a path that is no longer
what the asker saw. The preview of that head then has to say this change and
nothing more (`firewall_setup.waits_because`): a person pressed or approved it,
its machine is told of and so is every other the recap names (one it does not
name was not played, since Ansible's recap lists every host with a task that
ended), only this one changes and only by this path, the
machines have the list that person saw, the head's differs in this change
alone, and no other run that changes a machine, such as a rollback, was asked
meanwhile. HQ decides that once, as the preview ends, and applies a save at
most once: never again after its apply was cancelled or failed, nor after a
preview of it was rejected; a person's own press may apply it once more. What HQ cannot tell waits, with the reason on the
change's Approve step. Where the preview finds the machine in sync, nothing is
applied, and a path that is no longer as it was saved is told as undone.

A change HQ merges in git and a server then takes up, a firewall path or a
published site, shares one way back (`change_flow.Landed`). Until a worker
starts to apply it, its page offers Undo, the same press it offers once it
ended (`SequenceSpec.takes_back`). Pressed then, it is a step of the change
itself: it cancels what HQ queued to apply it, saves the file as it was, and the
change ends there, since no machine ever had it. A path can be taken back until
its apply is claimed, and a site while its server's Caddy files wait for
approval, or was approved and is not yet loaded; the server's own load is then
what waits for that approval. Any other change of the same thing waits until
the one under way is over (`sequences.one_at_a_time`). A change whose preview
nobody can apply, since its playbook was adopted anew or a newer head took its
place, waits on the next preview, and stalls where none comes, as a site does
whose DNS work HQ never queued. Either frees the path or the name.

The apply is the save's next step, so an agent's change
takes one approval and runs while its approver may still run the playbook
(`security.consenter`). A workflow asks for this by what it declares
(`SequenceSpec.on_preview`), and one whose steps run on another's instance
names it (`SequenceSpec.beside`), so the two are one row and end together.

The press approves the release of the commit's apps too, where the playbook sets
up what they stand on (`app_release_runs.sets_up_apps`: its `paths` take a file
in the folder of an app its repository holds) and the commit is of a repository that holds apps and some machine has one to release, or one HQ
cannot tell of (`app_release_runs.release_of`). Those are the machines the
setup reaches (`app_release_runs.released_after`), whichever machine its playbook runs on. The release is a second run,
of the one playbook that applies app updates, as the approval's adoption leaves
it, and it is the way's last step, Release; a commit with nothing to release has no such step. What it
releases, on which machines, and what that interrupts is said beside the press
(`app_update_approval.release_said`): on the way's page, the preview's, the
held request's card and the row in Notifications.

The press adopts what the commit changes of HQ's own playbooks too, as one
merge takes one approval (`automation_adoption.adopting`): every change of the
commit's newest scan that waits and HQ can adopt. What that lets a run do more
is said in the attention tone, right after what the machines change, and
otherwise how many playbooks change is said last
(`app_update_approval.applies_said`). The approval binds the scan by its id and
by the digest of the catalog it leaves, so a later scan, a rejection or another
adoption stales it. Once the run succeeds the way's Adopt step follows, before
Release: the release is queued as part of the adoption, under the playbook it
leaves and ahead of the reads it asks for (`app_release_runs.after_setup`). An
apply that failed adopts nothing, and one that began keeps its preview, so
adopting a head never previews it again. A head that leaves nothing to apply on
the machines stops at Adopt instead, one press on a row named by the commit, and
so does one whose apply adopted nothing. Adopt on the Playbooks page takes the
same scan at any step.

The press approves the Caddy files that wait on each server of the commit's
repository too, by the name [their server](Deployment.md#sites-from-git) waits
for. The sites declare that
(`SequenceSpec.with_setup`, `setup_sites.SITES`), so the playbooks know nothing
of them. What waits then decides, never the commit's list of files. The names
of those servers are said beside the press, and the files are in the preview's
**Diff**. Each server loads its folder after the release, and the way's last
step, Caddy files, holds it open until every load ended. While a setup waits,
the files have no press of their own (`site_publish.BY_ITSELF`), and a load HQ
asks for by itself only compares them (`PublishAsked.compares`), so a site
that is only added is loaded after the setup as well. Where the setup goes
unapplied, HQ asks for the load again. An approver needs the capability of
each, and a press or a call that names other files than those that wait is
refused.

The approval binds the preview and its commit, both playbooks as adopted, the
machines of each, each server's Caddy files by name, and each commit the release applies, by app and machine.
Any of them moving before the press stales the request. After it, the run
hands the release on as approved (`Flow.hands`), and `APPLY.then` queues it
once that run succeeds (`app_release_runs.after_setup`), as its requester and
approver. The way stops there, its reason on the Release step and nothing
released, where:

- the setup did not succeed, which its own step shows;
- either playbook was adopted anew, but by this approval;
- the adoption it named was refused, which the Adopt step then waits for;
- the release would apply a commit the approval did not name;
- whoever asked or approved may no longer run the release.

A release that failed or was refused raises the way's finding until a later
run leaves none of its commits to apply (`released_since`), and an apply that
failed until a later run of the playbook at that head succeeds. The way stays
open for that run (`StepSpec.retried`), and ends as it was last said once a
preview of another head replaces it (`automation_heads.previewing`). A head
nobody approved by then ends superseded, linked to the one that took its place,
and a request held there is settled stale; one whose apply runs ends as that does.

A request that would apply a head is held in that head's workflow, whichever
command asks (`Change.flow`): the preview's apply, or a run of the playbook at
that revision. Once one of them runs, or a person's own run there does, the
head needs none (`SequenceSpec.needs`), and each other request is settled
stale (`approvals.overtake`). Its security properties: HQ asks by itself
only for previews, of heads people it knows merged; an apply is a person's press, or an agent's held for one,
and it runs only the playbook that was previewed, and after it only the release
that press named; what HQ's worker runs is the playbook as adopted, its hosts,
privilege and inputs included, whatever the head changes, so a change to it runs
nowhere before an adoption, and no adoption is made but by a person; the person
who approves an apply that adopts holds both capabilities, applying and
adopting, and one who lacks the second is refused, never given a narrower
approval; what is adopted is the catalog whose digest that person was shown; the
revision a
preview names is judged on the host, by whatever the playbook runs there, so a
playbook that previews each head must refuse there a commit it does not trust.

### Checking a repository of playbooks

A repository of playbooks checks its own checkout with the code HQ's adoption
runs, as a client's linter is the server's own validator (`kubectl apply
--dry-run=server`): the worker's scan (`hq_runner.catalog.read`) reads it as
its next commit would hold it, every file git would commit, and HQ's judgment
(`automation_adoption.refusals`) names every reason it would refuse the commit
or one of its playbooks, all but the signature, which GitHub says of a pushed
commit alone. It runs in the worker's environment, the runner group with the
collections it ships, from a checkout of HQ at the commit the repository
targets, `main` for one HQ deploys:

```sh
mise run playbooks:check <checkout>
```

It exits 1 with each reason, worded as the Playbooks page says it, so a
commit HQ would refuse fails the repository's CI before it merges.

### Workflow instances

A workflow HQ declares (`sequences.SequenceSpec`) has instances, each named
`<workflow>:<key>`: an update by its identity, a certificate by its record, a
finding a run is pressed from by the finding's key. Each time through one is a
`WorkflowInstance` row, opened as the first work is asked in it
(`instance_rows.opened`), which says the finding it was started from, who
asked, what it changes and what it acts on for good. One instance of a workflow
and key is open at a time. While it is open its name, unless a finding gave it
one, and its steps are read live, so it is never called by a step it has left
(`SequenceSpec.live`); it ends when its own steps do, where the fact that ends
it arrives (`instance_rows.close_ended`), and keeps both as they were last said, with how
it ended (`ended_as`, a `WorkflowEnd`), which no reader works out from its steps. Runs lists
the instances its reader may be told of, open ones first (`sequence_reads.list_instances`, the
`workflow_runs` resource), and with `everything=true` the jobs and operations behind them (`work`). Its page is at its id, so the address
an approval opened is the whole workflow's for good. A record that is its own
instance (a unit, a certificate, a deploy) has its record's page.

An operation or a held request is a step of one instance at most, which its
own row names (`OperationRequest.instance`, `ApprovalRequest.instance`):
`resource_operations.enqueue` writes an operation's as it is queued, and
`approvals.hold_for_approval` a held request's, so a request waiting for a
person belongs to its instance before anyone decides it, and its approved
replay goes where it was. Where several workflows take the same work
(`instances.one_flow`), it is a step of the one that carries it furthest, and
a finding it was started from is kept on that instance.

The instance comes from HQ, never from what an asker sends. The capability
runner works it out once per call (`instances.filed_for`) and carries it in
the call's consent:

- A call names its instance in the envelope every door shares (`instance`,
  `call_envelope.InstanceName`): a link HQ built (`SequenceSpec.press_url`,
  the one builder of a step's press link) carries it as `flow`, and an
  agent sends the `instance` the `sequences` read names, whose `press.call` is
  the whole call. The command page opens holding what that instance knows of
  the press (a finding's machines and inputs, the record it acts on), and the
  runner files the call there only while that instance offers that exact
  press to that caller now: an offer (`integration_specs.Offer`) states the
  command its route runs and what it runs on, one that states nothing cannot
  be made, and a call that differs in either is refused, as a forged or
  stale instance is.
- A call that names none is filed under the one instance of each workflow
  taking the press that offers that exact call to its asker, and under none
  where several do.
- A press a workflow's step takes (`StepSpec.takes`) is drawn and accepted
  only where an instance offers it (`instances.unoffered`, asked by the one
  refusal every drawn press and every call reads), on a record's page as on
  its row; elsewhere it is the refused press, in the words of the step that
  takes it. Its command page opened with no link is refused, saying where to
  start.

A filing grants nothing: who may make the call, and whether it waits for a
person, are decided as for any call.

Notifications, the dashboard and an agent read each instance as one row
(`instances.py`), from the first press or ask a person or their agent filed
in it to its end, then how it ended for fifteen minutes (`OUTCOME_SHOWN`),
dismissable like any row that is not a decision. An instance ends once
every step is done, or once one failed that no press of the person's takes
on. A finding a domain raises of an instance (`Finding.instance`) is its
row, carrying the instance's held requests and the work under way as
evidence; an instance no domain raises a finding of is drawn from its way,
and one whose subject is gone from the work filed in it. A held request that is the
press of no instance is filed as one of its own, of `change` (`change_flow`):
its approval, then the work its call queued. Each held request is on the
queue once, and its decisions are offered on the row it is evidence on to
each reader who may see it (`notification_sources.readable_by`).

A workflow says what a subject is in one function, `SequenceSpec.subject`,
from what it is handed (`sequences.Filed`): the instance's key, its open row
with the work in it, the held request its reader may read and the one record
it is of. A list calls it for each open row and each of the workflow's records
(`SequenceSpec.records`), and one instance is read by calling it once with
that instance's own (`SequenceSpec.subject_of`), so filing work costs the same
however many workflows are open.

A workflow is handed held requests one way, by its reader
(`SequenceSpec.now`): those `held_answer` says that reader may read, and none
where no reader is named. So the `sequences` read, a record's page and a run's
page say no more of a request than the `approvals` read does: an instance
that stands only on a request its reader may not read is not listed and
answers not found, and any other shows its step without the request.

### Running a playbook

Each adopted playbook is run through a command of its own,
`automation.<id>.run` (`hq/platform/application/automation_runs.py`), so a
grant or a rule names the procedures it allows one by one. Its effect is the
playbook's: a read runs under `read`, and a change or a destructive one needs
`manage_infrastructure` and waits for a person's approval every time an agent
asks. No agent rule allows such a run (`waits=every_call`), so
the Agents page offers none, while a person's own Run in the browser is their
consent and queues at once. A run passes the
one capability checkpoint like any command (authority, retry key, validation,
pause, approval) and queues an operation for the automation worker; nothing
runs in the request, and the controller never claims one. How the worker
holds its lease and reports: [The controller](#the-controller).

Whether a run can be made now is one verdict,
`automation_verdict.runnable`, asked by the run command's `change`: its
machines and the logins that reach them, the playbook as adopted and
enabled, and a worker that will take it. A busy playbook or machine refuses
nothing: the run waits its turn, below. Its press asks it as it
is drawn, its held request as it is asked, its Approve as it is drawn and the
run as it is queued, under the record's lock, so none offers what the next
refuses. It only withholds: authority stays with the runner.

The command takes `hosts` (machines by their name in HQ), `parameters` (the
playbook's input type), an optional `correlation` (up to 200 printable
characters, no space or comma, kept with the run so an investigation can find
it on Runs or in the `work` list), `reason` and `check`, which makes the run
a preview ([Previewing a run](#previewing-a-run)).
Anything else is refused, inside the parameters too. Each host resolves to a
machine `machine_catalog()` knows, by its name or an alias, and is held to
`admits`. The operation's `input` carries `operation`, `revision`,
`parameters` as validated, `hosts` as resolved and `correlation`, and
`check` on a preview alone; the web
process holds no SSH user, key or host key, which stay in the connections
document the worker reads. Each resolved host is also an `OperationHost` row
written in the same transaction, as is each machine only a delegated task
reaches (`delegated`), so a machine's runs, and the turn each waits
for, are one indexed query. A run pressed from a finding is likewise
a step of that finding's way: the finding its link names
(`SequenceSpec.press_url`), or, asked with no link, the one finding its asker
sees offering that run on those machines, and none where several do
([Workflow instances](#workflow-instances)).

Each procedure has one record, of kind `automation.operation`, written when a
run is first asked for and pinned to the playbook at every ask. Its spec is the
playbook as data, its inputs standing as its schema's digest. While the
adopted catalog names the procedure, its record lives on the procedure's
command page and offers no hand edit or removal (`ProviderSpec.sourced`); once
the catalog drops it, the record is back on its own page with its removal.

Runs of one playbook queue side by side (`resource_operations.enqueue`):

- The same asker asking for the same again (playbook, revision, machines, mode
  and inputs), as the same step of a workflow or of none, is answered with that
  run while it waits, `queued: false`. Any other ask queues another.
- HQ's own ask replaces the run HQ left waiting for the same playbook, machines
  and mode in the same workflow, or in none, which ends cancelled. Nobody's ask
  ends a run a person or an agent asked for.
- An apply is queued once for its preview. One that ended before a worker took
  it changed nothing, so the preview can be applied again.

A run nothing has claimed, a playbook's or work the
controller takes, is cancelled through `automation.run.cancel`, by its
`operation.id`: a person cancels any run they have the authority to ask
for, from its row on Runs, its own page or its approval's card, and an
agent only a run it asked
for, another's reading as no run at all. A claimed run is left to its
worker, and to its lease: cancelling one whose lease ran out answers it as that
ended it, or cancels it where it was put back to wait. A
held run is measured against the playbook as adopted, its parameters as
validated and its hosts as they resolve then (`CapabilitySpec.change`). So a
new revision, a parameter that validates to another value, or a host that now
resolves elsewhere stales the approval. Its card reads that baseline back
(`playbook_about.run_preview`, its command's `shown`): the
machines, whether it previews, the inputs by their form's labels, what it
does, its access and the adopted commit, so a person approves what applying
it runs. Once its subject moved, its card offers no Approve and says so
(`approvals.offers`). While a scan that changes its playbook waits, its card
and its held answer say adopting it ends the request (its command's `ends`,
`automation_sources.waiting_changes`), and the scan's audit entry and the
Playbooks page list each held run adopting ends. The playbook's command page,
its `playbooks` read and its notes in `describe_capabilities` name the
readings it declares, and a run's page names each one it has not stated, "Not
stated" once it ended.

### Previewing a run

Every adopted playbook previews through its own command: `check` true on
`automation.<id>.run` runs it in Ansible's check mode, and the worker passes
`--check` for the `check` its claim carries (`hq_runner/ansible.py`).
`automation_runs.queue_run` is the one place a run's `input` takes `check`,
for a person's or an agent's ask and for the app-update approval alike. A
preview is a field of the run, never a command of its own, as AWX makes check
a run's job type that the same execute role launches and ansible-playbook
makes it a flag on the same playbook: one grant, one approval and one code
path, so a preview cannot be allowed where its run is refused.

`check` is marked `command_fields.Previews`, so the command's form asks no
confirmation of a change while it is ticked and its button says the
command's `preview` variant. The form decides that from the posted value; the
page's script only sets the confirmation aside as the box is ticked.

A preview runs through the playbook's own privilege login, the apply's. Check
mode is no sandbox: a module that supports it reports what it would change and
changes nothing, one that does not is skipped, and a task that declares
`check_mode: false` (a precondition asking `sudo -n -l`, a read of the
journal) runs as it would in the apply. Its security properties follow from
that:

- A preview never exceeds its run. It is the run's command, so the grant, an
  agent rule, the pause and an agent's block refuse it where they refuse the
  run, and its login is the run's profile, so no task of it holds any access
  the apply does not.
- Its approval is the run's. A preview of a change waits for a person when an
  agent asks, as the apply does, since its `check_mode: false` tasks act with
  the apply's access; a read previews on the grant alone.
- An approval of a preview applies only a preview. `check` is part of what a
  held run is measured against (`automation_runs.running`), so approving
  it never queues a run that acts.
- What a preview may do on a machine is what its tasks marked
  `check_mode: false` do, and nothing a caller sends adds one. Those tasks are in
  files an adoption reviewed, except in a playbook that runs its repository at
  the commit named: there they run that commit's own code, with the playbook's
  access, which is why HQ previews a head by itself only where it can vouch for
  it ([Applying each head](#applying-each-head)).
- A preview is a step of no update, so nothing follows it and one counts as
  no apply.

A queued run is stored, then announced: once its transaction commits, HQ
rings the automation worker's doorbell (`cadence.ask(doorbell="automation")`),
a file named `automation-doorbell` beside the controller's, which starts the
worker on the host. It says only that a run waits; the worker claims it over
the bridge, so a forged or replayed ring starts a worker that finds nothing.
A refused run, or an ask answered with a run already queued, rings nothing.
A machine that has just started holds no token for the worker's grant, so a
worker started then ends with nothing failed, and the controller pass that
places the token rings the same doorbell (`Controller.deliver`).

A server's publish (`caddy.route:publish`) is in the same queue
(`models.TAKES_ITS_TURN`), since a release of the server's apps locks the
receiver out. It and a run wait for each other only where both change the
machine: a preview, or a playbook that only reads, holds up no publish and
waits for none. Publishes of one server go one after another, so an approval
pressed while HQ has the server load its folder again by itself runs once that
load ends. Until that load says something of the files, the approval before
it still waits and is still offered.

A queued run waits its turn (`automation_verdict.waits_its_turn`): while a
claimed run, or one queued before it, shares its playbook or one of its
machines, a machine its playbook delegates to included
(`OperationHost.delegated`). The oldest goes first, whoever asked, and a run
whose agent is paused or blocked neither starts nor holds another's. Its note
on every surface names the run it is behind, as does any queued work of the playbook
worker's while it is at a run (`waits_for_worker`), since it does one at a time. As a run ends while another waits,
HQ rings what takes it (`resource_operations.ring_next_run`), since the host
asks which profiles have work once a pass. The security properties:

- Two claimed runs never share a playbook or a machine. The turn is part of the
  claim's own query, read and written in one write transaction, and the
  database keeps one claimed run per playbook
  (`one_active_operation_per_resource_action`).
- A waiting run is held to the revision, inputs and machines it was asked with.
  As it is claimed (`run_overtaken`), one whose playbook was adopted at another
  revision since, or whose asker may not run it any more, ends refused.

### Approving an app update

One press of `app_update.approve` (`hq/platform/application/app_update_approval.py`)
merges an app update's pull request at the head commit the person reviewed,
then applies the merge where the app runs. The command names the repository, the number and that head. The
handler resolves the one adopted playbook whose `fixes` the
image-update finding and takes a `revision` input. It refuses none, and more
than one, naming them, since HQ never picks. It also refuses a caller that the
playbook's own run command would refuse (its authority, and an agent rule that
denies it), a head that moved, an update open against any branch but the
repository's default, an update whose diff GitHub did not give,
checks that are not passing, an approval at that head that is merging,
applying or merged, and what would refuse the apply it leads to
(`runnable`), which its press asks too as it is drawn. Otherwise it writes the `github.pull_request` record at
that head and queues its merge as the person
(`resource_operations.request_step`), handing on the apply: the playbook on each
machine the update's containers run on (`applied_on`, which approval and apply
both read, since the playbook releases every app of the machine it runs on and
answers ok, with nothing changed, for a commit that moves only another
machine's). The pull
request's diff and its checks are the review; nothing runs on a host before
the merge.

What follows a step is declared on the step, by the action of its work
(`StepSpec.then`), and `follow` asks it as a worker claims that work and again
once it ends, however it ended (`resource_operations.end`). What the work hands on is held by its
instance, by that work's id (`Flow.hands`, `instance_rows.handed`), so a later
press changes nothing an earlier one fixed. A merge GitHub refused is asked again by the next approval at the
same head, and the controller reads the pull request and refuses a merge in
a repository HQ's update plan does not name (`not_planned`), from a fork
(`from_fork`) or into any branch but the default (`not_default_branch`). The controller's settle of
the merge with its commit queues the apply, that commit as its `revision`, as
the merge's requester and approver (`automation_runs.queue_follow_up`),
refused once they may no longer run the playbook, by what their role grants
now (`security.held_now`).

A run of a playbook whose `effect` changes something asks, as it ends, for all
HQ reads through the machines it ran on (`automation_runs.read_moved`): each
connection that opens one of them or whose endpoint is on one, probed with it,
and on HQ's own host what its controller reads there and the host's containers
(`connections.reach.read_through`). So a container's event asks nothing while
such a run is claimed there: it is stored, and reads as read once the run's own
ask is answered. One that failed or was cancelled once begun
asks too, since it may have moved something; a preview and a playbook that
reads ask nothing. A read never starts a run that changes a machine, so no ask
leads to another.

An apply is a GitHub deployment on each machine it runs on
(`app_release_runs`). As its run is claimed, the apply step asks for
one, and as it ends, for how it ended: each
writes the `github.deployment` record of the repository and the machine (the
commit, the run, the state `in_progress`, `success` or `failure`, and the
run's page) as the run's requester and approver
(`infrastructure.save_carried`), and queues its reconcile once per change
(`queue_carried`). The controller finds the deployment of that commit to the
environment named for the machine whose payload names the run, makes one
where none does, and posts the state unless its newest status says it,
under a token for that repository with Deployments write alone. Its
reconcile is automatic, so a state written while the last one was under
way is asked again. The record is the ask: how each deployment stands is
GitHub's `deployment_status` event, told as it arrives, else the
repository's reading, which the apply step draws as its parts, each linking
GitHub's deployments to that environment. An update's card keeps each
step's newest attempt, failed or not, until a newer one replaces it.
Every operation of an update is filed under its identity
(`app_update_approval.update_id`) as HQ
queues it (`resource_operations.enqueue`): the app, its repository
and what it moves to, the pin as written or, where it moves no pin, the
commit that brings it. It reads the same before the merge and after, whoever
merged it, and an unrelated commit leaves it alone, so the card finds each
step by it in one indexed query. An asker's own `correlation` is never read
there, so no run an asker correlates becomes a step. The merge hands on
the playbook's id, its adopted revision and its machines. A run's own page leads back to the workflow
it is a step of (`run_pages.workflow_for`), one per pull request an apply
merged (`UpdateState.way`), however many containers it moves. Each step's
result says what it queued, or why nothing was. An agent's call waits for a person every
time. Its approval is measured against the head, every pin before and after,
what the new pins fix and bring, and the apply, so a moved head, a changed pin
or a new adoption stales it.

Every update of a running image has one state, `app_updates.update_state`,
which the finding and the container page both draw: its words ("<container>
has an update, <move>", the move from the pull request's pin, else the default
branch's, else the held branch's), its one action, and the reason there is
none. A pull request open is Approve, through `approval_of`: the standing of
the newest preview or merge at the head once one is asked, the reason the
press would be refused now, or the sentence saying what the press does. A pin the default branch's head holds that the container does
not run (the repository record's `compose_images`) is Apply, which queues the
playbook at that head on the machines the app runs on (`app_update.apply`, through
`apply_of`). A branch Renovate holds with no pull request for the image the
container runs (an upgrade of a branch of the last dependency run that ended
`ok`, `app_updates.held_of`), its target that upgrade's tag and digest, is
Create PR (`app_update.open`, `app_update_open.py`): it asks a dependency run
of that one repository, naming the held branch as Renovate's
`checkedBranches`, and its card follows the run's outcome, which names the
pull request the run opened. For a container a repository manages, nothing
else is an update: a release Renovate's rules hold back has no state, raises
nothing and counts nowhere. Where Renovate offers more than one, the card
takes the lowest version (`app_updates.first_step`). The registry's reading
vets that target, and a change of its tags asks the managing repository's run
(`dependency_updates.ring_runs`), as a push to its default branch does while
such a pull request is open (`dependency_updates.ring_pushed`). A repository that holds the app's directory but
not the file the container runs from says so, and a container no repository
holds keeps the upgrade plan's steps by hand. While something holds the press
back, the card draws it unusable with that reason and the finding names the
reason as its one step: a machine the playbook does not run on, or that
states the apps it releases and not this one (another playbook
releases it), is refused by Approve and Apply at their own boundary
(`applied_on`), which their presses ask before they are drawn
(their `change`). The update's way from
its pull request to its health check is one declared sequence
(`app_update_flow.UPDATE`, through `sequences.SequenceSpec`), each step read
from the one record that holds it; the card's steps, the line it leads with
and the `sequences` resource's answer for the key an `app_updates` record
names are that one value. HQ's deploy is another (`deploy_flow.DEPLOYS`),
and a certificate's renewal a third (`certificate_renewal.RENEWALS`), which
waits for the window its declaration names (`Read.until`) and is the person's
to ask for once that opens: each declaration names its subjects by their
keys, read once for every reader, the read set its page follows while a step
works, a step's stall (`stalls_after`) and the finding a subject raises while
it stands at a step (`finds`), on the node the map holds its record on,
offering the press the step takes. One whose subjects are records draws on its
record's page, declares the finding a failed step raises where the step names
none, so a load refuses one that leaves a failure unsaid, and names the reasons
of the record's own faults its way explains (`explains`): while it stands at a
step those read as its step, and a fault it does not explain is the record's
own finding. While a step HQ queued works, or once it
applied and until a reading of the containers since says they still run an
older pin, the update asks nothing of anyone and raises no finding
(`Sequence.at_work`, of the update's way). A step that is a playbook's run is said as the run
says it (`work_runs.standing_of`): while it works, its card follows the run
through the live stream and links to its page, and once it ends the card keeps how it went, linked to the run. A preview or an
apply that ended badly names the step it stopped on and what it said, and an
apply names each app its machine did not release, in the tone the `apps.pull`
reading declares for that app's result. The applier states two readings of
each machine, each record read through its model (`AppRelease`,
`PullReceipt`): `apps.receipt`, the machine's last pull beside the revision
asked (`{revision, last_attempt, ok}`, a preview's too, `unit_result`,
how the pull's unit ended in systemd's word, where it says, and `releases`,
the apps the machine releases: without it HQ does not know them, and holds
nothing back for it), and `apps.pull`, what
each app runs once that pull is of the revision asked (`{project, result,
health, changed}`). An apply stands applied, and its machine's GitHub
deployment a success, only where that machine's receipt is `ok` and its unit did
not fail: one that failed after every app released says both, and each app stays
released. A pull that released this update's apps and failed for one beside them
fails its run and the machine's deployment, and leaves this update applied
(`app_releases.released_beside`). A preview says the last pull as attempted, never as applied. An
app released with `changed` false reads as unchanged.

Before it is pressed, Approve says what applying it interrupts while its
containers restart, on the press and in a held request's preview
(`app_update_approval.reached`): each name whose path lands on the
container (`service_list.served_from`), and each name whose record a
connection inside it holds, by the record's facet (a DNS server resolves its
rewrites, a proxy routes its hosts). Both come from `machines.served_by`, which
places each connection's endpoint once (`machines.connections_inside`). A proxy
whose routes HQ holds through a login to its machine is the one container
answering 443 there.

A pull releases every app of its machine that the commit moves, so the update's
page and both held requests also name each other app that is merged and not
applied there, with its release, and what restarting it interrupts, and the row that holds the press names those
apps after the move. A held request is bound to them: one merged on GitHub
after it was asked stales it.

A commit that edits an app without moving its pin is applied the same way, so
each of those requests, and a run of the playbook asked for by itself, is also
bound to every commit the release applies (`app_releases.carried_by`): for each
app the machine states it releases, those that changed its directory since the
revision that machine last released it at, by the parents in the default
branch's `history`, the newest `HISTORY_KEPT` commits HQ reads with the Compose
part. The card links each by its subject. The hardening Fix's approval is bound to them
too, and one landing before its checks pass ends the press unmerged. Where HQ has no released revision, or
one older than that history, the card says the app's commits are unknown.

An app on a machine that waits for a setup is released after it. A machine
waits while that setup goes on to release apps there, or while a commit a
release there would apply changed the `paths` of a playbook that sets up what
the apps stand on (`automation_heads.setup_ahead`), as the scans of it and its
parent read them, and that playbook has neither succeeded with it since nor
previewed nothing to change. Until then Approve, Apply and Fix are each refused
for every app there, by the one rule that says whether an apply may be asked
(`app_update_approval._approval`). The app's page says so and links the setup,
whose row is the one row for them all. A pull request that changes such a setup
itself is approved as any is, and its merge queues no release: the setup's apply
goes on to it, and the update's Apply step then reads that run
(`app_release_runs.setups_of`). Where the setup's preview finds nothing to
change there is no apply to approve, so once no setup the merge changes is left
to apply, that preview queues the release the merge's own approval handed on
(`app_release_runs.after_setup`). The approval says which setups its release
follows and is bound to them (`app_update_approval.releasing`): one adopted or
dropped before it is decided stales it, and one that is so between a Fix and
its merge ends the Fix unmerged. A setup whose apply failed still holds
them, and one that was turned down holds nothing back: its commit then says
"setup not applied" beside the app, on the card, the update's page and its row.
Where a scan or an apply is missing, nothing is said.

An image built on its host is classified once, where its standing is decided
(`containers._built_here`): the machine's copy holds no registry digest, and
the repository's Compose service that runs it declares `build:` (the record's
`compose_images` entry with `build`). No registry is asked for it, the checks
only a published image can meet (a pin, its source, its publisher's
attestations, its tag) do not apply to it, and it reads as built on its host.
Its update is its repository's: any change under `compose/<app>/` is that
app's change, a Dockerfile or a lock file moving no image
(`github_compose.go`'s `appChanges`), so an open pull request that changes
what it is built from is Approve, and what it brings is never called clean,
since no scan reads a build's inputs. Once merged, it is Apply as any app's is.

An app whose default branch moves no pin is Apply while a file its release reads
differs between the head and the revision its machine last released it at
(`app_releases.brought_by`): a file of its folder, less its Markdown and what the
`paths` of a setup take, which that setup applies. The two are compared by the
files their scans hold, so it waits for the head's scan and reads GitHub no more
than before. No version moves, so it reads "Settings changed" (`Move.said`), its
card lists the commits and the files, and it answers no advisory of the image. What a release under way applies
already raises nothing (`app_release_runs.under_way`). The revision is
the `revision` of the newest run on the machine, however it ended, whose
`apps.pull` reading has every service of the app with `result` "ok"
(`app_release_runs.applied_at`).

Its security properties:

- Approve merges only what the card shows: Renovate's own change to the apps
  it names. An update is offered it only when its author is the reading's
  `updater` and its head lives in the repository itself, every file it
  changes lies under `compose/<app>/` of an app it names, and HQ read as many
  files as GitHub says it changes (`app_update_approval._unreviewed`).
  Anything else reads "Review it on GitHub".
- The review is the pull request's: its diff and its checks. Nothing runs on
  a host before the merge, and only a merge that is a step of an update
  queues an apply, of what its approval handed on.
- No new merge rights. The merge goes through the same controller action,
  token and `Consent.require` as every queued operation; the consent is the
  press's, and the approval it is keyed to.
- The follow-ups were fixed at approval. The merge's pull request and head
  are its record's, and the apply's playbook, revision and machines are held
  under the merge's own id by its instance. The only value taken later is GitHub's merge commit,
  which must be 40 hex and must pass the playbook's own input type.
- The merge reports the commit it was made onto. Where that brings a released
  app a commit the approval did not name, or GitHub did not say it, nothing is
  applied: the update says so, and its Apply is a new approval that names it.
- Each runs as the approver and never exceeds them. Each step is asked as
  the requester of the one before, keyed to its approval
  (`attribution.own_operation` rebinds an operation only to its own
  requester). Their authority to run the playbook was checked at the press.
  The pause and an agent's block still stop it at the claim.
- Each runs once. The merge is keyed per head and the apply per merge commit
  (`<playbook>:<commit>`), so a replayed report or settle queues nothing.
- Nothing the person did not approve runs. A playbook adopted since the
  approval, or a record that no longer pins it, runs nothing, and the merge
  says why.
- Every check a run passes still applies: a worker must take runs, its turn
  must come (`waits_its_turn`), and each machine needs a login (`reached`). A refused merge (`head_moved`, `checks_failing`, `checks_pending`) queues
  no run.

A container's hardening finding offers Fix (`container.hardening.apply`,
`app_update_open.py`), the one press that carries the change to the running
container: it proposes the Compose edit as a pull request from a branch of
HQ's own, and is that update's approval. Once a stored reading of the
repository, which a check's end on GitHub makes due, holds every check on the
commit HQ made passed, the sweep queues the merge as the person who pressed
Fix, and the apply follows as above. A head that moved since stops
it, said on the update's Approve step. Its security properties are that
module's.

The controller commits only an edit HQ could have written, whatever the web
process asks. `hq/domains/control_plane/compose_keys.py` declares the one text
each key is set in and the keys that are removed, HQ's declaration and the
controller both hold a proposal to it through the bridge contract, and a check's
example whose fix is written any other way fails `test_standards`. A capability,
a security option or an image must also be one the service's own file holds
(`controller/providers/compose_powers.go`). A mount is only ever made read-only,
named by its path in the container, and keeps the source its file gives it
(`controller/providers/compose_mounts.go`).

HQ opens each change to git as its GitHub App, and the person who decided it merges
it [as themselves](Single-Sign-On.md#your-github-account).
Every change HQ makes in git, that proposal, a merge, a site's line or a firewall's
path, says what it changes, why, who asked and approved, and its workflow's address in
HQ. `landings.landing_body` composes it as the work is claimed, from what the
kind's `ProviderSpec.lands` names, and the controller uses it whole as the pull
request's description and the commit's message. A value in it is data: it stands
in a code span, which GitHub formats nothing within, and what would open a
mention, a reference or an address is also split by a space of no width, since a
commit's message is no Markdown.

The press is the update finding's one remedy and the container page's Upgrade
band, beside the pull request it reviews. The merge's `input` holds the head,
so the band reads how the approval at that head stands (merging,
applying, applied, or where it stopped and why), and the run's page names the pull request it
applies. A playbook that `fixes` a finding but needs an input of its own (this
one's `revision`) is never offered from the finding as a plain run
(`findings.derived._playbooks`): only the press that supplies the input asks for it.

### The automation worker

`hq_runner/` is the worker that claims a run (`automation.operation:run`) and
runs it. It imports nothing of HQ, ships in an image of its own (the web image
holds neither it nor ansible-runner, its `runner` dependency group), and talks
to HQ only over the bridge socket, trusted as the controller trusts it. Its
image ships the bridge contract, which it reads each bound of a report and each
shape it checks a connection by from (`hq_runner/contract.py`). `python
-m hq_runner` claims runs one pass at a time until none is left, then exits.
Its environment names everything it reads, each as an `HQ_AUTOMATION_*`
variable (`hq_runner/__main__.py`), since on the host "runner" is the Actions
runner's word. Those are the privilege profile whose logins it holds, the
bridge socket, the journal, the connections document, the ssh directory, and
the scratch space each pass works in. They
also name the repository its playbooks come from, whose root is an Ansible
project, and the file holding the token that repository is fetched with.
Nothing in a claim names any of them.

HQ knows each profile's worker is there by its host's ask and its claims.
Before it starts any worker, `hq-host automation` asks which profiles have a
queued run or scan (`hq-controller waiting`, answered by
`controller.waiting_profiles` from the claim's own selection), and starts only
those. The ask and each claim record each profile's arrival
(`cadence.note_automation`), so an idle host still counts its workers as
seen, and never as the controller. One never seen, or not seen within two of its timer's floors
while it holds no run's lease, is absent (`cadence.automation_standing`).
While the read profile's is absent no scan is asked for; while any profile's
is, each run of that profile is refused with the reason, one already waiting
reads "Not started" and waits until the worker returns, and the finding
`automation-worker-absent` says how to set it up, once for the read profile's, whose absence is every other's. The
Playbooks page and the HQ page's Jobs section show each profile's worker,
whether it reports, its last claim and the machines its logins reach
(`automation_workers.profile_workers`).

What runs is the procedure its claim names, at the claim's reviewed revision
(`hq_runner/procedures.py`). Each pass fetches that one commit into a fresh
directory of its scratch space (`git fetch --depth 1` by the commit's id, then
a detached checkout). It runs only once the checkout's `HEAD` is that commit,
so an id that names a tag or any other object is refused. Git reads no
configuration but the worker's own, set through its environment: no system or
global file, no hooks, https alone, every received object checked, and the
token as an `http.extraHeader`, never on its command line. The playbook is the
claim's `spec.playbook`, checked again by the worker: a plain relative `.yml`
path that, once every link is followed, stays inside the checkout.

Each of the run's hosts is reached through one login and nothing else
(`hq_runner/connections.py`). It is the `ssh_transport` connection whose role
is `runner`, whose `machine` is the host's name, and whose `profile` is the
privilege profile the run needs, read from the connections document as the
controller reads it. A playbook that names a privilege runs through that
privilege's login, and one that names none, every read among them, through the
`read` login. So a read and a change never share an account. One account per
privilege profile requires that, since Ansible cannot limit escalation to
certain commands. A connection's ref is its identity's file name, so a
machine's logins are connections of their own, and the controller refuses a
runner connection that names no machine or profile, or a machine and profile
another one names (`controller/connections/document.go`). A host no such login
reaches is refused before anything runs. HQ refuses it earlier, when the run is
asked for. Each scan reports every machine and profile the worker has a login
for, never an address, user or key, and a run is held to the newest scan's
(`playbook_reach.reached`). Every page and read that offers a run or names
where one runs asks the same answer (`playbook_reach.reachable`), so nothing
is offered that the run would refuse. The refusal names the machines, with each missing pair in
`details.missing`. A login added since the last scan is seen after the next
one. That list is the worker's word, so a worker that lies can
only make the early refusal wrong. The worker's own check at the claim still
holds.

#### Whether each machine lets the login in

A login the worker holds can still be refused by the machine, which a scan
cannot see, so HQ asks before a run needs it (`automation_logins`). The pairs
come from the adopted playbooks alone: each playbook plays as its privilege's
profile (`playbook_reach.login_profile`) on every machine it is written for and
every one in its `delegates_to`, where the newest scan says the worker has that
login (`playbook_reach.logins`). Nothing declares them a second time.

HQ's own work "Check logins" (`host_work`) runs daily while every machine lets
each login in and hourly until it does (`automation_logins.next_try`), and at
once after the worker's connections are rendered again or a run that changes a
machine ends. It queues one try per profile,
asked on one of that profile's playbook records, so only the worker lent that
profile's keys claims it (`automation.operation:try-logins`), once for the job
that asks.
The worker tries each named machine's login by its key alone
(`hq_runner/logins.py`): OpenSSH with `-N` and the run's own options, killed
once it says it authenticated. It opens no session, runs no command or shell,
never escalates, and holds no key beyond the ones its runs use. A refused key
is tried once an hour, never in a loop, so a host's ban on failed logins is
never tripped.

The probe lives in the worker because the worker alone holds these keys: no
controller pass is lent a runner transport's identity (`Pass.lends` in
`controller/host/controller.go`), and that invariant is not to change.

What it finds is the `automation.login` reading, one record per machine and
profile, each naming the runner connection it tried, and HQ refuses a record
for a login it did not ask that worker to try. A refused login, while a
playbook still plays as it there, is the `login-refused` finding on its
machine, naming the playbooks it blocks and the `authorized_keys` line to add.
It refuses a run there before it starts (`playbook_reach.reached`, the refused
pairs in `details.refused`), holds an app update's approval, and makes the SSH
connection to that machine read Credential refused, since a connection is only
as good as the weakest login HQ needs of it (`connections.lifecycle`).

A run through the `read` login never escalates. The worker sets
`ansible_become` to false as an extra var, after the run's parameters, so no
parameter can enable it again (`ansible.extravars`). An extra var is the one
place Ansible ranks above everything a project sets. Against the ansible-core
`uv.lock` pins, a play's, block's, task's or role's `become: true`, `become_user` and
`become_method`, and `ansible_become` set in a play's or task's `vars`, by
`set_fact` or by `include_vars`, each escalate past an inventory
`ansible_become=false`, and none escalates past the extra var. The smoke holds
that against the pinned release, with a read that asks to escalate in each of
those ways. The account has no sudo, which is the boundary beneath it. A scan
is the second layer. A read whose plays name escalation anywhere they reach is
a problem of that playbook, so it is never adopted. They reach the playbook, a
file it imports or includes by name, and every file Ansible reads as YAML
(`tasks/`, `handlers/`, `defaults/`, `vars/`, `meta/`) of each role it lists,
includes or depends on. `become: false` and `ansible_become: false` alone
escalate to nothing.

Its login is that connection's address, port and user, its identity file
alone (no agent, no password), and its pinned `known_hosts` with host key
checking on, since ansible-runner turns it off unless told otherwise. The
inventory holds the run's hosts and each machine its procedure delegates to,
and the play is limited to the run's hosts. Each entry says only `ssh`, the
connection's `shell_type` when it carries one, and `hq_login`, the machine's
own name: which of the run's logins it is reached through. The login is
pinned as extra vars (`ansible.PINNED`): every variable the ssh connection
reads for where it connects, as whom, with which key or password, and with
which program and arguments, each set by a template of the worker's own to
that field of the entry `hq_login` names in `hq_logins`, or to null. Ansible
reads a delegated task's connection from the delegated machine's vars, so it
goes through that machine's own login. An extra var outranks every variable a
playbook sets, and a variable outranks the `remote_user` keyword, so every
address, user, key and program a run connects with is one of its logins,
whole. A playbook that sets `hq_login` can only pick another of them, as
`delegate_to` does, and one naming a login the run does not carry fails its
task. The smoke points the login elsewhere in every way a play can (its, a
role's, a block's and a task's vars, `set_fact`, `include_vars`,
`remote_user`) and holds each variable to the run's login, sends a delegated
task through its machine's own login, refuses a play that names a login the
run does not carry, and holds `PINNED` to the ssh connection's options in the
pinned ansible-core.
A playbook may still set `ansible_connection`; a task run on the worker
itself is the case below of a playbook's local tasks. The hosts and extra-vars come from the claim's `input`, and
every ansible-runner argument is fixed in `hq_runner/ansible.py`. A parameter
is data, never a template, and reaches the playbook as the type it was sent:
Ansible reads an extra var's text as a template and runs its lookups on the
worker, so the worker hands the run's data over as a file of its own, one YAML
mapping tagged `!unsafe` at its root (`ansible.as_data`), as AWX marks a job's
extra vars, and never on the command line. Ansible templates nothing below
that tag, and the tag sits on the mapping because ansible-core resolves a
tagged scalar as a plain one, quotes ignored, so `!unsafe "14:00"` would be
the number 840. The pins are a second file, the worker's own templates, and a
parameter named as any variable the worker sets (`ansible.OWN`) never reaches
Ansible. The smoke holds that with texts YAML reads as a time, a number, a
boolean, null and a date, and templates, one of which would leave a file
behind were it evaluated, each a parameter of its own and nested in a list and
a mapping. Each run's
private data directory is new and empty, and nothing is read from or written
to its `env/` (`suppress_env_files`), so no file there adds an option, a
variable or a callback. Its artifacts keep no stdout and no event the handler
did not keep, and they, Ansible's own working files and ssh's control sockets
sit in a private directory of the scratch space, removed when the run ends.
Ansible reads the worker's own empty configuration through `ANSIBLE_CONFIG`,
never a project's `ansible.cfg`, and every plugin and module path is pinned
to a directory that does not exist; roles come from the project's `roles/`.
Collections come from one directory of the worker's own Python environment
(`ansible.COLLECTIONS`), never a home directory or Python's path. The image
installs there the collections `hq_runner/collections.yml` pins, each to one
commit of its own repository, in ansible-galaxy's requirements format: its
runner-build stage runs `ansible-galaxy collection install -r` on that file, as
AWX bakes collections into its execution environment, and no build waits on
Galaxy. So the image's signature and SBOM cover them, and a run fetches
nothing. Renovate moves each commit with the release its comment names, and the
smoke holds what is installed to the file.
What Ansible loads from beside a playbook or inside a role, no setting turns
off, so a scan reports each such directory. While it runs the worker renews
the lease and stops when HQ answers stop, never for want of an answer, and
ansible-runner's own job timeout ends it at the playbook's `timeout_seconds`.
Each task's start on a machine (`runner_on_start`) and its outcome reach HQ
on the next renewal, which ansible-runner's cancel callback asks for every few
seconds on the thread that passes each event, and once more as the playbook
ends (`worker._Hold`). One event per task and machine, its outcome taking its
start's place (`events.Tasks`), built from Ansible's message alone and struck
of secrets: the run's secret parameters, the token and each identity's path.

A task that polls a systemd unit with `until:` says how far the unit is while
it waits. The unit writes that line itself (`STATUS=`, sd_notify(3)), and
`ansible.builtin.systemd_service` returns it as `status.StatusText`. Each pass
that goes again (`runner_retry`) puts it on the task under way as its message,
struck and clipped as any message is, and a row that follows the run says it
in place of the task's name. A pass with no line keeps the last one. Nothing
else of a pass leaves the worker: any other task that polls stands as started
until it ends. A playbook starts the unit beside the poll:

```yaml
- name: Start the example backup
  ansible.builtin.command: systemctl start --wait example-backup.service
  async: 1800
  poll: 0
  register: example_backup
  changed_when: true

- name: Follow the example backup
  ansible.builtin.systemd_service:
    name: example-backup.service
  register: example_unit
  until: example_unit.status.ActiveState != "activating"
  retries: 600
  delay: 3
  check_mode: false

- name: Read how the example backup ended
  ansible.builtin.async_status:
    jid: "{{ example_backup.ansible_job_id }}"
  register: example_ended
  until: example_ended is finished
  retries: 600
  delay: 3
```

The last task fails with the exit code of `systemctl start --wait`, which is
how the unit ended. `status.Result` never is: systemd drops a unit as it ends,
and a dropped one answers `success` even after a failure. `retries` times
`delay` covers the longest the unit runs, since a poll that runs out fails and
Ansible's default is three. `check_mode: false` has the poll read the unit in a
preview too; a preview that starts a unit of its own, one that applies nothing,
gives it to all three tasks, since check mode skips the other two.

A run Ansible stops before any task fails or a machine goes unreached (a
file that does not parse, a module no installed collection provides) says
the first line Ansible printed as an error, color stripped, with the file and
line it named when that file is in the project (`events.Stopped`). It is the
one line read from stdout, which ansible-runner hands over as a `verbose`
event: struck as a task's message is, clipped to its length, and never a path
outside the project. A run that succeeded says what its playbook found or did: the `result` it
set with `ansible.builtin.set_stats` (`per_host: false`), which ansible-runner
hands over as the `artifact_data` of the `playbook_on_stats` event, each machine
by name when it is keyed by machine. A playbook that sets none is said by
its verification, which its checks have just held (`hq_runner/events.py`).
Beside `result`, the same event carries the playbook's `readings`
(`{machine: {kind: [record]}}`), which Ansible merges by machine and the
report carries as `stated`; any other stat is dropped. Their bounds are the
bridge contract's `RunStated`, `StatedText` and `StatedBytes`, and the worker
keeps each part (one machine's records of one kind) whole or leaves it out
and says so in its message, never cut down into a wrong reading; HQ refuses a
report past them whole.

What a run changes, or would change in check mode, is too long for a stat, so
a playbook hands it over as AWX keeps a job's stdout and CI a job's artifact:
the worker gives every run an empty directory, named in the playbook's
environment as `HQ_PREVIEW_DIR`, and the playbook writes one file per machine
there, named as the run's hosts name it, holding what Ansible printed. A
playbook that runs Ansible on the machine fetches its log there with
`ansible.builtin.fetch` (`flat: true`, `check_mode: false`, since fetch skips
in check mode). The worker reads each regular file (never a link) once the run
ends and reports it as `preview` beside `stated` (`hq_runner/preview.py`):
every machine's text of one run together is at most `PreviewText`'s
`maxLength` bytes, each kept whole or left out whole and said. HQ keeps each
on its machine's row of the run (`OperationHost.preview`), never in the
result, so a list of runs never reads it; the `runs` read carries it whole,
line by line, and the run's page draws it under Changes as a list: each play
that took a step a group, each step (a task, a handler) a row that opens onto
what it wrote, and what the run wrote around them folded beneath
(`run_preview.MachinePreview`).

Their security property: a run
states nothing about a machine it was not asked on. The worker drops what a
playbook stated or wrote about any other machine, and HQ refuses a report
that names one (`run_outcome.hold_stated`, `hold_preview`), so a compromised
worker can misstate only the machines of the runs it claims. Both doors
strike secrets, the worker as it reports and HQ as it settles; a secret
Ansible prints is already hidden by `no_log`. The `runs` read carries each reading as stated; the run's page says
each record in the words its kind declares, a swept reading's
`ObservationSpec` (`title`, `describe`) or a playbook's own `StatedKind`
(the applier's `apps.pull` and `apps.receipt`, `app_releases.PULLED_KIND`
and `RECEIPT_KIND`, and Ansible's recap of each host, `host_recap.RECAP_KIND`),
names and counts a kind HQ declares nothing of (`run_evidence.wording`), and, as every
operation's page does, ends with what the worker answered, whole, folded under Raw data.

A `host.recap` record may name what changes in its playbook's own words:
`changes`, a list of `{change, name, said}` whose `change` is `added`,
`removed` or `changed` (`host_recap.NamedChange`). A list is drawn a line each,
and one HQ cannot read says so. What the run's output shows it did besides
follows, a line for each verb. The run's page lists them all, and the card
an apply is approved on the first few, then a count of the rest
(`playbook_about.run_preview`). They are escaped text. Their bounds are
those of all a run states: 500 characters a text, past which the machine's
whole recap is left out, and 65,536 bytes together, past which every reading is.

It may also carry `only`, the one part of the setup every changed task on that
machine belongs to (`Firewall`), left out where nothing changed or the changed
tasks belong to several. Where each machine that changes says the same one, the
head's row is titled by it (`host_recap.only_moves`).

And it may carry `plays`, the parts of the setup the run plays whatever they
change (`["Firewall"]`), left out where it plays every one and empty where it
plays none. A part left out is one that has not moved since the commit the
machine last took, so the machine has it, and a run without it counts as having
applied it. The run is titled by the parts once it ended (`automation_runs.playing`),
and its head where no one part alone changes (`automation_heads.brings`).

A journal names each claim before it is sent and records a run once it starts,
so a claim retried after a crash is answered the same run, which is reported
as unknown and never run again. `mise run smoke:runner` runs a real playbook
on the local machine through its entry point, fetched from a repository on
the same machine.

### Scanning the playbooks

HQ learns which playbooks the worker's repository offers by scanning it each
time its default branch moves. A push to it is an inbound event that queues the
scan at once (`automation_sources.scan_pushed`), but while a merge of HQ's own
is under way, whose apply goes first, and makes the repositories' reading due;
as that reading is stored, and as a scan ends, a head of the repository other
than the newest scan result's commit, or no scan result that names the
repository, queues one scan of the `automation.source` record as HQ itself and
rings the doorbell (`automation_sources.scan_when_due`, from
`sweep.record_sweep` and `scan_ended`), with no timer of its own. The scan report names the
repository it read (`SourceCatalog.repository`, from the host's
configuration), which is how HQ knows a push as this source's. A head is asked
for once while its scan waits and once a day after one failed, and nothing is
asked while no worker would take it. The worker claims it
as `automation.source:scan`, asks the repository which commit its default
branch points at, fetches that commit as it fetches a run's, and runs nothing
of it (`hq_runner/catalog.py`). A playbook HQ may run has a sidecar,
`<name>.hq.yml`, beside it as `<name>.yml`, anywhere in the tree. Its
title is the first play's name, and its preconditions and verification the
names of the `ansible.builtin.assert` tasks in `pre_tasks` and `post_tasks`.
Its inputs are each listed role's argument spec, every role's read by one
`ansible-doc` with the pinned configuration ([Declaring a
playbook](#declaring-a-playbook)). The report (`SourceCatalog` in the bridge
contract) also names each file the plays pull in, lists every file with its git object id, and each configuration,
plugin, collection or variables directory Ansible would read past a playbook
and its roles. It lists the commit's signature as GitHub verifies it, and each
machine and privilege profile the worker has a login for ([The automation
worker](#the-automation-worker)). The worker reads and HQ judges: a sidecar is
reported as parsed, and what the worker cannot read (a file the playbook
reaches, as a read's are walked, that does not parse, named with its line, or
a role `ansible-doc` cannot find) is a problem of that playbook, while the rest
of the report still arrives.

Each task the plays reach names its module in full, from `ansible.builtin` or a
collection the worker ships, and one ansible-doc lists in the worker
(`ansible.modules`). Any other is a problem of that playbook naming the file,
the task and the module (`catalog.unshipped`), so it is refused at the scan,
before anything is offered for adoption. A short name is refused whatever a
`collections:` keyword says, so the keyword resolves nothing the scan admits.
`ansible.legacy` is refused, since Ansible looks for it beside the playbook
first, and so is a name Ansible only redirects (`ansible.builtin.yum`). A
module a repository carries in `library/`, an action in `action_plugins/` or a
collection in `collections/`, which Ansible finds beside a playbook or in a
role whatever its settings, is reported as a plugin directory, which adoption
refuses, and no name a task could reach it by is admitted. A file the plays
reach only by a name a template computes is not read; a module in it that no
shipped collection provides stops the run before its first task.

HQ stores the report as it arrived, as a `SourceProposal` of the scan, and
judges it each time it is read (`automation_procedures.judged_procedures`), so the
verdict is always the running release's: each sidecar held to
`ProcedureDeclaration` (`automation_inputs`), a second sidecar with the same
id or one the API would name the same, and every other way a playbook falls
short are its problems, beside the worker's own. A proposal runs nothing: its playbooks are run only when a person adopts it
([Adopting the playbooks](#adopting-the-playbooks)).

### Adopting the playbooks

`automation.source.adopt` (Adopt) takes what one proposal changes into the
catalog HQ runs from (`hq/platform/application/automation_adoption.py`): the
change to one playbook it names, or every change that waits. It writes an
`AdoptedCatalog` row, and the newest row is the one declaration every
playbook's command, its input type and the spec a held run is measured
against are built from. Its digest names it, so each process builds its
commands anew at its next request once another process adopts, with no
restart.

Each playbook of a catalog pins its own commit (`AdoptedProcedure.revision`),
with the files HQ's worker reads to run it, each by its object id, so a commit
that changes none of them leaves it adopted, as Argo CD syncs nothing for a
commit whose rendered manifests are unchanged. They are:

- its sidecar, its playbook and every file of the roles its plays list;
- each file its plays pull in that is written out by name (an import, an
  include, `vars_files`), and every file of a role they pull in or depend on
  (`ScannedProcedure.pulled_in`);
- the files no playbook runs that its `paths` take or, for one that previews
  each head, whose `paths` say which heads instead, `group_vars/` and
  `host_vars/` beside the playbook, which Ansible loads by itself
  (`automation_procedures._read_beyond`).

A scan cannot see a file only a lookup names, a `src` outside the role, or a
name a template computes: for a playbook that previews each head, put such a
file in a role it lists, since a change to it elsewhere asks for no adoption
and the worker goes on reading the one it was adopted with. A file HQ comes to
know a playbook reads is adopted already where the commit it runs from holds it
unchanged (`automation_adoption._bound_as`).

A run is handed its playbook's commit, and the worker checks
out that commit alone (`hq_runner.claim.bind`), so a file a newer commit
changes, a role two playbooks share included, reaches only a playbook adopted
from that commit. Adopting one playbook leaves every other as it was adopted,
and a held run of a playbook whose pinned commit and files stay as they were
stays approvable. Adopting a change to a read that states a reading and asks
for no input queues that read on every machine it reaches, once for the
catalog, as the adopter's own run under their adoption
(`automation_adoption._read_again`), so no reading stands as the playbook
adopted before took it. An adopter whose grant does not run the read queues
none, and a read a run on its machines holds back is not queued: the
adoption's answer says why, and the scheduled read takes it.

`judged()` compares a proposal with the catalog adopted now, playbook by
playbook: each one new, changed or no longer in the commit is a change
(`PlaybookChange`), and one whose terms and files are the same is none,
whatever its commit. `plan()` refuses with every reason at once, in
`details.refused`:

- a commit whose signature GitHub did not verify, as the scan recorded it
  with the worker's token (the web process holds none);
- an `ansible.cfg` or a directory Ansible loads code from, which a run would
  load beside every playbook;
- a playbook with a problem the scan or HQ found, an input no closed type
  can take, or `previews_head` where another sidecar sets it too: that playbook's change alone. Every change at once adopts the
  rest and leaves it waiting, and is refused only when none is left.

Each change is compared file by file, and each way it lets a run do more is
a widening. A widening is a playbook that may run on more machines or kinds
of record, a raised effect or a new privilege. So is a new playbook
that does more than read. Files that change widen nothing: the comparison
names each by the commit it runs from, and the page the commits and pull
requests between the two (`Reviewed.commits`). A playbook HQ can't adopt is a row of the
comparison of its own, its problems in it, lined up by its id with the
playbook it would replace.

Adopting is a person's act. Adopt and `automation.source.reject` (Reject)
take `adopt_playbooks`, which `security.HELD_ONLY_AT` keeps at the operator's
own interfaces: an agent's adoption or rejection is refused
before anything is held, whatever its grant or rules say. An agent's apply of
a head that adopts too runs only once a person approves it, and adopts as that
person. Reject sets aside
the change to one playbook it names (`SourceProposal.rejected_playbooks`),
which stays as adopted, or the whole proposal (`SourceProposal.rejected_at`,
by whom). Each is audited under the person who pressed it. The newest
proposal waits for a person while a change of it is neither adopted nor
rejected (`Reviewed.pending`).

The Playbooks page (`control_plane:playbooks`) is the catalog adopted now,
each playbook linking its command page, with the commit last adopted at
under the title. The same line names a newer commit while it waits for
adoption, and says why the newest scan failed. While a commit waits, the table holds a row
for every playbook, adopted or brought by the commit, its last column the
change table's Status, and each changed row its own Adopt and Reject
(`automation_sources.playbook_table`); the head carries View diff, Adopt all
(Adopt all HQ can, while it can't adopt some) and Reject all
(`automation_sources.decisions`). View diff opens the audit entry that records
the scan's read (`automation_sources.entry_url`): the
commit read and the commit adopted, the commit's own refusals, each changed
playbook with its Adopt and Reject, and the comparison as the change table,
with Adopt all and Reject all while it waits. Every value is the
catalog's or a scan's (`automation_sources.standing`), and the repository the
commit belongs to is the deployment's configuration, never named on the page.
The `automation.source` record lives on this page and offers no hand edit or
removal (`ProviderSpec.sourced`), since the host's configuration names the
source.

### The automation worker on the host

On a host the worker runs as the glance does, a oneshot unit a path starts.
HQ's doorbell, `severino-hq-ring@automation.path`, starts
`severino-hq-automation.service`, and a 15-minute timer is its floor. Root's
`hq-host automation` (`controller/host/automation.go`) launches it as a
controller pass is launched, in short-lived containers of its own image
(`AutomationImage`, pinned in the tree). Where the procedures come from is the
host's `automation` entry, never a claim ([Tokens on the
host](Deployment.md#tokens-on-the-host)).

It runs one container per privilege profile, as AWX runs each job with its
own credential injected into an environment of its own. The profiles are the
lent runner connections' (`lendByProfile`), always with the read profile's,
and each container is told its own as `HQ_AUTOMATION_PROFILE`. They run one
after another, in one bound, each until its profile's queue is empty. Each
claims only the runs of its profile, which its claim names: HQ offers it no
run whose playbook names another privilege
(`automation_runs.other_profiles`), and the worker refuses one anyway, since
it reaches a machine only as its own profile. Only the read profile's
container claims scans, which take no login. Each keeps a journal of its own.

Its security property: a worker holds the identities of its own profile's
logins alone. Every lent identity is moved into the ssh directory of its
connection's profile before any container starts, so the key of a login that
escalates, the change profile's included, is in the one container that runs
that profile's reviewed playbooks, and a read, a scan or another privilege's
playbook runs where it is not. Each container reads every runner connection,
which names an address, a user and an identity's item and no secret, so the
read profile's scan reports every login.

Its image is verified at deploy, as the controller's is: the controller runs
the composition `hq-host deploy` verified and pulled. The release's own
`hq-host release` verifies the worker image its tree pins against the same
compose workflow identity (`Source.Signer()`). It checks that the pin names the
source's runner image by digest (`Source.RunnerImage`), and pulls it before
anything live is held. A worker image that fails either check refuses the
release. `hq-host automation` then runs that digest with `--pull never`, and
refuses, naming `hq-host deploy`, when the host does not hold it. A digest
names its content, so every run gets the bytes the deploy verified, and the
unit needs no network, registry credential or Sigstore trust root of its own.

It runs on a network of its own, `severino-hq-automation`, confined by an
nftables table as the Renovate run is, rather than on the host's network as the
controller is: that is the least it can reach. Docker masquerades a container's
packet as it leaves the host, changing its source "to an address on the host
interface the packet is sent on" (Docker, [Port publishing and
mapping](https://docs.docker.com/engine/network/port-publishing/), "Masquerade
or SNAT for outgoing packets"). So a machine the worker reaches over the
tailnet sees the host's tailnet address, which the login its runner connection
names allows. A packet to the host itself is delivered locally, through the
prerouting and input hooks alone (nftables, [Netfilter
hooks](https://wiki.nftables.org/wiki-nftables/index.php/Netfilter_hooks)). So
no masquerade applies, and it would arrive from the network's own subnet
(`AutomationSubnet`, its one declaration), which the host's runner login
refuses. sshd's `from=` and `AllowUsers` and the PAM check of the source's
tailnet node all know the host by its own address. So the table's nat chain on
the input hook, at srcnat, after every filter has seen the subnet, gives each
such connection the address it was sent to as its source. That is one of the
host's own (nft(8), "NAT STATEMENTS": snat is valid in the input chain). The
login then sees the host, which is what the connection is. Nothing new is
granted, since any process on the host can already connect from that address.
The subnet stays HQ's alone, and the login's gates are not widened for it. Only
a packet delivered locally reaches the input hook, so the chain rewrites no
connection the host forwards.

What it is given, and what that means:

- **Account.** The unit runs as root under the shared sandbox, widened by
  netlink in the host's network namespace to load the table
  (`CAP_NET_ADMIN`) and the web account's files (`CAP_CHOWN`,
  `CAP_DAC_OVERRIDE`). The container runs as the web account, which the
  bridge's peer check requires, with no capability, no way to gain one, a
  read-only root, a `noexec` scratch tmpfs, and caps on its memory and
  processes.
- **Custody.** Each container holds the runner-role connections, the
  identities of its own profile's alone, the pinned host keys and the grant's
  token. They are copied under the renderer's lock into a directory of the
  run's own on the renderer's tmpfs and lent read-only. The grant may only read: `host.json` is refused when the
  automation entry names one with any permission above `read`. Its journal
  directory is the one host path it writes, and runs nothing: Docker's bind
  mount takes no `noexec`, so the directory is a `noexec` mount of its own
  (`var-lib-severino\x2dhq-automation.mount`, which the unit requires), whose
  flags a bind copies, and `hq-host automation` refuses to start the worker
  when the mount that holds it is not. No controller or glance pass
  holds a runner connection or its key (`lendConnections`), and the controller
  never dials one (`SSHRefs`). It is given no other credential, no web volume,
  no seal key, certificate state, unit socket or docker socket.
- **Bridge.** It is lent its own socket's volume
  (`AutomationBridgeSocket`, `/run/hq-automation-bridge`), never the
  controller's. That socket serves the claim, renewal and report of a
  playbook's runs and the source's scans and nothing else, and the
  controller's socket refuses those, so each lane's work is ended only by the
  process that holds it.
- **Reach.** The table lets its network reach each lent connection's address
  and port, and public IPv4 addresses (GitHub, the public resolvers). It drops
  everything else: the LAN, the tailnet, the host's other services, other
  containers, IPv6 and a forged source. A runner connection whose host is not
  an IPv4 address cannot be named by the table, so it is not lent.
- **A compromised worker** reaches the runner login of its own profile on
  each machine lent to it, with the rights that machine gives the login, and
  no other profile's. It gets an hour's read of the playbooks' repository.
  Every profile's container shares one socket, so the profile a claim names is
  routing, never a bound: over it a compromised container can claim, renew and
  report any profile's runs and the scans, misstating the outcome of the runs
  it claims and what their playbooks stated of the machines they ran on, and
  no more, since it holds no other profile's key to run one with. It cannot
  send a reading, settle a merge or report any other record's work, all of
  which only the controller's socket takes.
- **A reviewed playbook's local tasks** run as the worker's account, and can
  read the token file and its own profile's identity files, as any Ansible
  controller's can.
- **Bounds.** A run ends at its playbook's `timeout_seconds` and its lease;
  root removes the container running at `AutomationBound`, which bounds
  every profile's together, and the unit's start timeout outlasts that. A run in flight then is reported unknown and
  never run again; one queued behind it waits for the next start.
