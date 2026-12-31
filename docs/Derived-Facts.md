# Derived Facts

HQ learns your infrastructure from its connections. An operator adds
credentials; HQ reads what they can see, joins it, and says where each fact came
from. Nothing HQ can read is typed in.

This page is for someone adding a reading, or tracing where a fact on a page
came from. Start with [Readings](#readings), the rules every reading keeps.
The sections after it each take one kind of fact, and [Adoption](#adoption)
says when HQ may act on what it read.

## Kinds of fact

| | Where it lives | Who writes it |
|---|---|---|
| Resource | `hq.domains.control_plane.providers.PROVIDERS` | Declared or adopted; HQ can reconcile it |
| Reading | `hq.domains.control_plane.observations.OBSERVATIONS` | Observed only; HQ never changes it |
| Setting | `hq/config/settings.py` | The operator, where HQ is deployed |
| Registry data | Projects, assets | Typed in, or [imported once](#one-time-import) |

## Readings

A reading is declared once, in its source's module under
`hq/domains/control_plane/observations/`, and registered through
`provider_adapters.ADMITTED`, which admits that module:

```python
class WorkerRecord(ObservationRecord):
    name: str
    domains: tuple[Hostname, ...] = ()
    subdomain: str = ""

ObservationSpec(
    "cloudflare.worker",
    "cloudflare_api",
    "Worker",
    WorkerRecord,
    requires=(Cloudflare.WORKERS_SCRIPTS_READ, Cloudflare.ACCOUNT_ANALYTICS_READ),
    title=lambda record: record.get("name", ""),
    relation="Runs on Worker",
)
```

One Go reader in the controller (`controller/providers/`) reads it, registered
in its provider's `admit…` function:

```go
read(r, runtime.ResourceKindCloudflareWorker, r.cloudflareWorkers)
```

`r.cloudflareWorkers` returns `[]runtime.CloudflareWorkerRecord`, the Go type
`mise run fix:derived` generates from `WorkerRecord`. To add a reading, write:

1. its record and its `ObservationSpec`;
2. its reader, which goes over its provider's connections with
   `eachConnection` and stamps each record with its `connection_ref`;
3. an example of it in the example homelab (`hq/platform/core/example_estate/`),
   which `test_example_estate` asks of every kind.

A new member is added to the record alone. The controller refuses to start with
a reader of another type, and a Go test holds the readers equal to the
contract's `SweptKind`. A resource kind HQ also reads names its record the same
way (`ProviderSpec(record=…)`).

The comments beside each field of `ObservationSpec`
(`observations/contract.py`) say what it declares. The fields most readings
choose from:

| To say | Field |
| --- | --- |
| what it is to the subject it joins, in a short present-tense phrase | `relation`; `relations` for a phrase per kind of key |
| which facet of a service it supplies | `facet`, with `expires` and `issuer` read off the record |
| that its hostnames are services even where nothing declares them | `names_services` |
| where a name goes next | `redirects_to`, `upstream` |
| that it applies to a name only behind another kind's record, as an edge certificate does behind a proxied one | `fronted_by` |
| that its provider keeps its names' DNS and certificate and answers at its edge, as a Worker does | `fronted_as` |
| its page at the provider, built from ids the record stores and never a secret | `console` |
| a fact about the connection that read it, for a finding | `facts` |
| that it is read less often than every sweep | `every` |
| that it is read only when something asks | `on_open` |
| who reads it | `read_by`: the `controller`, `hq` itself, the playbook worker (`runner`) or a playbook's `run` |

The rules every reading keeps:

- **The schema is the allowlist.** Only the fields the record names are stored,
  at every depth (`ObservationRecord.clean`). Never name a field that carries a
  secret: a token, a client secret, an environment value, a private key.
- **A member the reader could not read says so.** Declare it `| None` and leave
  it absent. Send every other member always, an empty list or a zero included,
  so "there is none" and "not read" never look alike.
- **A refused read is an error.** The kind is stored as unreachable with the
  reason, and the page shows it with what the reading `requires`. No records
  means the provider has none.
- **A partial read says so, as a part.** Declare each part in `parts`
  ([below](#a-part-that-was-refused)).
- **A join key is a member's type.** Type the member as what it names
  (`observations/join_keys.py`): `Hostname`, `MachineName`, `Address`,
  `ContainerName`, `ThisContainer`, `PublicKey`, `DeviceId`, or `Upstream` for
  the host a record forwards to. Nothing else joins a record. A key that takes
  work to say is a property whose answer is typed the same way. A DNS name and
  a machine's name are different keys, so a reading about one never joins the
  other, however alike they are spelled.
- **A finding over a reading starts from its connection.** `facts` puts
  `(key, value)` pairs on the node of the connection that read the record.
  A rule reads them with `OnEachConnection` (`reading_facts.py`) or
  `fact_values` (`findings/model.py`), as `findings/dns.py` does. A rule that
  needs several fields of one record together reads it as a typed `ReadingRow`,
  never as values packed into one fact.
- **A reading no subject joins is shown on its connection.** Its row there
  names the newest record by `at`, or its one record, so word what the records
  found in `title` and `describe`.
- **A release that changes what a record may hold reads it again.** As HQ
  starts it asks for each held kind whose `providers.record_fingerprint` moved
  (`cadence.request_boot_reads`).

### A part that was refused

A reading read in pieces declares them as
`ReadingPart(name, label, requires)`, and a resource kind declares its own on
`ProviderSpec.parts`. A reader that cannot read one calls
`refuse(ctx, part, connectionRef, scope, err)`, or `refuseAt` where the scope
is a machine with an address (`controller/providers/provider.go`). HQ stores
the refusal beside the records (`hq.domains.control_plane.reading_parts`),
never as a record or a field, so no count includes it.

| Refused | How it is told |
| --- | --- |
| one part | the part's name, and the zone, name or machine as `scope` |
| the whole kind on one zone or machine | the part `""`, with that scope |
| the whole kind to one connection | the part `""` with no scope, which `eachConnection` sends; HQ keeps that connection's last records |
| the whole kind to every connection | the reading's own error |
| a part the service does not offer there (its plan, or a setting that leaves it off) | `unoffered`: no permission lifts it, so it hides nothing and the kind still reads **Readable** |

A refused part reads **Partly read** in
[what a credential can see](#what-a-credential-can-see). Its permissions join
the missing-permissions finding. A page it could hide something from says
"<part> not read: missing <permissions>".

### The DNS query log

`adguard.query_summary` is reduced in the controller's memory, so no query
leaves it. It is one record per name AdGuard rewrites, over at most the last
day:

- how many lookups there were, how many were blocked, and when the last was;
- how many clients asked, and the ten busiest;
- a count of zero for a rewritten name nobody looked up.

No other queried name is kept. It joins services by name only, never a device
by its address, so no page lists what one device looks up. A log that
anonymizes its clients refuses the `clients` part; a log disabled is a
refused read.

### The controller's own machine

Root reads some facts of the machine the controller runs on, and
`hq-host controller` mounts the answers into the controller read-only
(`HQ_CONTROLLER_HELD`). The controller never holds what they came from: the
firewall ruleset, the system bus or a daemon's socket. `Readings` in
`controller/host/held.go` declares them, a row each. A row the host has nothing
for reads `Not connected`, and one root could not take is a failed read, which
keeps the last one.

| Reading | What it holds | Where it is taken |
| --- | --- | --- |
| `host.firewall` | whether HQ's port must arrive on the tailnet interface | `ReadFirewall`, `controller/host/readings.go` |
| `host.tailnet_lock` | tailnet lock as the machine's own daemon states it: each key it trusts to sign, and the machines it filters out | `tailnetLock`, the same file |
| `host.render_status` | what each secret renderer says of its own runs | [Secrets](Secrets.md#when-a-refresh-fails) |
| `host.unit` | the state of each systemd unit | [below](#systemd-units) |
| `host.filesystem` | each ext4, xfs, btrfs or zfs mount: where it is, its free bytes and its size | `controller/internal/hostcore/filesystem.go` |
| `host.reboot` | whether an update waits on a restart, since when and for which packages, and the shutdown logind has scheduled | `controller/internal/hostcore/reboot.go` |
| `host.rehearsal` | the last release's rehearsal on a copy of production's data: each check, and each page's status and cost | `controller/host/rehearse.go` |

A finding about one unit or one filesystem hands it to the playbook that
investigates it (`LookInto`, [From a finding](Playbooks.md#from-a-finding)).

The dependency run's result and the tailnet daemon's devices are rows too, but
part of kinds with readers of their own (`github.dependency_run`,
`tailscale.device`).

The restart state of another server whose Caddy HQ manages is
`host.edge_reboot`, one record each. Its receiver answers over the
connection's SSH, so a server that does not answer, or whose receiver is too
old, is a part refused for that connection alone. `restart_flow.py` says what
follows from either reading: the `reboot-pending` finding, the schedule and
the check that the machine came back.

A signer joins the machine that holds its key, since both records type it as a
`PublicKey`. `tailnet_signers.signers()` names it, or an unknown signer where
no device holds the key.

#### Systemd units

`host.unit` is one record per unit:

- each unit `deploy/systemd` ships that is no template, and each instance of a
  shipped template that a shipped file starts or wants (`Reported`,
  `controller/host/readings.go`), so a unit added to the directory is read
  once installed;
- each other loaded service that systemd has restarted on its own or holds as
  failed, marked `foreign`.

No record holds a command line, an environment or a path. A foreign unit's
own status text is kept only where the operator wrote the unit, which is a
file loaded from `/etc/systemd/system`. `findings/unit.py` judges the records.
A unit that ends does not wait for a sweep: `severino-hq-events.service` tells
HQ, which reads `host.unit` again ([Deployment](Deployment.md#units)).

### A reading that failed or went out of date

A read that fails leaves what HQ held standing until it is out of date
(`facts.stands`). Until then:

- a thing the last read did not list is not taken as gone
  (`paths.reads_whole`);
- nothing about the present is said from it: whether a container runs or a
  device is online. Ask `facts.speaks_now`, or read records through
  `facts.sightings`. A container HQ cannot speak for is **Not read**, and no
  count takes it as running or stopped.

Once a reading is out of date nothing judges by it, and one finding says so:

| Finding | Says it for |
| --- | --- |
| `connection-not-answering` | the readings through one connection |
| `unit-state-unread` | a reading of HQ's own machine |
| `kind-never-swept` | a kind HQ declares records of |
| `resource-unchecked` | one record, beneath the finding above that causes it, or alone where none does |

How old each kind may get is `freshness.cadence`: twice its cadence, or twice
the slowest sweep where that is longer, so quiet hours alone never put a
reading out of date.

## Facts about a subject

`hq.platform.application.facts` is the join engine. Every page that attaches a
reading to a subject calls it; nothing else parses a record to join it.

```python
from hq.platform.application.facts import Subject, readings

subject = Subject.of(hostnames=("app.example.com",))  # a service
subject = Subject.of(machines=names, addresses=addrs)  # a machine (Machine.subject)
subject = Subject.of(zones=("example.com",))  # a domain: every name under it

index = readings()  # every connected reading, indexed once per projection
index.about(subject, facets=("certificate",))  # joined records: relation, title, expires, issuer, age
index.unread(facets=("certificate",))  # refused kinds, with the reason and requires
index.records("cloudflare.zone", ZoneRecord, subject)  # one kind's typed records, joined the same way
```

A hostname joins exactly, a wildcard one label below it, and a zone every name
under it. A refused kind or part that could say something about the subject is
named on its page (`unreadable_labels`); a kind no connection reads is not a
failed read, so it is left out.

A machine the tailnet device reading names is reached through the tailnet
connection that read it. `machines.machine_catalog` derives that once for every
page.

## Request paths

`paths.path_to(hostname)` walks what a request for a name meets, one route per
DNS answer that names it:

1. the public record, a name a reading is `fronted_as` a record, or the
   internal rewrite;
2. the provider's edge, a redirect, a Pages project or a tunnel;
3. the machine, and the proxy host on it;
4. the container behind it.

The registries say which kinds answer each hop: a provider's `facet`,
`origin`, `fronts` and `served_certificate`, and a reading's `facet`,
`fronted_by`, `fronted_as`, `redirects_to` and `upstream`. Each hop names the
reading and connection it came from. A kind no connection reads falls back to
its declarations, marked declared. A hop HQ cannot see says "not read" and why.

A service, a machine and a finding all read a name's origin off its path. The
`service.paths` resource answers the same path, and a service's page draws it
hop by hop (`service_context.walked`).

### Certificates and answers

Each hop shows the certificate served there: the edge's, then the one the proxy
behind it serves. For a Caddy route the controller makes a TLS handshake for
the name at the server's own address (`peersAt`), so an expired or untrusted
certificate still states its name, issuer and expiry. A route with none says
why (`ServedCertificate.unread`).

The same connection sends the site one request, and
`CaddyRouteRecord.answers` says whether it answered. It is `None` where the
site was not asked, or where what came back does not tell. A service with no
health check of its own stands as that (`service_health`).

A route is a line of its server's own files, so HQ observes it and never adopts
it ([Sites from git](Caddy.md#sites-from-git)). One that forwards to
whichever host the request names has no origin, so its path ends at the proxy.

### Which container answers a port

`whereabouts.holder` says which container answers a port, and nobody types it.
The first of these that names one decides:

1. what Docker binds, as the machine runs it now;
2. on the machine's own network, where Docker reports no port, the address the
   app's Compose file asks its health at: the service's own check, else
   `x-release.health` of an app of one service;
3. 80 and 443 for a Caddy on that network, where the server says its Caddy
   runs;
4. HQ's own port, for HQ's container.

A stopped container is named only where no running one answers. Two that one
source names for a port are both said, and neither is chosen. A port an image
only exposes is never a holder.

A loopback address belongs to the machine it was read on. A container's name,
or its Compose service's, is the one container of that machine it names, and
nothing where two have it.

### HQ's own path

`paths.hq_path(request)` starts from the caller's device and ends at HQ.
`request.path.joined` holds each hop to what the request itself shows: the
address it came from, the proxy that forwarded it, the name it asked for, an
Access header. Each hop is proven, contradicted (with its fix) or not shown.
The container step compares the container Docker started HQ in
(`request.path.own_container_id`) with the IDs the container reading lists.
The connection page and the `request.path` read are
`request.path.request_path(request)`.

A container's commit (`Container.commit`) is the one the production deployment
of its image's digest records (`Repository.commit_of`). Only an image no
deployment records is named by its own label or provenance.

HQ keeps the last arrival from each source (`core.Arrival`): how it came, when,
and a count.

## Exposure

`exposure.exposure_of_name(hostname)` reads each route `path_to` walked and
says who it admits, worst first:

| Level | Means |
| --- | --- |
| open | the internet reaches it, and nothing in front asks who is asking |
| unknown | nothing HQ saw routes to it, but HQ has not read everything that could (`paths.reads_every_route`), or its container publishes a port no perimeter check has tried |
| gated | the internet reaches it, and an Access application covers all of it. HQ reads that the gate exists, never what its policy admits |
| private | every answer is on the tailnet or the private network, or a proxy on the route admits only those |
| unrouted | nothing routes a name to it, and HQ read everything that could |

Unknown ranks next to open, since a gap in what HQ read is no evidence that the
internet cannot reach something.

A private route names its audience (`reach.Reach`): the widest network its
answers are on, narrowed by any proxy that admits less. HQ reads a proxy's
address rule from its server's configuration
(`controller/providers/caddy_admits.go`). One it cannot read is said as not
read, never as open or closed.

A container is as exposed as the worst name whose path crosses it, or as any
port it publishes that the perimeter check saw answer publicly. So a reverse
proxy is as exposed as the worst route it takes in.

Exposure sets how urgent a problem is (`exposure.status_at`):

| Status | Open or unknown | Gated or private | Unrouted |
| --- | --- | --- | --- |
| Serious | serious | attention | information |
| Attention | attention | attention | information |

This applies to container advisories and container hardening failures.
Information stays off Notifications.

## History

The audit log (`/audit/`) is the one history. `hq.platform.application.history`
lays what each source dates on it, and its Where filter picks them apart:

| Source | What it dates |
| --- | --- |
| Done in HQ | what anyone did through HQ |
| Changed outside HQ | a kind HQ can declare whose records changed between two sweeps, by names and counts only |
| Deploys | the deployments GitHub records |
| Containers | when each container last started, from Docker's inspect |

Records are compared as `ProviderSpec.record_spec` would declare them, so what
a declaration does not say, such as a container's uptime, is never a change.
Nor is what a thing reports of itself (`ProviderSpec.reported_fields`), such as
how far a deploy has come or that a unit failed: nobody changed it, and its
own page and finding say it.

Read newest first, with no search, action or chain asked, a page is a page of
events: one line per chain of operations, with what it changed beneath. Like
deploys or container starts within 15 minutes are one line. Any other reading
lists the audit rows one by one.

Every condition a resource reports carries `since`, kept while it holds the
same way (`hq.platform.application.conditions`). A drift finding shows that
moment and what the history holds within six hours of it (`history.near`), so
"was this our deploy?" is answered beside the choice of which side to keep.

A read is held to every field of a declaration but those
`ProviderSpec.uncompared_fields` names. Every write of a declaration holds it
to the last read at once (`inventory.observe_last_read`), so keeping the live
version or adopting settles on the press.

## Contradictions

Each connection reports alone, and each report can be healthy while together
they describe something that cannot work.
`hq/platform/application/findings/contradiction.py` compares the walked paths
and the stored readings, and polls nothing. The Finding rules page
(`/infrastructure/findings/rules/`) lists every rule HQ has, with when each is
raised and what fixes it.

A rule that says something is not there raises it only once each kind that
could list it was read whole (`paths.reads_whole`). A kind the install has
nothing to read with silences no rule. A command that acts on the same absence
asks `paths.unanswered`, and refuses what HQ has not read.

## Topology

Machines, services, domains and certificates are nodes of their own
(`hq.platform.application.topology_estate`). A controller or target that names
one folds into it; anything else a connection reaches stays a target.

One real thing is one node, however many providers keep a record of it. A
provider declares what its record stands for (`ProviderSpec.stands_for`), and
the record attaches to that node with its own state and facts: a machine holds
its declaration and its tailnet device, a domain its zone record. A record
whose provider declares nothing is a node of its own.

No edge names a provider. Each follows from a declaration:

| Edge | From |
| --- | --- |
| a reading to its subject | the join keys its record types. It comes from the connection that read it, or from the public registry's node for one HQ takes itself |
| a connection to the declarations it holds the records of | `ProviderSpec.sweeps`, matched by the identity adoption uses |
| two declared containers that can reach each other | a reading whose spec `connects`, such as a user-defined Docker network |
| what runs on a machine | a spec's `host` field; for a name, where its path lands |
| a connection to the container that answers it | `machines.connections_inside` |
| a name to the proxy that routes it, the DNS server that resolves it and the sign-in in front of it | `machines.served_by` |
| a domain to each record and certificate under it | `ProviderSpec.hostnames` |
| a service to its certificate, and that to each machine it is met at | `ServicePath.certified_at` |
| a certificate to each connection it is installed through | its `install_on` |
| a machine's firewall to what its rules name | `machine_ports.paths_of` |
| HQ to the service people sign in through | `settings.OIDC_ISSUER` |

`topology_model.RELATIONS` declares each structural edge once: what it says
from each end, where it ranks on a page, and which end stops when the other
does (`stops`). A trace follows `stops`: `inbound` to what stops when the focus
does, which is what "Impact" opens, `outbound` to what the focus stops
without, and `both` along every edge.

A node's last observed time is the newest of what describes it.

## Relationships

Entity pages are views of one relation graph. `topology.relation_graph` builds
it with the topology's own nodes and edges, once per projection.
`relationships.relationships_for(node_id)` returns one node's edges in both
directions, grouped by the phrase each says from that node: a service "Runs on"
a machine, and the machine "Serves" it, from one edge.

- A structural edge takes its phrases and rank from `RELATIONS`. A reading's
  edge takes its phrase from the reading's `relation` and its rank from its
  `facet` (`READING_RANKS`), so what serves a name comes first.
- Where a name runs is where its path lands. `service_list.served_from` groups
  the services by machine and container, and every list of what runs where
  reads that grouping.
- A relation one step on is said where its kind names the step
  (`RelationKind.said_for`): a container says what the names it answers are
  routed, resolved and signed in through.
- A declared container is a subject keyed by `join_keys.container_key`, so a
  Docker reading joins it as it joins its machine.

`container-image-behind` compares a container with the image already pulled
onto its machine, and asks no registry. Every rule from these readings is on
the Finding rules page.

## Links

`entity_links.entity_link(kind, identity)` names a thing for every page: its
label, its HQ page when its kind has one (`NODE_KINDS`), otherwise its provider
console (`console` on the reading or resource kind), marked external. The
`{% entity %}` tag renders its answer and marks the mention `data-entity`.
`kind_label` names a kind in a sentence; a raw kind never renders. A connection
links to its row on the connections page. A tailnet policy alias links to the
machine answering at its address (`policy_links`).

## Readings HQ takes itself

Some sources need no credential, so HQ reads them rather than a controller.
`hq.platform.application.public_registry.refresh` runs as the scheduled
`registry.refresh` job, never from a page.

| Reading | Source | Stands for |
| --- | --- | --- |
| `registry.address`, who holds a public address | RDAP | a week |
| `registry.domain`, a domain's registrar and expiry | RDAP | a week |
| `registry.image`, `registry.upstream`, `registry.vulnerabilities` | [below](#containers-and-images) | a day |
| `registry.digest`, what a publisher attached to a digest | the image's registry | for good, since a digest never changes |

The addresses are those a service is served from, a machine is declared at, or
a machine's tailnet client reports, where they are public. A domain page uses
the public registry's expiry when its registrar is not read, and then says
auto-renew is unknown.

When each subject is next read is one stored row (`ReadingDue`), and
`hq.platform.application.reading_due` is the only module that moves one. A run
takes the rows due the longest, a bounded number of each kind, and makes no
request where nothing is due. "Next due" on the System page reads the same
rows.

| When | The row is next due |
| --- | --- |
| a run takes it | in 5 minutes, so one that dies is tried again |
| its answer is stored | its reading's `every` after that run began |
| its read is refused, or answers in part | once it has waited, as [below](#a-read-that-failed) |
| somebody asks | now |
| a reading newly names it (an image, a digest, a domain) | now; a subject no reading names any more loses its row |

### Rows of a controller's pass

What a controller's pass reads has rows of the same table
(`hq.platform.application.sweep_verdict`): one per kind, one per step that
reads no kind, and one for each thing read apart from its kind. Those are each
repository, each connection that logs in to a machine, and each repository or
branch a dependency run was asked for. Whether a pass is due is one query of
them.

Each row holds two moments. `due_at` always counts. `soon_at` counts while
somebody uses HQ, except for what events keep current. The query picks which
(`reading_due.Reach`), so a person arriving writes nothing.

| When | The rows |
| --- | --- |
| a pass begins | each it takes is due again in 5 minutes, in one statement, so no two passes take one |
| its report is stored | each kind it read is due an hour after the pass began while HQ is used and 12 hours after while idle, or by its own `every` |
| a read is refused | once it has waited, as [below](#a-read-that-failed) |
| a repository was left unread for GitHub's allowance | in 5 minutes |
| somebody asks | now; a kind with its own `every` only when the ask names it |
| an event says it changed | now, or once it has waited where its last read failed |

What a pass reads by (`sweep_verdict.SweepPlan`: the accounts, repositories and
calendars HQ names to it) is handed over in the transaction that takes what is
due. So it holds everything written before the pass began.

A pass reads and reports what somebody asked for first, then what the clock
made due. The clock's reads give way once the doorbell rings, after at least
one kind of each provider (`controller/runtime/sweep.go`), and the pass the
ring starts reads the ask.

An ask is the row it moved. `read_requests` reads back what waits, since when
and for what, and an ask ends as a read that began after it does, whether that
read was stored or failed.

A release asks for what it makes due by itself
(`sweep_verdict.ask_for_release`): what its snapshot is taken from, and the
events Worker.

### A read that failed

A read that failed is tried again once as long has passed since that try as it
had been failing by then (`reading_due.waited`), so each wait is as long as all
before it:

- the clock waits at least 5 minutes;
- an event has no such floor, so the first ones after a failure read at once;
- neither waits longer than an hour, except for a moment its service named
  (`retry_at`), and the clock never longer than the row's interval;
- a person's or an agent's ask reads at once.

The first read that answers clears it.

### Rows of a panel or a record

Two things no pass reads have rows as well. A dashboard panel's reading is due
5 minutes after it was read, and only the dashboard's opening asks for it. A
record that only its reconcile reads again (`ProviderSpec.rechecked_every`) is
due that long after, or as an event says it changed, and its reconcile is then
queued.

### Containers and images

`hq.platform.application.containers` joins what runs with what is known of its
image. Each piece has one owner:

| Reading or answer | Holds | Owner |
| --- | --- | --- |
| `portainer.*` | each environment, network, volume, image and Compose project, and how each container is run | `controller/providers/portainer_readings.go` |
| `registry.image` | an image's version tags, its labels, and the digest each running tag names now | `oci_registry.py` |
| `registry.digest` | the package list (SBOM) and build record (provenance) its publisher attached | `attestations.py` |
| `registry.upstream` | its source repository's releases and published advisories, read again when `registry.image` lists a newer tag whose release is not held | `public_registry.read_upstream` |
| `registry.vulnerabilities` | those packages checked against OSV | `osv.py` |
| `ImageStanding` | whether an image is current, and what is known against it | `containers/running.py`, `containers/image_findings.py` |
| the container standard | how much of its machine a container can reach | `containers/standard.py` |
| the image standard | whether what runs can be traced, and whether an update fixes anything known | `supply_chain.py` |
| an upgrade plan | the one move an update offers | `upgrades.py` |
| an app update | an open Renovate pull request that moves an app's pins | `app_updates.py` |

An image registry names other hosts: a token service, a CDN. Each request is
HTTPS to a public address, checked again at every redirect, and the registry's
token never follows a redirect to another host (`oci_registry._checked`).

What HQ claims, and what it does not:

- A newer version is a tag of the same shape: `1.31.3-alpine` is compared only
  with `N.N.N-alpine`.
- Nothing is pulled and nothing runs. HQ checks no signature on what a
  publisher attached, so a page says "states", never "proves".
- An image with no package list of its own is checked by the list of the image
  its labels say it was built on, and says so. What it adds to that base is
  not checked.
- An advisory range HQ cannot read is "not known", never "not affected".
- OSV is not asked about a Go main module built from an untagged commit, since
  every release would seem newer. Its project's advisories are matched against
  the image's release instead.
- A vulnerability's severity is the distribution's own word, else the
  database's, else the worst of its CVSS vectors (`osv.severity`).
- An image is vulnerable when the release its update moves it to is clear of
  something known against what runs (`ImageFindings.fixable`). What no release
  fixes is shown and not raised.
- HQ's own image answers from the GitHub App's reading of its repository, and
  raises nothing here: a fix comes with its next release.

What an image is built from is the first of these that names a repository
(`containers.running.source_of`): its label, its provenance, the main modules
in its package list, the GitHub registry it lives in.

An image nothing runs is one to remove, unless HQ keeps it
(`docker_estate.kept_names`): its own, and each image its release pins. The
finding removes them by name, never with `prune -a`.

A container's memory is its cgroup's anonymous memory where Docker reports it,
else its usage less inactive file cache; `memory_usage_basis` says which. Its
CPU is a share of one core between two sweeps' samples, so there is none until
two have sampled the same run.

The container standard has two kinds of check:

| Check | Examples | Raised |
| --- | --- | --- |
| reach over the machine | privilege, the Docker socket, the host's process namespace, confinement off, a writable system path, a machine-level capability | serious and in Notifications, one finding per container |
| hardening | a non-root user, no-new-privileges, its own network, bound ports, a memory limit, a health check | shown on its page only |

A check its job requires a container to fail says so, with why
([HQ's own network](Deployment.md#network-exposure)). A check HQ could not read
is unavailable, never failed.

An upgrade plan changes nothing. It holds:

- the target by digest, and the size of the move;
- which known vulnerabilities of what runs it clears, and which it brings;
- the writable mounts that hold the container's data;
- what would verify it: its health check, a request to each name it serves;
- every reason it cannot go ahead yet, each a `Blocker`;
- what keeps it from applying without a person: every blocker, what is not
  known about the target, a move larger than a patch, and no check that shows
  the new version works.

An app is the directory `compose/<app>/` a pull request changes, never its
branch or title. A pin moves a container when one of the container's Compose
files is that file and it runs that image, under the same service where both
name one. A pin whose digest is not scanned yet says so, and is never shown
clean.

## A machine's ports

`machine_ports.py` says each port open or held on a machine once: what holds
it, who its firewall lets in and why, who the tailnet lets in, and where that
leaves it (`PortState`). The machine's page, each app's page and the
`machines` resource read it.

A machine's firewall is a list in the repository that holds its Caddy folder:

| File | What HQ reads of it |
| --- | --- |
| `firewall/<server>/paths.yml` | each path: `name`, `from`, `to`, `reason`, and `port`, `protocol` and `fixed` where given. `fixed` means HQ needs the path |
| `firewall/<server>/apps.yml` | each app by its Compose folder: its `port` and those `published` |
| `firewall/<server>/names.yml`, `firewall/names.yml` | what any other name `is`, its `port`, and its `ip` where it is elsewhere |

A list with one entry the controller cannot read is a fault that names the
file, and none of it is shown (`firewall_list.go`). A machine with no list has
its ports without a word on its firewall.

A list says what git holds, never what the machine runs. The commit applied is
the newest the playbook that covers the list applied there or found in place
(`machine_ports.applied`). Where git has moved on, the page says the changes
are not applied.

## GitHub

The controller reads GitHub through HQ's GitHub App, under a token for one
repository with read-only permissions. Each part GitHub or the repository's
plan refuses is refused on its own. `observations/github.py` and
`github_pulls.py` say what each record holds.

| Reading | One record per |
| --- | --- |
| `github.repository` | repository: its head and checks, deployments, runs held for a reviewer, branch rules, environments, runners, alerts by severity, who has access, and the names of its Actions variables |
| `github.workflow_run` | workflow's newest run on a branch: every workflow on the default branch, and each on the branches that ran most recently |
| `github.open_pull_request` | open pull request: its head, checks, merge state, review and alerts |
| `github.dependency_run` | owner's last [dependency update run](#dependency-updates) |
| `github.installation` | installation of the App: the repositories it covers and the permissions it grants |
| `github.webhook` | App: the events it is subscribed to, and the newest page of its delivery log |
| `github.allowance` | installation a sweep asked after: its hour before the sweep, and what the sweep spent ([Security](Security.md#a-leaked-github-app-credential)) |
| `github.profile` | connected GitHub account: its public profile and the repositories it stars |

The first three are read and carried together (`ObservationSpec.read_with`), so
they always come from one read.

A repository a project opts in to updates also holds, read by compose-go from
its files alone:

- each service of its apps' Compose files, with the address its health is asked
  at (a scheme, host and port, never a path);
- for each update, every service whose image differs between its base and its
  head, and the files it changes;
- a sign-in proxy's `OAUTH2_PROXY_CLIENT_ID`, the only environment value HQ
  reads from a Compose file;
- each server's Caddy folder and [firewall](#a-machines-ports).

An image only the host's environment completes leaves its app unread, never
blank. An update whose every file the default branch already holds moves no
app, so HQ offers no approval of it.

A failing check says why (`JobFailure`): the step it failed at, the error
GitHub's log marks and the last lines before it, and its annotations. Only a
failing step's log is read (`github_failures.go`), bounded and stripped of
terminal codes. Whether a commit's checks passed is worked out once, in
`github_estate.CommitChecks`.

`hq.platform.application.github_estate` joins a project to its repository by
URL. `findings/repository.py` raises what waits on a person: a held deploy, a
failing default branch, a deploy whose signature was not verified, a serious
alert. A leaked credential is always serious.

### What HQ writes there

| Record | What its action does |
| --- | --- |
| `github.pull_request` | `merge` squash-merges the head a person approved, once every check on it has passed, from the repository's own branch onto its default branch. The controller judges all of that again, whatever HQ approved; a refusal is one of `GitHubMergeRefusal` |
| `github.deployment` | `reconcile` finds or makes the deployment of an app update's apply, by the run its payload names, and posts its state |

Each runs under a token for that one repository. A pull request's record goes
once its merge ends (`ends_with`), and the merge stays.

### The repository standard

`hq.platform.application.repo_rules` holds every repository to a standard read
from the same record: who has access, its deploy keys, its workflow token,
actions pinned to a commit, Dependabot alerts, and no secret kept in a
variable. A public one is also held to what GitHub gives it besides: a
protected default branch, secret scanning, push protection and code scanning.
What a plan does not offer is "not available", never a failure. Notifications
holds one item per check, naming every repository that misses it.

The pinning item gives one `perl -pi` command per file, which pins each
`uses:` line to the commit its tag names now. The command that then requires
pinning follows only when every line was resolved and no workflow is called
from another repository, since it would stop every run that still uses a tag.

### Missed events and uncovered repositories

`github-webhook` is raised when the App's log holds an event HQ stored nothing
of that can no longer reach it, or when the App is not subscribed to an event
HQ takes. The probe every sweep makes reads what the event would have changed,
so nothing stays wrong.

`github-unreached` names each repository HQ acts on that no installation
covers. An installation that grants less than HQ asks for shows in the
connection's credential fix ([Credentials](#credentials)).

### Dependency updates

Renovate updates the repository of each project opted in by
`project.dependency_updates.set`. An owner has one run at a time; an ask that
comes meanwhile waits for its result.

| What starts a run | What it covers |
| --- | --- |
| once a day, or `project.dependency_updates.run` | every opted-in repository |
| Create PR (`dependency_updates.request_open`) | one repository, and the branch to open |
| the registry lists a new tag of an image it manages | that repository |
| its default branch moves while Renovate has a pull request open | that repository |

A run goes from HQ to root and back:

1. `dependency_updates.plan` tells the controller the repositories by owner and
   whether a run is due.
2. The controller mints one token per owner, for exactly those repositories and
   the Renovate grant (`DependencyUpdates`, `controller/host/grant.go`), and
   writes `dependency-updates.json` in its pass's `HQ_CONTROLLER_OUT`. A pass
   with no such directory mints nothing, and the ask stands.
3. Root runs Renovate once per owner in a container that holds that owner's
   token and nothing of the host's (`controller/host/renovate.go`), and keeps
   each branch its report names with the images it moves.
4. The next pass is given that result as the `github.dependency_run` reading.
   Until then the reading's outcome is `handed_off`. The run's unit ending
   asks for it at once.

The hand-off's shape is `Handoff` (`controller/host/handoff.go`):

```json
{"version":1,"runs":[{"owner":"example","repositories":["example/app"],"branches":["renovate/example-2.x"],"token":"…","expires_at":"2030-01-01T00:00:00Z"}]}
```

`branches` is named only beside one repository, and reaches Renovate as
`RENOVATE_CHECKED_BRANCHES`, which opens each as a ticked box of its Dependency
Dashboard would. A token reaches only the hand-off and the run's own
environment file, and no log text reaches HQ.

## Machine roles

`hq.platform.application.machine_roles.ROLES` derives what a machine does from
the tailnet readings: an exit node has its default routes approved, and the
tailnet DNS server holds an address the policy names as a nameserver.

## Infrastructure at a glance

`hq.platform.application.estate.estate_reading` reads the machines, services,
domains and connections once per projection, for the dashboard card,
Notifications and the command center. Every derived read is a registered
resource, so the API, MCP, CLI and SDK answer what the page shows
([API](API.md#what-each-surface-exposes)).

## Trust

HQ never changes a setting that decides who gets in from what it read. Where
the trusted networks admit more of the tailnet's range than it uses, a finding
gives the narrower value for the operator to set (`trusted_networks.py`).

## Credentials

Each connection's credential is least privilege, read-only unless the
connection acts, and HQ manages through it only when its item says so
([Adoption](#adoption)).

`requires` on each reading names members of its provider's table in
`hq.domains.control_plane.permissions`. A member reads as the provider's own
screen names the permission, with the API's name beside it (`api`). The minting
tasks ask for what `credential_reads.credential_permissions` returns: each
reading's `requires`, the reads that are not readings yet, and, for a
connection that manages, the kind's writes. How to mint is in
[Secrets](Secrets.md#minting-a-credential).

HQ learns what a credential holds in one of two ways:

- **Its provider states it**, as the reading its connection kind's `grants`
  names: a GitHub App's installations, a Cloudflare token's policies, a
  Tailscale OAuth client's scopes. Each permission HQ asks for is then proven
  or missing, writes included.
- **By trying.** A refused kind is a missing permission.

### What a credential can see

Each connection's row folds in every reading its credential feeds and every
resource kind a sweep reads through it (`providers.provider_reads`). Each is
one of (`SightState`, `connections/credential_sight.py`):

| State | Means |
| --- | --- |
| **Readable** | read, with its count and age |
| **Partly read** | read, with a declared part refused |
| **Refused** | the provider refused one permission, which the row names, or the whole credential, which the connection says once |
| **Could not be read** | the read failed for another reason |
| **None found** | read, but it listed none of a machine's records it listed there before |
| **Not connected** | nothing here can read it |
| **Never read** | not read yet, or, for a kind read only when asked, what asks for it |
| **Out of date** | its last answer is older than its cadence allows (`hq.platform.application.freshness`) |

A connection HQ reaches itself with no credential, such as a public registry,
folds in what came through it the same way.

A kind no sweep reads is read by the controller applying it. One that declares
`rechecked_every`, such as a certificate, is reconciled again when its reading
falls due. Any other holds what its last apply found until HQ changes it.

A connection whose probe fails says why, as a class the controller assigns
(`FailureClass`):

| Class | Means | Fix |
| --- | --- | --- |
| `credential`, `permission` | the provider refused it | mint it again, or add the permission |
| `address` | something answered that is not the API: a sign-in page, a redirect | the item field that holds the API's address |
| `network` | nothing answered | the machine and the route to it |

## Adoption

A connection observes unless its 1Password item has a `manages` field set to
`1`, which the controller reports. What a credential is granted decides nothing
here: only that field does.

- A record that names its connection needs that connection to manage.
- A record that names none needs every connection of its kind's providers to
  manage.
- Anything else shows everywhere as observed and is never declared, by a sweep
  or by an operator.
- A sweep takes on a kind that stands behind access (`requires_approval`)
  disabled, until a person enables it
  ([Security](Security.md#what-hq-enforces)).

A swept record is a declaration's when their identities match, or when the
declaration was observed holding the provider's own id for it
(`ProviderSpec.provider_id`). So a sweep read before a saved change applied is
never taken on as a second declaration.

"Stop tracking" an adopted record stores a `NotManaged` row (kind, record
token, who, when), and sweeps skip it. "Manage in HQ" clears the row. Both are
audited.

Without `manages` on a connection nothing new is adopted through it; existing
declarations are kept.

## One-time import

Facts no connection knows (costs, purchase dates, notes) enter through the
`hq.import` capability, or `manage.py hq_call` from a shell. It takes
`{"projects": [...], "assets": [...]}`, each record a slug and the fields of
`project.create` or `asset.create`.

- The whole document is validated first, then saved in one transaction through
  the save those capabilities use. One refused record saves nothing.
- `check_only` runs the import and rolls it back.
- A field a record leaves out keeps its stored value, and an unchanged record
  is not saved, so running it again changes nothing.
- Each record gets one `imported` audit event, and the import one more with the
  counts.
- It requires what creating both requires.

A field a connection may derive is listed in
`hq.platform.application.registry_import.DERIVED_FIELDS`; today that is
`Project.public_url`. The import sets one only when the stored value is blank
or already equal. A stored value that differs is kept and reported as `kept`
(the field, the kept value and the offered one), and the import does not fail.
