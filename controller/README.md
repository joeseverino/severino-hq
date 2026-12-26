# HQ controller

The native Go controller executes queued infrastructure operations and reports
provider readings through HQ's Django bridge. HQ owns desired state,
authorization, approvals, operation records and inventory admission. The
controller owns provider transport and credentials; credentials do not enter
HQ persistence or the web process.

The bridge is HTTP on a Unix socket HQ's running process serves, described by
`api/hq-controller.openapi.json`. HQ emits that document (`manage.py
bridge_contract`): the actions and the bridge's own messages are written by
hand on HQ's side, and every schema HQ's registry owns is generated from its
declarations. Never edit it here. `runtime/bridge.gen.go` is the client and the
message types generated from it; `runtime/bridge.go` adds the deadline, the
size bound and the strict decoding, and `runtime/bridge_socket.go` dials only a
socket this account can trust: its own, mode 0600, in its own private
directory, answered by its own uid. `SEVERINO_BRIDGE_SOCKET` names the path. No
process is started to reach HQ, and a bridge that is not there fails the pass.

`cmd/hq-controller` runs a pass and exits. Without `--apply` it produces a
preflight plan; `--apply` claims and executes queued operations, and
`--glance` reads only the dashboard panels HQ is waiting on. Reconciliation
requires a connection that declares the relevant `manages` capability. Named
connections must belong to the requested provider. Its other modes, each
a row of the command table in `cmd/hq-controller/main.go`, are the questions a
timer or the host asks of HQ (`job`, `events`, `waiting`, `pass-due`), the
resident `listen` that holds the inbound-events socket open, and `ready`, the
image's healthcheck.

`hq-controller job NAME` asks HQ for one piece of scheduled work over the same
socket and exits as the job ended. The release rehearsal runs it inside the
rehearsed web container; it loads no connection and links into no provider
call.

`cmd/hq-host` is the host's side of HQ, what systemd and the deploy run on the
machine (`host/`); its command table lists every subcommand.
`cmd/structural-inspector` reads one Go file for the structural bar and prints
what it declares as JSON, executing no provider code.

`cmd/hq-edge` is the receiver on a server whose Caddy the controller manages
over SSH (`edge/`, which states what it trusts, and holds the operation names
and answers both sides share). It ships as a release of its own
(`docs/Deployment.md`, Remote targets), never in the image.

`cmd/hq-secrets` is a separate binary: the renderer root runs on the host to
read the vault through 1Password Connect and install what the consumers read
(`docs/Secrets.md`). It links no provider code. It and `hq-edge` take what
they share with `hq-host` from `internal/hostcore`, which imports only the
standard library, and `cmd/hq-secrets/deps_test.go` lists every module each
may link. Connections reach the
controller in one document whose types both sides share (`connections/`),
mounted read-only and named by `HQ_CONTROLLER_CONNECTIONS`; none is an
environment variable of the container. Those types are generated from
`api/hq-connections.openapi.json`, which HQ emits from the connection shapes
its registry declares. A connection holds its settings under the one shape it
arrived in, the controller decodes the document once
(`runtime.LoadConnections`), and a provider is handed its own connection
(`runtime.Connections.For`). `runtime.Environment` is a struct of the facts
that are not connections: the controller's name, the bridge socket and the
files the launcher mounts.

Provider wire payloads use generated vendor models or official client types.
Malformed payloads fail explicitly. Typed errors become contract failure classes
at the reporting boundary. Provider declarations and the emitted controller
OpenAPI document supply the shared vocabulary. The document also carries the
record of every reading a controller takes, from the model HQ validates it
with; the readers still build their own record structs.

From the repository root, `mise run lint:controller` runs
`controller/scripts/check.sh` (format, generated types, vendor slices,
golangci-lint with the linters `.golangci.yml` names) and
`mise run test:controller` the tests, `go test ./...` here (`-race` on GitHub).
A rule over the controller's own tests that no linter reads is a test in
`testrules/`, which parses the module's test files and runs with the rest.
Generated contracts and vendor slices must regenerate without a diff. The full
repository gate is `mise run check`. `mise run audit:go` counts golangci-lint's
findings per linter without failing, for the linters given or the configured
set.

```mermaid
flowchart LR
  W[Web / CLI / MCP / HTTP API] --> A[HQ application services]
  A --> D[(Desired state / approvals / audited operations)]
  D --> B[Django controller bridge]
  G[Native Go controller] <--> B
  G --> P[Provider APIs and hosts]
  G --> B
  B --> R[(Readings / results / inventory)]
  R --> A
```
