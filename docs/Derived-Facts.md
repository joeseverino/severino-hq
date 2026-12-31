# Derived Facts

HQ learns your infrastructure from its connections. An operator adds credentials; HQ
reads what they can see, joins it, and says where each fact came from. Nothing
HQ can read is typed in.

This page is for someone adding a reading, or tracing where a fact on a page
came from. Start with [Readings](#readings), the rules every reading keeps.
The sections after it each take one kind of fact, and [Adoption](#adoption)
says when HQ may act on what it read.

## Kinds of fact

| | Where it lives | Who writes it |
|---|---|---|
| Resource | `hq.domains.control_plane.providers.PROVIDERS` | Declared or adopted; HQ can reconcile it |
| Reading | `hq.domains.control_plane.observations.OBSERVATIONS` | Observed only; HQ never changes it |
| Setting | `hq/config/settings.py` | Deployment-local; derived where HQ holds the fact |
| Registry data | Projects, assets | Derived where a connection knows it, else imported once |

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

and read by one Go reader in the controller (`controller/providers/`),
registered in its provider's `admit…` function:

```go
read(r, runtime.ResourceKindCloudflareWorker, r.cloudflareWorkers)
```

`r.cloudflareWorkers` returns `[]runtime.CloudflareWorkerRecord`, the Go type
generated from `WorkerRecord` (`mise run fix:derived`), so a new reading is its
record, its `ObservationSpec`, its reader and an example of it in the example
homelab (`hq/platform/core/example_estate/`), which `test_example_estate` asks of
every kind. A member is added in the record alone. `read` refuses, as the controller starts, a reader that returns
any other type. A resource kind HQ also reads names its record the same way
(`ProviderSpec(record=…)`), and the registry refuses a kind that a sweep reads
and no record describes.

The contract's `SweptKind` is derived from the registry: every reading a
controller takes, and every resource kind that does not say why nothing reads
it. A Go test holds it equal to the registered readers. A reader iterates its
provider's connections (`r.Supplied.Refs`) and stamps each record with its
`connection_ref`, so a reading is attributed to the connection that took it.

Rules:

- **The schema is the allowlist.** Only fields the record model names are
  stored, at every depth (`ObservationRecord.clean`). A provider response is
  never stored whole, and fields carrying secret material (tokens, client
  secrets, environment values, private keys) are never named.
- **A member the reader could not read says so.** It is declared `| None`,
  which the Go type holds as a pointer, and arrives absent. Every other member
  is always sent, an empty list or a zero included, so "read, and there is
  none" and "not read" never look alike.
- **A release that changes what a record may hold reads it again.** A kind's
  `providers.record_fingerprint` hashes its schema and which of its names the
  bridge declares. A job of HQ's start (`cadence.request_boot_reads`) asks a read of each
  kind HQ holds whose fingerprint moved since the last start, or of every held
  kind when none is stored. So records stored under an older contract are
  replaced, never served as current. The fingerprint is stored once the job
  has asked, however the request ends, since a held record its schema refuses is
  never carried: the controller's next sweep reads it in full
  (`github_repositories.plan`).
- **A finding over a reading starts from its connection.** A spec's `facts`
  turns each record into `(key, value)` pairs on the node of the connection
  that read it, and a rule reads them there: `OnEachConnection`
  (`reading_facts.py`) for one thing said per connection, else `fact_values`
  (`findings/model.py`) over the nodes, as `findings/dns.py` does both. What a rule reads already holds
  every connection's node, so a new finding of this kind needs no read of its
  own. A fact is one value: a rule that reads several fields of a record
  together is `gathered` and reads the record as a typed row
  (`github_findings.py`, `reading_facts.ReadingRow`), never a value packed
  into a fact and split back.
- **A refused read is an error.** The sweep stores the kind as unreachable with
  the reason, and the page shows it with `requires`. No records means the
  provider has none.
- **A partial read says so, as a part.** A reading read in pieces declares them
  in `parts` (`ReadingPart(name, label, requires)`, each `requires` a subset of
  the reading's). A resource kind declares them on its provider
  (`ProviderSpec.parts`), such as a zone's TLS settings and registration, or the
  tailnet policy's settings, DNS and services. A reader that cannot read one
  calls `refuse(ctx, part, connectionRef, scope, err)` or `refuseAt(...,
  address, err)` (`controller/providers/provider.go`); the sweep reports the
  kind's `refused_parts` beside its records and HQ stores them
  (`hq.domains.control_plane.reading_parts`). A refused part is never a record
  or a field, so no count includes it. The whole kind on one zone or one
  machine (`scope` its name, `address` its address) is the part `""`. With no
  scope it is the whole kind refused to one connection: HQ keeps that
  connection's last records, and none is taken as gone or skipped. A reader
  goes over its connections with `eachConnection`, which refuses the reading
  only when every one refused, and names each that did. The failure is laid on
  those connections alone, so a reading that needs another service's answer
  first (the open-port test, which lists the containers) names that service's
  connection and no machine's. A refused
  part reads **Partly read** in credential sight, and its permissions join the
  missing-permissions finding and the mint. It is an unreadable fact on every
  subject it could hide something about, and a path hop that depends on it says
  "<part> not read: missing <permissions>". The sweep's result (`kinds`) uses
  the same words, and `Not connected` for a kind no connection reads. A part
  the service does not offer on its subject (a plan without the feature, a
  setting that leaves it off) is refused as `unoffered`: a limit no permission
  lifts, so the kind still reads **Readable**, counts toward no connection's
  state, and says the part beneath it.
- **A join key is a member's type.** A record attaches to a machine, a
  service, a zone or a container through the members typed as what they name
  (`hq/domains/control_plane/observations/join_keys.py`): `Hostname`,
  `MachineName`, `Address`, `ContainerName`, `PublicKey`, `DeviceId`, and
  `Upstream`, the host a record forwards to. Typing the member is the whole
  declaration, for a reading and for a kind HQ declares alike, and nothing else
  parses records to join them. A key that takes work to say (a redirect's names
  only while it is on) is a property of the record whose answer is typed the
  same way. A DNS name and a machine's name are apart, as a Kubernetes kind and
  name are: a reading about the DNS name `homebox` never joins the machine
  `homebox`, nor the other way round. A tailnet device is its id, so two that
  share a hostname stay two.
- **A reading says what it is to its subject.** `relation` is a short
  present-tense phrase shown beside the record's title: "Served by Pages
  project", "Behind Access". `relations` replaces it for a join
  through one kind of key: a tunnel publishes a hostname, and a machine at its
  origin address runs its connector; a container is on a network. Blank falls back to `relation`, then to the
  label. Every registered reading sets one; a test enforces it. A reading
  whose record is the container it names (`ThisContainer`, a container's
  runtime) joins a declared container's node alone, since the machine already
  runs that container; one nothing declares stays on its machine.
- **A reading can link out.** `console` builds the provider console page from
  ids the record stores (an account id, a name), never from a secret; a record
  without them gets no link. A resource kind declares the same hook as
  `ProviderSpec.console`: a tailnet device links to the Tailscale admin console
  by its tailnet address.
- **A reading can depend on what fronts a name.** `fronted_by` names a resource
  kind whose record must front a hostname for the reading to join it by name.
  An edge certificate, for one, serves a name only through a proxied Cloudflare
  record, which says so through `ProviderSpec.fronts`. A zone subject is not
  narrowed: a domain holds its certificates whatever each record does.
  `fronted_as` is the other side: a reading whose provider keeps the DNS and
  certificate of each of its names and serves them at its edge, as a Worker
  answers at its custom domains and workers.dev. Each name is then a route
  fronted as that kind's proxied record is, so its path, its reach, the
  certificate it is served with and what HQ offers to set up for it are
  derived as for any proxied name.
- **A reading can say what it supplies.** `facet` is a service facet
  (`runtime`, `dns`, `proxy`, `certificate`) or `registration` or `network`: an
  edge certificate supplies a name's certificate, a Worker its runtime,
  an address registration who holds the network. `expires` and `issuer` read
  those facts off a record; an issuer is named through
  `hq.domains.control_plane.certificate_authorities`. `short_label` is the
  label under a column that already names the facet ("Edge" under
  Certificate). `describe` puts a few words beside a record on every
  relationship row (a network's driver and subnets).
- **A reading can name services and route them.** `names_services` makes each
  of a record's hostnames a service, marked observed when nothing declares it
  (a Pages custom domain, an Access application, a tunnel ingress, a redirect).
  `redirects_to` reads the host a record sends its names to, which becomes a
  `redirects_to` edge between the two services. `upstream` reads where a record
  hands one hostname on (a tunnel's ingress service).
- **A reading no subject joins is shown on its connection.** One that declares
  no join key (`ObservationSpec.joins_by` is empty) reaches no other page, so the
  connection's row names its newest record on its open line, with its
  `describe` and when it happened: the latest by `at` (an upload, a run's end),
  or its one record. Such a reading words what its records found through
  `describe`.
- **A reading can speak for its connection.** `facts` returns `(key, value)`
  pairs that land on the connection's topology node, where a finding rule reads
  them: AdGuard's filtering off, a plain upstream, a rewritten name nobody
  looked up. A record naming no connection speaks for every connection of its
  provider.
- **One reader per kind, one kind per reader.** The contract tests enforce both
  directions. `read_by` is `controller` for a reading taken through a
  credential, and `hq` for one HQ takes itself from a keyless public registry
  ([below](#readings-hq-takes-itself)).
- **A rationed reading keeps its own clock.** `every` sets how often a reading
  whose provider rations calls is due; the sweeps between carry it without a
  call.

### The DNS query log

`adguard.query_summary` is the only reading taken from a log of what people
do, so the controller reduces it in memory before anything leaves. It keeps one
record per name AdGuard rewrites (your own names), with the count and
how many were blocked. The record also holds the distinct clients (the busiest
ten kept), when the name was last seen and the span covered (up to a day,
bounded by pages read). A rewritten name
nobody looked up gets a record with a count of zero. No other queried name, no
per-query time, answer or upstream leaves the controller, and the schema admits
nothing else. It joins services by name only, never a device by address, so no
page lists what one device looks up. An anonymized log keeps the counts and
refuses the `clients` part; a disabled log is a refused read. A settings
endpoint `adguard.dns` cannot read is that part refused (`upstreams`,
`filtering`, `querylog`, `rewrites`), the rest kept.

### Docker readings

The Portainer credential feeds `portainer.environment` (each environment as a
machine: type, status, agent and Docker versions). Per reachable environment it
also feeds `portainer.network`, `portainer.volume` (named volumes and bind
mounts, with the containers mounting each), `portainer.image` (tags, digests,
the containers running each and the reference each was started from),
`portainer.compose_project` (stacks and compose labels) and `portainer.runtime`
([below](#containers-and-images)). Each record names `host` and
`host_address`, so it joins the machine by either. One container list per
environment feeds all of them within a sweep
(`controller/providers/portainer_readings.go`). An environment that cannot be
read is the whole reading refused on that machine (`scope` the machine,
`address` its address), shown on its page; every environment refusing raises.

### The controller's own machine

Some readings are of the machine a controller runs on and need no credential:
root reads a fact on the host and `hq-host controller` mounts the answer into
the controller read-only. The controller never holds the ruleset, bus or
directory the fact came from. `Readings` in `controller/host/held.go` declares them, a
row each: the kind, and the function that takes it as the contract's records.
Each pass gets one directory (`HQ_CONTROLLER_HELD`) with a document per row,
holding the records or root's reason for none, which is a failed read that
keeps the last one. A row the host has nothing for has no document, and its
kind reads `Not connected` (`hasSource` in
`controller/providers/controller.go`). A row that is `joined` is part of its
kind: the kind's reader merges it with what else says the kind, as the tailnet
daemon's devices are with the Tailscale API's. Each is a kind of its own, never a field
of another kind's record, so a run not handed it cannot store an empty value
over the last reading (`TestEveryReadingOfRootsIsItsKindsReport`).

`host.firewall` is whether HQ's port must arrive on the tailnet interface, one
distilled record.

`host.tailnet_lock` is tailnet lock as the machine's own daemon states it:
whether it is on, whether this node is signed, each key it trusts to sign
(its key, kind, votes and labels) and which machines it filters out. A key is written as `tailscale lock remove` takes
it, `tlpub:<hex>`, as each device's `lock_key` is, so a signer joins the
machine whose device holds it by its key, a member typed `PublicKey` on both
records (`observations/join_keys.py`).
`tailnet_signers.signers()` names each signer's machine, or an unknown signer
where no device holds the key, for the tailnet page's "Signing devices" and the
machine page's tailnet card. `tailnet-lock-server-signs` is serious for a
signer that is a server (`Machine.is_server`: HQ runs on it, a credential opens
it, or a declaration runs on it), since whoever takes it over can add devices
to the tailnet. A daemon that does not answer is a
failed read that keeps the last one and says why.

`host.render_status` is what each secret renderer says about its own runs. Its
record and its findings are in [Secrets](Secrets.md#how-hq-reads-it).

`host.unit` is the state of every systemd unit the repository ships, and of
every other service systemd restarted on its own or holds as failed: one record
per unit. The shipped set is
derived, never listed: `Reported` in `controller/host/readings.go` walks
`deploy/systemd` in the root-owned tree. It takes each shipped unit that is not
a template, and each instance of a shipped template that a shipped file starts
through `Unit=` or wants through `Wants=`, so a unit added to the directory is read once
installed. Root asks systemd for each on the system bus, where every property
has a type (`controller/host/systemd`), and `units` in
`controller/host/unitstate.go` makes it the record. A shipped unit systemd
states in words the contract does not admit fails the read. The one property of
words is `Description`, the title the unit file gives it, read so a page names
a unit as a person reads it rather than by a name systemd escapes
(`run-severino\x2dhq\x2dsecrets.mount`). The repository writes every shipped
unit's title, and another package a foreign service's. The contract admits
one only as bounded, printable ASCII on one line, with no slash, equals sign or
bar. Any other is left out, and the page shows the unit's name.

A loaded service outside the shipped set is read when its `NRestarts` is above
zero or it stands failed, so a loop in a unit HQ does not ship is seen. systemd
counts only its own restarts since the unit was
last started deliberately, and a start or `systemctl reset-failed` sets the
count back to zero. Its record carries `foreign`. What it told systemd of
itself (`STATUS=`, sd_notify(3)) is kept only where the operator wrote the
unit: systemd loaded it from `/etc/systemd/system`, by its `FragmentPath`, never
by its name. A package's unit keeps none, a drop-in or an alias in `/etc`
included, nor does a generated or transient one. One whose name or words the
contract does not admit is passed over, never a refusal of the shipped units.

`HostUnitRecord` in
the bridge contract is emitted from the model of that name
(`hq/domains/control_plane/observations/host.py`): it holds no command line, environment or path, and a
unit that is not installed is a record saying so. Each record carries when it
was read, and a unit's state is judged as of then, never against the present
moment. A reading out of date (`freshness`: two of the slowest sweeps the
controller ever runs) is judged by no rule: `unit-state-unread` says when it
was read and, while the bridge refuses the controller's sweep, why
(`reading_facts.unjudged`).

A read of any kind that fails leaves what HQ held of it said, and judged,
until that is out of date (`facts.stands`); what it does not list is never
taken as gone meanwhile (`paths.reads_whole`). It says nothing of the present
from the first try that fails: whether a container runs, what it uses, whether
a device is online. A reader of such a fact asks `facts.speaks_now`, or reads
its records with `facts.sightings`, which carry when each was read. A container
it cannot speak for is **Not read** (`Running.as_last_read`): its page gives the
state it was last read in and when, a list gives the moment once for each
connection, and no count takes it as running or stopped. With none read, the
API's count of running is null, never zero, and `not_read` counts the rest.

Once a reading is out of date nothing judges by it, and one finding says so:
`connection-not-answering` for the readings through one connection,
`unit-state-unread` for one of HQ's own machine, and `kind-never-swept` for a
kind HQ declares records of, beneath the first where one connection alone reads
the kind. Each record of it is `resource-unchecked` beneath that cause, and
stands by itself only where no cause does.

`hq/platform/application/findings/unit.py` raises its rules on the same
node; the Finding rules page (`/infrastructure/findings/rules/`) lists each with
its bars.

The rules name no unit. `unit-not-installed` judges only the shipped set:
deploying HQ sets up none of a restarting service another package installed,
whose file may well be disabled. `unit-failed` judges both. A renderer whose
own status says its run failed is `render-failing`'s to report, with the failure's class, so `unit-failed` leaves
that unit out and one failure is one finding. `host.render_status` stays a
reading of its own for what systemd cannot know: why a render failed, when the
installed files were last confirmed, and whether Connect is syncing.

A unit that fails does not wait for the next sweep: `severino-hq-events.service`
tells HQ its job ended failed ([Deployment](Deployment.md#units)), which makes
`host.unit` due at once and rings the doorbell, so the next pass reads that
one kind. A unit of HQ's that a pass read running is told as it ends too, and makes the
reading due where HQ still holds it so.

`host.filesystem` is the space on each real filesystem of the machine, one record per filesystem: where it is mounted,
its free bytes (what a process other than root can still write, as `df` counts
Avail) and its size. Root reads it, since a statfs in the container answers for
the container's overlay: `hostcore.ReadFilesystems`
(`controller/internal/hostcore/filesystem.go`) takes each ext4, xfs, btrfs or
zfs mount in `/proc/self/mounts`, one per device, leaves out a mount another
covers, and asks statfs. It sends no device, option or file name, and the
contract admits a mount only as printable ASCII from a slash, with no bar.

`hq/platform/application/findings/filesystem.py` raises
`filesystem-nearly-full` on the same node, one finding per machine naming
each filesystem; the Finding rules page (`/infrastructure/findings/rules/`) holds
its bars.

Both a floor and a share must be crossed: a share alone flags a large disk with
plenty left, and a floor alone flags every small partition, such as a 1 GiB
`/boot`, for good. Where it names one filesystem, a playbook that
investigates it is opened on that mount (`LookInto`, [Declaring a
playbook](Architecture.md#declaring-a-playbook)).

`host.reboot` is whether the machine waits on a restart, one record: whether `/run/reboot-required` is
there, when it was created (statx's birth time), the packages
`/run/reboot-required.pkgs` names, each once, and the shutdown logind has
scheduled, if any. Debian's and Ubuntu's packaging writes the two files when
an update needs a restart to take effect. The scheduled shutdown is logind's
`ScheduledShutdown` property, which `org.freedesktop.login1(5)` documents
and `shutdown -r <time>` sets: root asks `busctl --json=short get-property`
for it, since the container reaches neither the host's `/run` nor its system
bus, and a `dry-` action, which does nothing when its time comes, is nothing
scheduled. `hostcore.ReadReboot` (`controller/internal/hostcore/reboot.go`)
reads both, sending no path or file contents beyond the package names, which
the contract admits only as dpkg spells them, at most 64. A logind that
did not answer is a failed read that keeps the last one.

`host.edge_reboot` is the same of each server whose Caddy HQ manages but the
controller's own, whose restart root reads (`Registry.elsewhere`,
`controller/providers/host_readings.go`), one record each: its
receiver answers the document to its `reboot` operation (`controller/edge`,
version 5 on) over the edge's SSH transport, which the record names as
`connection_ref`. Since it logs in, a page visit never asks for it. A server
that does not answer, one older than version 5 included, is a refused part
scoped to that connection, so every other server's record still stands; the
read fails only when none answered.

`hq/platform/application/restart_flow.py` raises `reboot-pending` on the
controller's machine node for `host.reboot` and on the machine a server's
connection reaches for `host.edge_reboot`.
It says since when, for which packages, and when the restart is scheduled.
Its step schedules the restart with `shutdown -r 03:00`, or, when one is
scheduled, cancels it with `shutdown -c`.

While the flag stands, the finding is the row of the machine's restart
(`restart_flow.RESTART`), one per waiting period, keyed by the machine and
the flag's `since`: Ready, Schedule, Scheduled, Back and Verified. As the
sweep first stores the flag, HQ asks each adopted read that investigates
`reboot-pending` and states no `host.boot`, filed under the restart, and
Ready reads the locks its result counts (`N blocking`); with no such read
adopted, the restart has no Ready. Schedule is the person's once nothing blocks:
the adopted playbook that fixes the rule, its form opened on the machine.
Scheduled waits for logind's time. A reading that holds the flag with nothing
scheduled after a schedule ran is a cancel, which stands at Schedule again.
A reading without the flag is not yet the machine back: `since` is the
flag's birth time, and a flag removed by hand looks the same. Once the flag
is gone, each sweep asks the reads that state `host.boot` (else every one
that investigates the rule) until one does, and Back is done only when that
record's uptime puts the machine's start after the flag. A start from before
it, read after the check, is "Not restarted"; no such read reaching the
machine is "Not checked"; a day with neither stalls. Until Back and Verified
end, the finding stays as the restart's row. Verified reads the same record
(`system_state`, `came_back`, `units_failed`, `oom_kills`). One machine has
one restart: its flag's, else the newest anything was filed under.

`host.rehearsal` is the last release's rehearsal on a copy of production's
data: one record naming the release's commit and
image, whether the rehearsal is under way, passed or failed, each check it ran
with what it found and whether that held, and each page's status, queries,
records and HTML bytes. Root writes it as the rehearsal starts and again as it
ends and prints the Deploy job's `Rehearsal:` line from it. A record root keeps
between passes, as this one and the dependency run's, is none when an earlier
release wrote it in another shape, so HQ keeps what it holds until root writes
the next. The deploy's Rehearsal step reads the record of the image its
deployment names, and a release's snapshot (`release_snapshots`) keeps the
pages when the record names that release.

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

A hostname key joins exactly, a wildcard key one label below it, and a zone
every name under it. The domain page's cards, the service list and pages, and
the topology's reading edges read `readings()`. Each kind's inventory is read
once per page, not once per subject.

A kind that could not be read and could join the subject appears as not
readable (`unreadable_labels`), with its reason. A kind no connection could
read (`connected` false on its inventory row) yields nothing, since it is not a
failed read.

A machine in the tailnet device reading is reached through the tailnet
connection that read it: the record's `connection_ref`, else the tailnet
connections of the controller that took the reading. `machine_catalog` derives
this once; the machine list, the machine page and the connections page read it.

## Request paths

`paths.path_to(hostname)` walks what a request for a name meets, one route per
DNS answer that names it. A route starts at the public record (proxied or not),
a name a reading is `fronted_as` a record, or the internal rewrite. It then meets the provider edge, a redirect, a Pages
project or a tunnel, the proxy host, and the machine and
container behind it. Which kinds
answer each hop is read from the registries (a provider's `facet`, `origin`,
`fronts` and `served_certificate`; a reading's `facet`, `fronted_by`, `fronted_as`,
`redirects_to` and `upstream`). Each hop names the reading and connection it
came from; a kind no connection reads falls back to its declarations, marked
declared. A hop HQ cannot see reads "not read: <kind>, because <reason>".

The certificate is per hop: a proxied name shows the edge certificate, then the
origin certificate the proxy behind it serves; a tailnet name shows the
certificate the proxy serves. A Caddy route's is the one its server shows the
controller for that name in a TLS handshake at the server's own address, the
read a delivered certificate is checked by (`peersAt`). One that has expired, or
whose authority the controller does not trust, still states its name, issuer and
expiry, though it never proves a delivery. A route with none says why
(`ServedCertificate.unread`): a wildcard, a site without TLS, a server that does
not answer, or a certificate that does not cover the name.

The same connection carries one request to the site, and the route says whether
it answered (`CaddyRouteRecord.answers`), by the rule a publish checks its sites
by (`edge.Ask`): a sign-in page, a redirect or a 404 is an answer, and Caddy's
own error for an app it cannot reach is not. It is unset where the site was not
asked, as when its certificate has expired or is not trusted, or where what came
back does not tell, as when Caddy refuses HQ's own address. A service with no
health check of its own stands as that (`service_health`), as old as the reading
of its route.

A proxy host whose upstream is a placeholder (`{http.request.host}:443`)
forwards to whichever host the request names: its record keeps the placeholder
and has no origin, so its path ends at the proxy. A route is a line of its server's own files, so it is observed, never adopted
([Sites from git](Deployment.md#sites-from-git)). An
address on loopback is the machine's it was read on, so `whereabouts.locate`
takes that machine and never guesses one. A container's name, or its Compose
service's, is the one container of that machine it names, and nothing where two
have it.

Which container answers on a port is one index (`whereabouts.holder`), and
nobody types it. The first of these that names one says it:

1. what Docker binds, as the machine runs it now;
2. the address the app's Compose file in git asks its health at, for one on
   the machine's own network, where Docker reports no port: the service's own
   health check, else `x-release.health` of an app of one service;
3. 80 and 443 for a Caddy there, where the server says its Caddy runs;
4. HQ's own port, for HQ's container.

A container that is not running is named only where no running one answers,
as stopped. Two that one source names for a port are both said, and neither is
chosen. A port that an image only exposes is never a holder: `answering` reads
it for a machine's ports, where nobody holds the port and one running container
exposes it. The proxy's hop is named for the container that is its machine's
reverse proxy.

What a service, a machine and a finding say of a
name (`Service.origin`, `machines.served_by`) is read off its path.

A service's page draws each route as its stops (`service_context.walked`):
each hop with what it was last read doing, where that was read, and its
record's edit. `/connection/` draws the same part with the checks the request
settles. What HQ keeps about the name that no route meets is listed after them.

HQ's own names end at HQ, with the address and port the request reached it on.
`paths.hq_path(request)` starts from the caller's device and joins each hop to
the request (`request.path.joined`): the address it came from, the proxy that
forwarded it and its headers, the name it asked for, an Access assertion. Each
hop is proven, contradicted (a finding with its fix) or not shown by the
request, and carries the request standard's checks decided there (each placed by
`standards.Check.hop`). The container step's own check
compares the container Docker started HQ in, read from its mounts
(`request.path.own_container_id`), with the IDs
the container reading lists under that name; its line names how long the
container is up, the commit it runs and its standing.

A container's commit (`Container.commit`) is the one production's deployment of
its image's digest records (`Repository.commit_of`), for an image a repository
HQ reads deploys: an image promoted from its pull request names that head, a
commit no branch holds. Only an image no deployment records is named by its own
label or provenance. HQ's release panel reads the same rule, and says what root's
hq-host found of the signature on the image production runs before deploying
it, as that deploy's outcome in `deploy/outcomes.json` declares it
(`Repository.verification_said`), in the words the container step says it.
`request.path.request_path(request)` is the connection page's projection and
the `request.path` read. HQ also records which devices reached it
(`core.Arrival`: per source device, how it arrived, last
seen and a seven-day count, written at most once per source per
`SEVERINO_REQUEST_PATH_SECONDS`); machine pages show it.

The `service.paths` resource returns the same path to every adapter, and the service
page renders it: a summary, the path hop by hop, what it depends on and what
depends on it, then the parts and raw readings.

## Exposure

`exposure.exposure_of_name(hostname)` reads each route `path_to` walked and
says who it admits, worst first:

- **open**: the internet reaches it and nothing in front asks who is asking.
  The route starts at a record a public provider holds (`public_effect`) and
  meets the edge, or its answer is a public address.
- **gated**: reachable from the internet, but an Access application covers all
  of it. HQ reads that the gate exists, not what its policy admits.
- **private**: the answer is on the tailnet or the private network, or a proxy on
  the route admits only those. A private route says who it admits as its reach
  (`reach.Reach`): tailnet only, or the private network when any answer is a
  local address. A proxy whose address rule HQ read narrows
  that and never widens it (`reach.admitted_network`): a local or public answer
  behind one admitting only tailnet ranges reads tailnet only, and the
  detail names the proxy. A proxy host's rule is read from its server's
  configuration (`controller/providers/caddy_admits.go`): a refusal of
  everyone outside a set of addresses (`not remote_ip`). A route whose rule
  HQ cannot read is said as not read, never as open or closed. That wording is the one the service page's header,
  its path and the services list all show.
- **unrouted**: nothing HQ reads routes a name to it.
- **unknown**: nothing HQ saw routes to it, but HQ has not read every kind that
  could through each connection it holds, or reads no proxy or no DNS at all
  (`paths.reads_every_route`), or the container publishes ports and no
  perimeter check has run on its machine. Unknown ranks next to open: a gap in
  what HQ read is not evidence that the internet cannot reach something.

A container's exposure is the worst of the names routed to it (`serves`) and of
any port it publishes that the host's perimeter check saw answer publicly. The
container that is a machine's reverse proxy (it holds 80 or 443) also takes the worst of every route entering
that machine through an ingress. A route passes through a proxy rather than
ending at it, so without that rule the one container every public name crosses would read
as reached by none. A problem is as urgent as the worst exposure of what it is
about (`exposure.status_at`):

| Status | Open or unknown | Gated or private | Unrouted |
| --- | --- | --- | --- |
| Serious | serious | attention | information |
| Attention | attention | attention | information |

This applies to container advisories and container hardening failures, and the
item says which container is most exposed and how. Information stays off the
notifications. The services list gives each name its reach in a few words, with the
route as its title.

## History

The audit log (`/audit/`) is the one history.
`hq.platform.application.history` lays what each source dates on it, newest
first, and its Source filter picks them apart:

- Through HQ: what anyone did through HQ, from the audit log.
- Outside HQ: when a reading's records changed between two sweeps. The sweep
  writes a `Reading` audit event with counts only, comparing each record as its
  kind's `ProviderSpec.record_spec` would declare it, so a container's uptime is not a
  change and its image is.
- Deploys: the deploys GitHub records.
- Containers: when each container last started, from Docker's inspect.

Read as history (newest first, no search, no action filter), the page folds a run of events into one line ("Created 14
containers"). A run is consecutive events of one verb by one actor on one type
of thing, each within five minutes of the last, with each event behind its
line. Each deploy or container start lands on the page its time falls on. A search, another sort or an action filter lists
the audit rows one by one.

Every condition a resource reports carries `since`, kept while the condition
holds the same way (`hq.platform.application.conditions`), so a drift keeps the
moment it was first seen. The topology gives a drifted declaration that moment
and what the history holds within six hours of it
(`hq.platform.application.history.near`). The drift findings show both
beside the key-level difference, so "Keep the live version" or "Apply HQ's
config" is decided next to the deploy, recreate or edit that likely caused it.

A read is held to every field of the declaration but those
`ProviderSpec.uncompared_fields` names: the ones no sweep reports back, and
each naming the connection HQ reads through, which HQ chooses, so a read through
another connection is never a drift. Every write of a declaration holds it to
the last read at once (`inventory.observe_last_read`): keeping the live version
or adopting settles it on the press, and a record enabled again is judged by the
read that lists it, never by when it was last seen before it was off.

## Contradictions

Each connection reports alone, and each report can be healthy while together
they describe something that cannot work.
`hq/platform/application/findings/contradiction.py` reads the walked paths and
stored readings for its rules, polling nothing; the Finding rules page
(`/infrastructure/findings/rules/`) lists each with its bars and what
resolves it.

A rule that says something is not there raises it only once each kind the
install has that could list it was read whole (`paths.reads_whole`): a read
that failed, or that one connection or one domain refused, leaves the rule
quiet and the unread kind to its own finding. A kind the install has nothing to
read with silences no rule whose claim stands without it, such as a published
port that answers from the internet where there is no proxy. A command that acts on the same absence asks the same
question of it (`paths.unanswered`) and refuses what HQ has not read.

A machine where a container publishes 80 or 443 itself is never called
unserved, since HQ cannot enumerate what it answers for. Removal is
destructive, so a finding never offers it as a remedy.

## Topology

Machines, services, domains and certificates are nodes of their own
(`hq.platform.application.topology_estate`). A controller or target that names
one folds into it; anything else a connection reaches stays a target. One real
thing is one node however many providers keep a record of it: a provider
declares what its record stands for (`ProviderSpec.stands_for`, an entity
reference as Backstage names one), and the record attaches to that node's
`records`, keeping its own revision, state and facts. A machine holds its
declaration and its tailnet device, a domain its zone record, and a
certificate its own record and each record of where it is installed, with an
`installs` edge to each connection its `install_on` names, the one edge
between the two. A finding about an
attached record sits on the node, naming the record as its part. A record
whose provider declares nothing is a node of its own: a service is served
through its DNS records and routes, which may serve several
names. A machine
is reached through the connections the machine catalog names. A domain's join
keys are every name under it. HQ's own service is a service node, running on
the machine the catalog names (`hq.platform.application.hq_self`), the same
answer as the machine page and the services list.

Nothing in the topology names a provider to draw its edges. They follow from
the declarations:

- A reading joins its subject through the members its record types as keys. A machine's keys are
  its names, its addresses and its tailnet device's lock key (`Machine.subject`). The edge comes from the connection that read
  it, labeled with the reading's `relation` and carrying its kind, its age and
  each record as a linked entity; it exists only while the reading does. A
  reading HQ takes itself
  comes from its public registry's node; one whose connection no controller
  reports now comes from a node naming that connection.
- A kind that mirrors live records (`ProviderSpec.sweeps`) is used by the connection
  holding its record, matched by the identity adoption uses and read through
  the record's `connection_ref`, or else the kind's `connection_providers`.
- A reading whose spec `connects` joins the declared containers it names. Two
  declared containers on a user-defined Docker network (not `bridge`, `host` or
  `none`) have a `talks_to` edge naming the network, which says they can reach
  each other (`hq/platform/application/docker_estate.py`).
- A declaration whose spec has a `host` field runs on that machine.
- A connection whose endpoint is a declared container is `answered_by` it
  (`machines.connections_inside`), drawn only for a reader who may see the
  connection.
- A name joins each declared container a request for it passes through
  (`machines.served_by`): the proxy that `routes` it and the DNS server that
  `resolves` it. The edge is the name's, since the container behind the name
  runs without either.
- A domain `records` each record that is in it or names a host under it, and is
  `secured_by` each certificate for one (`ProviderSpec.hostnames`).
- A service is `served_with` each certificate that covers it, which is
  `served_at` each machine a request meets it at (`ServicePath.certified_at`).
- A container or another machine a firewall's rule leads from or to is
  `let_through` by the machine whose firewall it is, and the edge is said as
  its rules (`machine_ports.paths_of`). One that a rule leads from `opens` the
  one it leads to.
- HQ's own service `signs_in` through the service at its issuer's name
  (`settings.OIDC_ISSUER`).

Each edge kind also declares which end stops when the other does
(`RelationKind.stops`), whichever way it points, or that neither does. A
trace follows that: `inbound` to what stops when the focus does, which is what
"Impact" opens, and `outbound` to what the focus stops without. `both` follows
every edge.

A node's last observed time is the newest of what describes it. For a
domain that is the zone record; for a machine, the device reading, telemetry
and containers; for every node, its joined readings and the records it holds
or is served through. A node no sweep or reading can observe says so; one that can but has not
been read says it is not observed yet.

## Relationships

Entity pages are views of one relation graph. `topology.relation_graph` builds
the topology's machines, services, domains, declarations and connections with
the topology's own node and edge code, once per projection, without what only
the topology page needs (health, actions, traffic).
`relationships.relationships_for(node_id)` returns one node's edges in both
directions, grouped by the phrase each says from that node: a service "Runs on"
a machine, the machine "Serves" it, from one edge. Where a name runs is where
its path lands (`ServicePath.answers`): the last address a proxy forwards to,
placed by `whereabouts.locate`, else the machine the walk ends on.
`service_list.served_from` groups the listed services by that machine and
container, and the runs-on edges, a machine's and a container's Serves and the
machine list read that one grouping. A relation one step on is said where its
kind names the step (`RelationKind.said_for`): a container says what the names
it serves are routed, resolved and signed in through, a DNS record the
container behind its name, a service its container's firewall rules.
`topology_model.RELATIONS`
states each structural edge kind's phrase, inverse and rank once. A reading
edge takes its phrase from the reading's `relation` and its rank from its facet
(`READING_RANKS`). So what serves a name comes first, and an overlay with no
facet (Access) last. Each item is a linked entity, with the connection that
read it and when.

A declared container is a subject keyed by `join_keys.container_key`, so every
Docker reading that names it (its networks, mounts, image, runtime and compose
project) joins to it as it joins to its machine. The machine page's Docker
bands (environment, compose projects, networks, where data lives, images) read
the same joined records (`hq/platform/application/docker_sections.py`).

Findings from these readings:

- `container-image-behind`: the machine's own tag now names a different image
  than the container runs; no registry is asked.
- `container-image-untagged`.
- `container-image-unpinned`: an image started by a tag alone, when the
  machine holds its digest and the registry it names was read, so the pin the
  finding names is one anyone can pull. An image built on the machine has a
  digest in Docker's containerd store too, but no registry answers for it, so
  it is not claimed.

An image's findings (`container-image-advisory`, `container-image-update`,
`container-image-unpinned`) are one per image version per machine, naming each
container that runs it, with one step for each compose project
(`hq/platform/application/containers/findings.py`). A version with a move to
make raises its update alone, which carries what the move fixes of what runs
and is as urgent as that is where it reaches more than attention; an advisory
is raised only where the release that fixes it is no move to make. Every
door names a finding by its notification key, so two findings a page tells apart never
share one.

Two findings are about certificates:

- `certificate-expiring`: a certificate a connection reads or a proxy serves, within 21
  days of expiry, serious within 7 where it is in use, on that connection. One
  known to be valid for under 90 days is held to the same share of its own life
  (`certificate_expiry.near`, which every reader that judges a certificate
  asks).
- `certificate-renewal`: a certificate HQ renews, once it is due, on the
  certificate, offering the renewal; serious by the same `near` (`hq/platform/application/certificate_renewal.py`, a step of its
  renewal's sequence).

The machine, service, domain and declaration pages render the section, with
the node's investigations ("Map" and "Impact",
`action_links.topology_investigation_links`), which a notification row whose title
opens the page leaves to it, one "Not readable" line linking to the
connections page, and each source's raw records under a disclosure.

## Links

`entity_links.entity_link(kind, identity)` names a thing for every page: its
label, its HQ page when its kind has one (`NODE_KINDS`), otherwise its provider
console (`console` on the reading or resource kind), marked external. The
`{% entity %}` tag renders its answer and marks the mention `data-entity`.
`kind_label` names a kind in a sentence; a raw kind never renders. A connection
links to its row on the connections page. A tailnet policy alias links to the
machine answering at its address (`policy_links`).

## Readings HQ takes itself

RDAP needs no credential, so HQ reads it rather than a controller:
`registry.address` (who holds a public address) and `registry.domain` (a
domain's registrar and expiry), in
`hq/domains/control_plane/observations/public_registry.py`.
`hq.platform.application.public_registry.refresh` runs as the scheduled
`registry.refresh` job, never from a page.

When each subject is next read is one stored row (`ReadingDue`), and
`hq.platform.application.reading_due` is the only module that moves one. HQ
starts the job when a row is due (`OutboundWork.owed`), and the System page's
"Next due" reads the same rows. A run takes the rows due the longest, a
bounded number of each kind, and stores what it read through the same ingest
as a sweep, so a run with nothing due makes no request. What moves a row:

| When | The row is next due |
| --- | --- |
| a read takes it | in 5 minutes, so one that dies without a word is tried again |
| its answer is stored | its reading's `every` after that run began, so what one run reads comes due together |
| its read is refused, or answers only in part | once it has waited as long as it has been failing, as [a pass's read does](#a-read-that-failed) |
| somebody asks for it, or a container runs its image by another tag | now, and still so if a read that began before the ask ends |

After each report the controller stores, a subject its readings newly name (an
image, a digest, a project, a domain, an address) gets a row due at once, and
the row of one they no longer name goes. Each kind has a row of its own, which
says when its list is next checked with no report. How old a reading is
(`freshness.stale`) is judged without the rows, so one that never came due
would still read as out of date.

Each reading stands as long as what it reads is slow to change (its `every`):

| Reading | Stands for |
| --- | --- |
| who holds an address or registers a domain | a week |
| tags, releases and vulnerabilities | a day |
| a digest's attestations | forever, since a digest never changes |

Each record carries `read_at`, its age. An unconfigured registry is stored as
not connected; one that cannot be reached, as a refused read.

Address subjects are service origins, declared machine addresses and the public
addresses a machine's tailnet client reports among its `endpoints` (not
private, tailnet or documentation). The machine page names each one's holder.
The service list names the holder of a public origin address. The domain page
falls back to this reading for a registration's expiry when the registrar
is not read; auto-renew is then unknown, and the page says so.

### Rows of a controller's pass

What a controller's pass reads has rows of the same table
(`hq.platform.application.sweep_verdict`): one for each kind and for each step
that reads no kind, and one for each thing read apart from its kind, which is
each repository, each connection that logs in to a machine, and each
repository or branch a dependency run was asked for. Whether a pass is due is
one query of them, and when the next one is another.

Each of these rows holds two moments, since how often it is read depends on
whether somebody is there. `due_at` always counts. `soon_at` counts while HQ is
used and, for a repository and the tailnet policy, while the events that keep
it current are not heard. The query picks which count (`reading_due.Reach`), so
a person arriving writes nothing.

| When | The rows |
| --- | --- |
| a pass begins | each due is due again in 5 minutes, all of them in one statement, so no two passes take one |
| its report is stored | each kind it read is due its interval after the pass began: an hour in use and 12 hours idle, or its own `every` |
| a read is refused | once it has waited as long as it has been failing ([below](#a-read-that-failed)) |
| a repository was left unread for the allowance (`left_unread`) | due in 5 minutes |
| somebody asks | now, a kind with its own `every` only when the ask names it |
| an event says it changed | now, or, where its last read failed, once it has waited; a reading only some of its events change (`InboundSpec.where`) by those alone |

What a pass reads by (the accounts, repositories and calendars HQ names to it,
`sweep_verdict.SweepPlan`) is handed to it as it begins, in the transaction that
takes what is due. So it holds everything written before the pass began, the
pass's own work included, and an ask the pass answers is never read by an older
plan. The bridge's `registry`, which the controller asks for as it starts,
holds declarations alone.

A pass reads and reports what was asked for first, by itself
(`SweepRead.asked`), and then what the clock made due. It takes both in one
statement and dates both by that moment, so nothing is asked of a provider
twice. The clock's reads give way once the doorbell rings
(`controller/runtime/sweep.go`): each provider ends with the kind it is on, and
one GitHub repository, what is read is reported, and the pass the ring starts
reads what was asked for first. A kind left out is due again 5 minutes after it
was taken, and each pass reads at least one of each provider's, so rings never
starve the clock. The running pass does not serve the ask itself, since the
plan and the host's files it was given are older than it. controller-runtime's
[priority queue](https://github.com/kubernetes-sigs/controller-runtime/blob/v0.25.3/pkg/controller/priorityqueue/priorityqueue.go)
puts a watch's event ahead of a resync the same way, and interrupts neither.

An ask is the row it moved. What waits, since when and for what is read back
from the rows a read is owed of (`read_requests`), and an ask ends as a read
that began after it does, whether it was stored or failed. An ask of a
connection, or of every one, has a row of its own beside those, which goes
once each read it asked for has ended.

What a release makes due comes with a moment of its own: what its snapshot is
taken from, once its container has settled, and the events Worker, once the
run that deploys it ended. Both are asked for as the reading that says so is
stored (`sweep_verdict.ask_for_release`).

### A read that failed

A read that failed is tried again once as long has passed since that try as it
had been failing by then (`reading_due.failed`), so each wait is as long as
all before it:

- the row's own clock tries again after 5 minutes at least;
- an event has it read with no such floor, so the first ones after a failure
  read at once;
- neither waits longer than an hour, except for a moment its service named
  (`retry_at`), and the clock waits no longer than the row's interval;
- a person's or an agent's ask reads at once.

The row holds when the failing began (`failing_since`), and the first read
that answers clears it. A container that dies and starts each minute is then
read each minute while the connection it is read through answers, and in the
end hourly while it does not.

### Rows of a panel or a record

Two things no pass reads have rows as well. A dashboard panel's reading is due
again 5 minutes after it was read, and only the dashboard's opening asks for
it. A record that only its reconcile reads again (`ProviderSpec.rechecked_every`)
is due that long after, or as an event says it changed, and the controller's
schedule then queues its reconcile.

### Containers and images

The same refresh reads, keyless, what a running container's image is and
whether it is current.

- `registry.image` is each image a container runs, read from its registry over
  the OCI distribution API with an anonymous pull token
  (`hq.platform.application.oci_registry`): the tags that carry a version, and
  the build labels naming the source repository.
- `registry.upstream` is each GitHub repository an image names that way, or
  lives under in `ghcr.io`: its recent releases and published security
  advisories with their version ranges and fixes
  (`hq.platform.application.github_public`). Upstreams are chosen from the
  images just read, and fewer per run, because GitHub allows an address few
  anonymous calls an hour.

Every host a registry read touches is named by someone else (the image, the
token challenge, a redirect to a CDN). So each request is HTTPS to a name
resolving only to public addresses, a token never follows a redirect to
another host, and a response is size-capped.

`hq.platform.application.containers.running` joins them per running container:

- the version it runs (the tag, or the tag its digest was pulled as);
- newer tags of the same shape (`1.31.3-alpine` is compared only with
  `N.N.N-alpine`);
- the advisories whose range holds that version. A stated fix at or below it
  clears an open-ended range, and a range that cannot be read is "not known",
  never "not affected".

HQ's own image answers from the GitHub App's reading of its repository
instead: the production deploy, whether it passed its checks, and, for whether
anything is newer, whether the default branch has moved past it. Which
container is HQ's is derived (`hq_self.own_container`).

An image no container runs is one to remove unless HQ keeps it
(`docker_estate.kept_names`): HQ's own, whose earlier releases each deploy
prunes, and each image the release pins under `deploy/` (the automation
worker's, the dependency run's), which hq-host runs only from the copy the host
holds. The finding about the rest removes them by name, never with `prune -a`.

How many containers a machine has, and how many run, is counted once from the
sweep (`ContainerCount`): the machine page, the machines list, the containers
page and the dashboard all read it.

The containers page, each container's page and each machine's container table
show one `ImageStanding`. Notifications holds one item per affected image
and version, and one for every image with a newer release.

With a `HEAD` of the manifest, the refresh also resolves the digest each
running tag names now and the digest of the newest tag of its shape: what a
person updating by hand would pin, and whether a running tag has been rebuilt
since it was pulled (`moved_to`). The digests whose packages are read are
what runs, what its tag names now, and what its update moves it to. A digest that could not be read makes its image due
again on the next run.

`registry.digest` is what the publisher attached to each of those digests,
read once (`hq.platform.application.oci_registry.attestations`,
`hq.platform.application.attestations`). It is the in-toto statements BuildKit
puts beside a platform's manifest, and where those hold no SBOM, the one
`cosign attest` put beside the image, from which HQ keeps the SBOM's package URLs,
which of them are the main modules its Go binaries were built as (the Go
packages the others are dependencies of), and the SLSA provenance's source,
commit, builder and base images.

They are metadata beside the image, never a layer of it: nothing is pulled and
nothing runs. HQ checks no signature on the statements, cosign's included, so
they are the publisher's word, and the page says "states", not "proves".

An image whose own list is not to be had, since its registry keeps it private
or its publisher attached none, is checked by the list of the image it was
built on, where its labels name one and its digest
(`org.opencontainers.image.base.name` and `.base.digest`), and says so. The
label is the publisher's claim, a base named by its tag alone is not read, and
what the image adds to its base is not checked. HQ's own is one: Compose names
the public host image, to which a composition adds only its extensions' wheels.

`registry.vulnerabilities` is those packages checked against OSV
(`hq.platform.application.osv`), keyless, one batch per thousand packages.
OSV decides which records affect each version. A Debian or Alpine package is
asked about as the source package it was built from, at that package's version
with its epoch, since that is what their advisories name. A main module versioned by a
Go pseudo-version is not asked: OSV orders Go versions by SemVer, where
`v0.0.0-<time>-<commit>` precedes every release, so a build from an untagged
commit would match each advisory its project ever fixed. Grype declines the
same comparison by default. Its project's own advisories are matched against
the image's release instead. Each vulnerability's detail is read once and
kept until OSV modifies it: the id, its aliases, the package and installed
version, the fixing versions, and its severity (`osv.severity`): the
distribution's own word for its package (Debian's urgency, "unimportant" for
one that is no risk as Debian ships it), else the database's, else the worst
of its CVSS 3 and 4 vectors, which judge the project's code wherever it runs. A
page reads one vulnerability once per package: records naming each other as
aliases (a GHSA id and its GO id) are one finding, under the rated one's id.

What an image is built from is known, most trusted first, from the container's
declaration (`source`, for an image that does not say), the image's label, its
provenance's stated source, the GitHub repository its SBOM's main modules
are paths in, then the GitHub registry it lives in (`containers.source_of`).
The page says which, and the upstream reads follow it. An image is vulnerable
when the release its update moves it to (`ImageFindings.aim`, its update
state's plan) is clear of something known against its version: an advisory on
its source whose range leaves that release out, or a critical or high
vulnerability in its packages gone from that release's packages
(`ImageFindings.fixable`). Every note of what a release fixes names that
release, and an image no update moves claims no fix. One no release is known to fix,
whichever told HQ of it, is shown as such, with no warning tone, not counted
among the vulnerable, and raised once a release fixes it; an unrated one is
shown, never raised. Where nothing serious in its packages has a fix, the
count says "none fixable", and the list opens from it.

HQ's own image has no such release to name, and raises nothing: each build
applies what Debian has published, so a fix comes with the next release
whatever it changes, and `lint:audit` reads the advisories against the
locked Python and Go packages daily.

`portainer.runtime` is how each container is run, from Docker's inspect
through Portainer: user, privilege, capabilities, host namespaces, security
options, devices, mounts, port bindings, limits, restart policy and health
check. It is built field by field, so the environment, command line and labels
the inspect document also carries are never stored. HQ's own container on the
host's network fails "Not on the host network" by design
(`containers.standard._required`, [why](Deployment.md#network-exposure)). So
does its machine's reverse proxy, which every site there is reached through, and
which publishes 80 and 443 on every interface by design where it has a network of
its own.

Beside its limits, a running container's record carries what it used, from one
one-shot stats sample per sweep (`stream=false&one-shot=true`, the same
Portainer read the dashboard glance takes):

- its memory, counted as the cgroup's anonymous memory where Docker reports it
  (production's own reading, the one `perf --image` compares with) and
  otherwise as usage less inactive file cache, `memory_usage_basis` saying
  which;
- its CPU counter, with when it was sampled.

A one-shot sample's counter is all the CPU since the container started, so it
is never shown as current use. HQ takes `cpu_percent`, a share of one core,
between the sample it last stored for the same run of the container and the
new one as it stores the reading (`ObservationSpec.from_last`). There is none
until two sweeps have sampled it.

The glance takes its share the same way, across two samples of each container
200 ms apart. The container page shows both against its limits, and the
`containers` resource carries them as `usage`.

`hq.platform.application.containers.standard` holds each container to a
standard over it (`hq.platform.application.standards`, the primitive the
repo rules use too):

| Check | Examples | Raised |
| --- | --- | --- |
| reach over the machine | privilege, the Docker socket, the host's process namespace, confinement off, a writable system path, a machine-level capability | serious and queued, one item per check naming every container that fails it |
| hardening | a non-root user, no-new-privileges, its own network, bound ports, a memory limit, a health check | shown and not queued |

`hq.platform.application.supply_chain` holds the image to a second standard:
pinned to a digest, its source known, its build described, its packages
listed, no fixable serious vulnerability, no fixable advisory, its
tag still naming what runs. A check HQ could not read is unavailable, never
failed.

`hq.platform.application.upgrades` plans an upgrade for every container with
something newer published, and changes nothing. Its target is the move the
container's update offers (`app_updates.plan_for`): the pin its open pull
request or its default branch names, else the newest release published, so a
card's title and its risk are of one move. A plan holds:

- the target by digest, and the size of the move;
- which of the running version's known vulnerabilities (its advisories and
  its serious package findings) it clears, and what
  it would bring of its own (the two digests' OSV readings compared);
- whether the move is recommended: it brings nothing of its own. A finding's claim, its
  action and its steps all read that one answer;
- the writable mounts that hold its data;
- what would verify it (its health check, a request to each name it serves);
- every reason it cannot go ahead yet, each a `Blocker`, an id and a reason
  (`_blockers` in `upgrades.py`).

A separate list says what keeps it from applying without a person
(`_not_automatic`): every blocker, what is not known about the target
(`_unvetted`), and the bar only a vetted patch with a check that shows it
works clears.

`hq.platform.application.app_updates` reads each open Renovate pull request
that changes a file under `compose/<app>/`. The app is that directory, never
the branch or the title. Each `image:` line the diff takes out and puts in is a
pin, under the service whose key stands above it. A pin moves a container when
one of the container's compose files ends in the app's directory and that file's
name, and the container runs the pin's image, under the same service where both
name one. What a pin fixes and brings comes from the judge plans use
(`upgrades.weigh`), run against the new pin's own OSV reading. A pin whose
digest is not scanned yet says so and is never shown clean, and the registry
reading lists each pin's digest for scanning. A diff GitHub leaves out is still
an update, marked unreadable, with no pins. The container page, the image
card, the repository's update rows and the `app_updates` resource all read
this one answer.

## A machine's ports

`machine_ports.py` says each port open or held on a machine once: what holds it,
who its firewall lets in and why, who the tailnet lets in, and where that leaves
it (`PortState`). A port a container publishes on loopback alone is a row apart
from what a path from elsewhere opens there. The machine's page, the page of each app there and the
`machines` resource read it.

A machine's firewall is a list in the repository that holds its Caddy folder:

| File | What HQ reads of it |
| --- | --- |
| `firewall/<server>/paths.yml` | each path: `name`, `from`, `to`, `reason`, and `port`, `protocol` and `fixed` where given: HQ requires the path, so its row says so and its change warns |
| `firewall/<server>/apps.yml` | each app by its Compose folder: its `port` and those `published` |
| `firewall/<server>/names.yml`, `firewall/names.yml` | what any other name `is` (a plain name, "NAS", as a table shows it), its `port`, and its `ip` where it is elsewhere |

The controller reads them in the query that reads the Caddy folders
(`firewall_list.go`), each value held to a shape and a length. A list with one
entry it cannot read is a fault that names the file, and none of it is shown.
A machine with no list has its ports without a word on its firewall.

A list says what git holds, never what the machine runs. The commit applied is
read from the playbook that previews each head, covers the list's files and runs
on the machine: the newest one it applied there or found in place (`settled_at`).
Where a file of the list differs from that commit's, the page says git is newer.
SSH is left to the server's setup, so its row names nobody.

## GitHub

The controller reads `github.repository` through HQ's GitHub App: one
installation token per repository, read-only permissions only, minted for each
read. A record is a repository's head and its checks,
workflows waiting on an approval, and deployments with the steps each ran
before deploying whose names begin "Verify". A repository a project opts in
to updates also holds each app's Compose files under `compose/<app>/` on its
default branch, its open Dependency Dashboard (the issue under that title
the App's bot opened, the login its update run opens pull requests as, held
as `updater`), and for each update every
service whose image differs between the pull request's base and head, read
by compose-go, the loader Docker Compose uses, from those files alone, with
the address its health is asked at (scheme, host and port, never a path) and,
for a sign-in proxy, its `OAUTH2_PROXY_CLIENT_ID`, the only environment value
HQ reads from a Compose file. An
image that needs a variable only the host sets leaves its app unread, never
blank. With them it holds each server's Caddy folder (`reverse-proxy/<server>/`)
and its [firewall](#a-machines-ports). It also holds branch rules,
environments, runners,
alert counts by severity, who has access (collaborators,
deploy keys, the default workflow token, Actions settings), and the names of
its Actions variables. Each part is refused on its own where the repository's
plan offers none, and says so.

The same pass reads two more kinds, each record naming its repository, so an
agent reads them through the `readings` resource like any other.
`github.workflow_run` is a workflow's newest run on a branch: every workflow
on the default branch, and the newest of each on the ten other branches that
ran most recently, with its head commit, status, conclusion, link and each
job's conclusion. `github.open_pull_request` is an open pull request: its head
and base, its author, the repository its head lives in, its head's checks,
and the open code scanning alerts on its merge ref by severity. An update's
also holds the files it changes with the app directory each lies in, how many
GitHub says it changes, and, while its checks fail, what the update run's
artifact problem comment says it could not update. Its `pull_states` part, one GraphQL
query a repository, reads GitHub's merge state and review decision, which every pull
row says as what it waits for (`PullRequestRecord.waits_beside`), each check and
an update's files; a token without Contents, Pull requests, Checks, Commit statuses
or Actions read refuses that part alone, and HQ then lists no update of the
repository. In a repository opted in to updates, a second query of that part
asks each update's files by blob, on the default branch's head and on its own, and
an update whose every file is the same on both moves no app, so HQ offers no
approval of it: GitHub compares a pull request with the commit it branched from,
and still counts a change the branch has since taken. A file read on neither side,
a renamed one, or a list GitHub cut short leaves the update standing. Whether a commit's checks passed is worked out once
(`github_estate.CommitChecks`), over each check as it was read and as GitHub's
events told of it since. The three kinds are asked for, read and carried together
(`ObservationSpec.read_with`), so a repository and its runs and pull requests
always come from one read.

Each failing job of a workflow run, on the default branch, an open pull
request's head or another branch's newest run, says why it failed, each job
read once a pass: the step it failed at, the error GitHub's log of
that step marks, and the step's last lines of output before it
(`github_failures.go`). Only a failing step's log is read, one call each,
through the signed link GitHub hands out, which is sent no credential; the
cut is bounded in lines and characters and stripped of terminal codes, and
pages show it as text.

A `github.pull_request` record is one pull request at the head commit a person
approved. Its `merge` reads that head's checks and merges only once every one
has passed, then squash-merges it naming the head, under a token for that one
repository with Contents and Pull requests write. GitHub refuses once the head
moves. The merge reports the merge commit (`merge_sha`), or a refused
merge's reason (`refused`): `head_moved`, `not_mergeable`, `checks_failing`,
`checks_pending`, `not_planned`, `not_installed`, `from_fork` or
`not_default_branch`. The record exists only as the merge's
target (`ends_with`), so once the merge ends, however it ended, the record goes
and the merge stays, filed under the update, with its record unset.

A `github.deployment` record is an app update's newest apply on one machine:
its repository, the environment named for the machine, the commit, the run
and the state its status is to say. Its `reconcile` finds that commit's
deployment to the environment whose payload names the run, makes one where
none does (the default branch never merged in, no status context required),
and posts the state with the run's page as its log, unless its newest status
says it already, under a token for that one repository with Deployments
write. It reports no status: GitHub's `deployment_status` event and the
repository's reading, whose deployments each name the run their payload
carries (`run`), say how it stands.

`hq.platform.application.github_estate` joins a project to its repository by
URL and queues what waits on a person: a deploy held for approval, a failing
default branch, a deploy that refused an unsigned image, serious alerts. A leaked credential counts as serious whatever its
scanner calls it, since anyone who reads the code can use it. An alert item
links to GitHub's list for each part holding alerts (code scanning,
Dependabot, secret scanning; `ALERT_PAGES`), the worst first.

`hq.platform.application.repo_rules` holds every repository to a standard
derived from the same record. Every repository is held to this: only you have
access, deploy keys read-only and in use, a read-only workflow token that
approves nothing, actions pinned to a commit, Dependabot alerts on, and no
secret kept in an Actions variable (a name that says it holds a credential and
not that it is public). A public one is also held to what GitHub gives it besides:
pull requests required, the default branch protected from force pushes and
deletion, secret scanning, push protection, code scanning. What a plan does
not offer is "not available", never a failure. Notifications holds one item per
check not met, naming every repository that misses it.

The `workflow_pins` part reads the `uses:` lines not pinned to a commit, in
each workflow and each local composite action (`.github/actions/*/action.yml`),
and the commit each tag or branch names now. It also names each workflow
called from another repository (`owner/repo/.github/workflows/x.yml@ref`).

It uses the same token with Contents: Read-only and resolves each action and
tag once per sweep. A commit read for one repository serves the rest, and a ref
one repository could not read is asked again by the next. A repository with no
`.github/workflows` (GitHub answers 404) has nothing to pin, which is not a
failed read.

The pinning item offers one `perl -pi` per file, the same on macOS and Linux,
where `sed -i` differs. Each edit replaces only an uncommented line whose key
is `uses:`, with `owner/action@<sha> # <tag>`, keeping its indentation and
line ending.

The command that requires pinning follows only when every line could be
resolved and no workflow is called from another repository. Requiring it first
would stop every run that still uses a tag. It also applies to what a called
workflow uses, which HQ does not read, so the item says to check those first.
A repository whose workflows were not read gets the reason instead.

Watching shows the signed-in person's GitHub profile and the repositories they
star, from the controller's `github.profile` reading. That reading comes from
GitHub's public API, under a GitHub App token that reads one covered repository's metadata where an
app is connected, for its allowance, and anonymously where none is. Whose profile is the GitHub account they connected
(`hq.platform.application.linked_accounts`), never one typed into HQ;
`hq.platform.application.github_profile.plan` hands the controller those
accounts and says when the reading is due. Refresh asks for a read now; no
request reads GitHub.

### Dependency updates

A project opted in by `project.dependency_updates.set` has its repository
updated by Renovate once a day and when somebody asks
(`project.dependency_updates.run`), and Create PR asks a run of one
repository (`dependency_updates.request_open`), its ask's subject naming the
repository and the branch Renovate is to open. HQ asks one of a repository
itself when the registry lists a new tag of an image it manages, and when its
default branch moves while it holds an open pull request of Renovate's, since
that push may already hold what they offer. An owner has one run at a time: an
ask that comes meanwhile stands, and is run once that one's result is read.
`hq.platform.application.dependency_updates.plan` hands the controller the
opted-in repositories, grouped by owner, whether a run is due, and
`last_started_at`, the latest run HQ holds; for Create PR's ask, the one
repository and its branches. When one is due the controller
mints one installation token per owner. Each names exactly that owner's
repositories and exactly the Renovate grant (`DependencyUpdates` in
`controller/host/grant.go`, held to `deploy/github-apps.json`). It writes them,
mode 0600, to `dependency-updates.json` in the directory root gives the pass as
`HQ_CONTROLLER_OUT`:

```json
{"version":1,"runs":[{"owner":"example","repositories":["example/app"],"branches":["renovate/example-2.x"],"token":"…","expires_at":"2030-01-01T00:00:00Z"}]}
```

`branches` is named only beside one repository, and reaches Renovate as
`RENOVATE_CHECKED_BRANCHES`, which opens each as a ticked box of its
Dependency Dashboard would. A pass given no such directory mints nothing,
logs why and names the run's repositories left unread, so its ask stands. Root runs Renovate with `reportType` `file`, reads each branch's
`result` and `prNo` from the report, with each image its upgrades move (of the
`docker` datasource): the package file, the image (`depName`), the tag and
digest it moves to (`newValue`, `newDigest`) and Renovate's `updateType`, an
upgrade out of shape left out alone, with a line in Renovate's log naming
its field.
Root records each owner's result as the reading's own record, which the next
pass is given; its `outcome` is `ok`, `failed` or `timeout`. The run's
unit ending is told to HQ as a `dependency_run` host event, which asks the
reading at once. The
`github.dependency_run` reading is one record per owner: a run handed off
(`handed_off`, until its result comes back, so the plan does not hand it off
again), or the result once it started after `last_started_at`. A token reaches
only the hand-off file, and no log text reaches HQ.

The `github.allowance` reading is one record per App installation a sweep
asked after: its hour before the sweep began and what the sweep spent. HQ sets
`others_spent` and `others_since` as it stores it, from the same
installation's last record of the same hour, and the connection's node carries
the `github-others-spent` fact once that passes the usual
([Security](Security.md#a-leaked-github-app-credential)).

The `github.webhook` reading is one record per App, read as the App itself:
the events it is subscribed to (`GET /app`) and its delivery log's newest
page (`GET /app/hook/deliveries`), each attempt with GitHub's `guid`, which
every attempt at one event shares and `X-GitHub-Delivery` gives HQ's stored
event (`InboundEvent.delivery_id`). Neither call needs a permission. An event
is missed when HQ stored none of it and its newest attempt failed, or was
answered longer ago than a channel takes to go silent. The repository probe
every sweep runs reads what it would have changed, so the `github-webhook`
finding only names it, and opens the Events page; it also fires when the App
is not subscribed to an event `INBOUND` takes from it, and opens the App's
settings page.

The `github.installation` reading is one record per installation of the App:
its account, the repositories it covers (`GET /installation/repositories`,
every page, under a token that reads metadata alone) and every permission it
grants (`GET /app/installations`, as the App itself). These are the calls the
repository read already makes, once per sweep for both, and nothing new is
granted. The `github-unreached` finding fires for each repository HQ acts on
that no installation covers: an extension's source repository in the
composition set, the repository HQ deploys from, and each project opted in
to dependency and app updates, which Renovate's run covers. It opens the
installation's settings, or installing the App where its account has none.
An installation that grants less than HQ asks of the App
(`ConnectionKind.grants`) adds what it lacks to the connection's credential
fix, which `credential-missing-permissions` says, with GitHub's step: accept
the App's new permissions on that installation, after first adding them to
the App's registration where no installation grants them.

## Machine roles

What a machine does is derived from the tailnet readings by the
rules in `hq.platform.application.machine_roles.ROLES`. An exit node has both
default routes approved, read from its routes alone by
`TailnetDeviceRecord.exit_node_approved`, which the machine page's Tailnet card and the
tailnet findings read too. The tailnet DNS server holds an address the
policy names as a nameserver. The machine list, the machine page's Serves card
and search read `Machine.roles`.

## Infrastructure at a glance

`hq.platform.application.estate.estate_reading` reads the machine catalog,
the service catalog, the zone names, the connection rows and the joined
readings once per projection. The dashboard's Infrastructure card, the notifications (offline machines, managed certificates in their renewal window) and the
command center's results read it. Every derived read is a registered
resource, so the API, MCP, CLI and SDK answer what the page shows
([API](API.md#what-each-surface-exposes)).

## Trust

A derived value that decides access (the OIDC issuer, trusted networks and
proxies, allowed hosts) is a suggestion until an operator pins it, and a
derived set may only narrow what is configured. Drift from a pinned value is a
finding. Everything else is derived and shown directly.

## Credentials

Each connection's credential is least privilege, read-only unless the
connection acts, and HQ manages through it only when its item says so
([Adoption](#adoption)). Probing is how HQ learns what a credential can read: a
refused kind is a missing permission.

`requires` on each reading is a tuple of members of its provider's table in
`hq.domains.control_plane.permissions`, and a part names its subset in `parts`.
A member reads the way the provider's own screen names the permission, where
the operator grants it. The API's name stands beside it where the two differ
(Cloudflare's dashboard says `D1 Edit` for the API's `D1 Write`). Each table
cites the provider's documentation it follows. The registry refuses a
permission written as text, and the controller names a Tailscale scope by the
constant the bridge contract carries (`TailscaleScope`). The minting tasks ask for the API name of every
member `credential_permissions` in `hq.domains.control_plane.credential_reads`
returns: each reading's `requires`, the reads that are not readings yet, and
the connection kind's `writes`.

A credential granted at its provider states what it holds, read as the
reading its connection kind's `grants` names: a GitHub App's installations,
and each Cloudflare token's own policies, read through Token Details with API
Tokens Read. Once that reading answers, it is the whole of what the credential
holds, so each permission HQ asks for is proven or missing, writes included. A
permission missing there is added to the credential it has, by the step its
provider's `grants` gives; only a credential refused or expiring is minted
anew.
Minting is in [Secrets](Secrets.md#minting-observer-credentials).

### What a credential can see

Each connection's row folds in what its provider's credential can see: every
reading it feeds and every resource kind a sweep reads
(`providers.provider_reads`). A kind nothing sweeps
(`ProviderSpec.sweeps`) is not listed. Each kind is one of:

- **Readable**, with its record count and age.
- **Refused**. The controller reports `refusal` on the kind. It is `permission`
  when the provider refused one permission, and the page offers "Add <requires>
  to see <label>". It is `credential` when the provider refused the credential
  itself (invalid, expired, locked out, used from a refused location), and the
  row says so once for the connection.
- **Partly read**: read, with a declared part refused; the missing permissions
  and the parts they would show are named.
- **Could not be read**: the read failed for another reason, shown with its
  error.
- **Not connected**: the controller holds no connection that can read it, or,
  for a reading a playbook's run states, none was ever stated and no adopted
  playbook would.
- **Never read**, or, for a kind read only when asked
  (`ObservationSpec.on_open`), what asks for it ("Read when an address is
  looked up"): it is owed nothing until someone asks, so the readings'
  summary does not count it.

A connection HQ reaches itself with no credential (a public registry, the
weather service) folds in the same way what came through it: each reading
whose `ObservationSpec.provider` names its kind, taken on HQ's clock or when
a page opens (`providers.keyless_reads`, `connections.credential_sight.read_through`). Its state and age are those readings', and
its cadence the slowest of theirs read on a clock.

A readable kind older than its cadence allows reads **Out of date**
(`hq.platform.application.freshness`): two of its cadence, or of the slowest
sweeps an idle HQ makes where those are further apart, so quiet hours alone
never put a reading out of date. The services page's provider readings
use the same words, through `connections.credential_sight.standing`.

A kind no sweep reads is read by the controller applying it. One whose
provider declares `rechecked_every` (a certificate, whose installs change
without HQ) is reconciled again once its reading falls due, and only reads
**Out of date** once that check is a sweep's tolerance late. Any other holds
what its last apply found until HQ changes it.

A connection whose probe fails reports why as `failure`, a class the controller
assigns where the request failed (`FailureClass`, `controller/runtime`). The
class is `credential` or `permission` (HTTP 401 or 403, or the provider's own refusal),
`address` (the address answered with a sign-in page, a web page or a redirect
elsewhere, not the API), or `network` (nothing answered). The
`connection-not-answering` finding's fix follows it: the mint command, the item
field that holds the direct API address, or the machine and route to check.

Providers with no connection are listed once under "Not connected", with the
readings a connection would let HQ see. Each reading is also listed under its
connection's "Reads".

## Adoption

A connection observes unless its 1Password item has a `manages` field set to
`1`, rendered as `<PREFIX>_MANAGES=1`; the controller reports it with each
connection. What a credential is granted decides nothing here: only that
field does.

Only a record read through a connection that manages is adopted, by a sweep or
by an operator. A record that names its connection needs that connection to
manage; one that names none needs every connection of its kind's providers to
manage. Anything else shows everywhere as observed and is never declared.
A sweep takes a kind that stands behind access (`requires_approval`) on
disabled, until a person enables it
([Security](Security.md#what-hq-enforces)).

A swept record is a declaration's when their identities match, or when the
declaration was observed holding the provider's own id for it
(`ProviderSpec.provider_id`, a DNS record's `record_id`). A sweep read before a
saved change applied still finds the old value under that id, and it is never
taken on as a second declaration.

"Stop tracking" an adopted record stores a `NotManaged` row (kind, record
token, who, when), and sweeps skip it. Managing it again ("Manage in HQ") clears the row. Both are audited.

A deployment that relies on a sweep adopting sets `manages` to `1` on each
connection it adopts through; for Cloudflare that is the production Cloudflare
DNS connection. Without it nothing new is adopted; existing declarations are
kept.

## One-time import

Facts no connection knows (costs, purchase dates, notes) enter through a single
import: atomic, audited per record, idempotent by slug, with a dry run.

The `hq.import` capability (from a shell, through `manage.py hq_call`) takes
`{"projects": [...], "assets": [...]}`. Each record carries the fields of
`project.create` or `asset.create` and a slug. The whole document is validated
before anything is written, each record is created or updated through the save
those capabilities use, in one transaction, and a record refused while writing
rolls back the rest.
`check_only` runs the import and rolls it back. A field a record leaves out
keeps its stored value; an unchanged record is not saved. Each record gets one
`imported` audit event, and the import one more with the counts. It requires
what creating both requires.

A derived value wins over an imported one. `Project.public_url` is the case:
it is how `hq.platform.application.published_sites.projects_by_hostname` ties a
project to a service, and a Worker can supply it.

- The import sets a derivable field only when the stored value is blank or
  already equal.
- A stored value that differs is kept and reported per record as `kept`
  (field, kept value, offered value), in the summary and the audit event; the
  import does not fail.
- A derivation writes over an imported value. Where a reading and a stored
  value disagree, the facts panel shows both.

Derivable fields are listed in
`hq.platform.application.registry_import.DERIVED_FIELDS`; a field a connection
starts to derive is added there.
