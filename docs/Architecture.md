# Architecture

HQ has one application core and several delivery adapters over it: the web UI,
the `/api/v2/` machine API, MCP, the CLI and the extension SDK. Another
interface adds an adapter, never a second implementation.

This page is for anyone changing HQ's code. Read
[The boundary](#the-boundary) and
[One operation, end to end](#one-operation-end-to-end) first: together they
are the shape of the whole. Each later section is a reference for one part,
from what a request costs to the
[infrastructure control plane](#infrastructure-control-plane) and its
controller. Playbooks and the worker that runs them are in
[Playbooks](Playbooks.md).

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

The first request after a change derives what it needs and stores it, and
every page after it reads that answer.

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
those tables, keys the reader. While that answer stays the same, the reader is not derived
again. A heartbeat, a read asked and a look at what is open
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
| A writer in another process (`manage.py hq_call`, the `sqlite3` shell) | heard as one in this process is |
| A checkpoint that truncates the log, or a last close that deletes it | the log is watched by its name in its directory, so the next commit still wakes the thread |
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
connections checked before and closed after; Ruff holds that nothing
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
credential and security checks are a query-free projection over the authorized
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
is a record wrong by its own definition: a leftover ACME challenge outlived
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
already started, so a call costs the work it asks for.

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
  (`SEVERINO_AUTOMATION_BRIDGE_SOCKET`, [the automation
  worker](Playbooks.md#on-the-host)).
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
