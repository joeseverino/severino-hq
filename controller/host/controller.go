package host

import (
	"cmp"
	"context"
	"errors"
	"github.com/joeseverino/severino-hq/controller/internal/hostcore"
	"io"
	"io/fs"
	"log/slog"
	"os"
	"path/filepath"
	"regexp"
	"slices"
	"strings"
	"syscall"
	"time"

	"github.com/joeseverino/severino-hq/controller/connections"
	"github.com/joeseverino/severino-hq/controller/runtime"
	"github.com/joeseverino/severino-hq/controller/secrets/project"
)

// Where the controller's container finds what it is given: each path is the
// mount's target and the variable that names it, from one declaration.
const (
	controllerConnections = "/run/secrets/controller-connections.json"
	controllerSSH         = "/run/secrets/controller-ssh"
	controllerCA          = "/run/secrets/severino_controller_ca.pem"
	controllerACME        = "/var/lib/severino-hq/acme"
	controllerSeal        = "/var/lib/severino-hq/seal"
	controllerLocalToken  = "/run/secrets/local-events-token" //nolint:gosec // G101: a file's path
)

// Controller runs one controller pass in a short-lived container made from
// the image HQ is running. The web container never receives a provider
// credential, identity, ACME state or private key; the controller's
// container never receives HQ's database or application environment, and
// reaches HQ only through the bridge socket.
type Controller struct {
	*Machine
	// SecretDir is the renderer's tmpfs (SecretDir on a host).
	SecretDir string
	// ACME is the controller's certificate state (ACMEDir on a host).
	ACME string
	// CertStore holds the roots this host added to its trust store.
	CertStore string
	// Tailscaled is the tailscale daemon's local API socket.
	Tailscaled string
	// TailscaledUnit and NftablesUnit are the links systemd keeps for each
	// enabled unit (TailscaledEnabledUnit and NftablesEnabledUnit on a host).
	TailscaledUnit, NftablesUnit string
	// UnitSocket is root's socket for a container's unit (UnitSocket on a
	// host); its directory is lent to the pass when it is there.
	UnitSocket string
	// LocalEvents is the listener's socket to this host's events Worker
	// (LocalEventsSocket on a host), and LocalKeys where its token is
	// (LocalEventsKeys); the listener is lent both when the socket is there.
	LocalEvents, LocalKeys string
	// ClientKey is what holds HQ's manager key; its socket's directory, when
	// the TPM holds it, is the only one of the signer's the pass is lent.
	ClientKey ClientKey
	// Grants is every token a pass may hand root, and where each goes
	// (Grants of the host configuration on a host).
	Grants []Grant
	// WorkerBell is what starts the automation worker (AutomationDoorbell on
	// a host).
	WorkerBell string
	// DependencyRun is the outcome of the last dependency run
	// (DependencyRunFile), given to the next pass.
	DependencyRun string
	// MountTable is the kernel's mount table (hostcore.MountTable), and
	// Statfs what asks a filesystem its space (hostcore.Statfs).
	MountTable string
	Statfs     func(path string) (free, total uint64, err error)
	// RebootRequired is the flag an update leaves when it waits on a restart
	// (hostcore.RebootRequired), and Born when a file was created
	// (born.At).
	RebootRequired string
	Born           func(path string) (time.Time, error)
	// Mounted checks that a directory never pages to disk, before a credential
	// is written there, and Connections the connections document as well,
	// before it is read.
	Mounted     func(dir string) error
	Connections func() error
	// Lock holds the renderer's identity lock shared until the returned
	// function is called, so a copy holds one generation.
	Lock func(ctx context.Context) (func(), error)
	// LookPath finds a host program to lend the container.
	LookPath func(name string) (string, error)
	Now      func() time.Time
	// Stdout and Stderr receive the controller's own output, and Log the line
	// each pass ends with (passLine).
	Stdout, Stderr io.Writer
	Log            *slog.Logger
}

// Pass is what one launch asks of the controller.
type Pass int

const (
	// Probe asks every connection whether it answers, and changes nothing.
	Probe Pass = iota
	// Apply executes queued work and sweeps.
	Apply
	// Glance reads only the dashboard panels HQ is waiting on, beside any
	// other pass. Its container is given less than a controller pass's: the
	// connections the glance reads and their identities, the host's roots and
	// the bridge; no certificate state, unit socket, host reading or way to
	// hand work back to root.
	Glance
	// Listen holds the inbound-events Worker's socket open until it is
	// stopped. Its container is given what a glance's is, but of the
	// connections only the events one (eventsReads).
	Listen
)

func (p Pass) String() string {
	return [...]string{Probe: "probe", Apply: "apply", Glance: "glance", Listen: "listen"}[p]
}

// partial is whether the pass is given less than a controller pass: no
// certificate state, unit socket, host reading or way to hand work to root.
func (p Pass) partial() bool { return p == Glance || p == Listen }

// lends is whether the pass is given a connection. No pass is given the
// automation worker's way to a machine, whose key the controller never holds.
func (p Pass) lends(connection connections.Connection) bool {
	switch {
	case runnerTransport(connection):
		return false
	case p == Glance:
		return glanceReads(connection)
	case p == Listen:
		return eventsReads(connection)
	}
	return true
}

// eventsReads is whether a connection is the socket the listener holds.
func eventsReads(connection connections.Connection) bool {
	return connection.Provider == string(runtime.ConnectionProviderCloudflareEvents)
}

// ListenerContainer names the listener's container, so one left by a
// listener that was killed is removed before the next starts and two never
// hold the socket at once.
const ListenerContainer = "severino-hq-listener"

// glanceReads is whether a glance pass is given a connection: what it reads a
// machine through, Portainer or an SSH transport, whatever provider names it.
func glanceReads(connection connections.Connection) bool {
	return connection.Provider == string(runtime.ConnectionProviderPortainer) || connection.SSHTransport != nil
}

// Run launches one pass.
func (c *Controller) Run(ctx context.Context, pass Pass) (err error) {
	line := c.passLine(pass)
	defer func() { line.end(err) }()
	if err := c.Connections(); err != nil {
		return err
	}
	if pass == Apply {
		due := c.due(ctx, line)
		line.took("due")
		if !due {
			line.message = "Nothing is due, so no pass runs."
			return nil
		}
	}
	if !pass.partial() {
		if err := c.prepareACME(); err != nil {
			return err
		}
		if err := c.prepareSeal(); err != nil {
			return err
		}
	}
	c.pruneRuns()
	run, err := os.MkdirTemp(c.SecretDir, "run.")
	if err != nil {
		return err
	}
	defer os.RemoveAll(run)
	line.took("prepare")

	local := false
	if pass == Listen {
		if local, err = c.lendLocalEvents(run); err != nil {
			return err
		}
	}
	lent, err := c.copySecrets(ctx, run, pass)
	if err != nil {
		return err
	}
	line.took("secrets")
	// A listener with nothing to hold stays until it is stopped, so its unit
	// runs whether or not the host has an events connection, and the path
	// unit's restart on a changed connections document starts one that holds.
	if pass == Listen && lent == 0 && !local {
		line.message = "No events connection is configured, so there is no socket to hold."
		<-ctx.Done()
		return nil
	}
	image, source, err := c.image(ctx)
	if err != nil {
		return err
	}
	line.took("image")
	own := c.beginRun()
	defer own.end()
	role := map[Pass]string{Glance: "glance", Listen: "listener"}[pass]
	if role == "" {
		role = "controller"
	}
	box := passContainer(fresh(role), image, run)
	box.role, box.label = role, own.label()
	// What the pass leaves out of what it finds (RunsDir).
	box.lend(readOnly(c.Runs, RunsDir))
	box.tell("HQ_CONTROLLER_RUNS", RunsDir)
	config, err := LoadConfig(c.HostConfig)
	if err != nil {
		return err
	}
	if id := config.Settings[controllerIDEnv]; id != "" {
		box.tell(controllerIDEnv, id)
	}
	if pass == Listen {
		// It reaches only public addresses: the Worker, and the resolvers
		// that name it. Nothing on this host, the LAN or the tailnet.
		if err := listenerEgress.confine(ctx, c.Machine); err != nil {
			return err
		}
		c.remove(ctx, ListenerContainer)
		box.name, box.limits = ListenerContainer, listenerLimits
		box.hostNetwork, box.network = false, ListenerNetwork
		// Its bridge holds the events action alone.
		box.lendSocket("SEVERINO_EVENTS_BRIDGE_SOCKET", volumeAt(filepath.Dir(EventsBridgeSocket)).Name, EventsBridgeSocket)
		if local {
			// The socket's directory, which is the web account's alone, and
			// the token, so the listener holds this host's Worker too.
			box.lend(writable(filepath.Dir(c.LocalEvents), filepath.Dir(c.LocalEvents)),
				readOnly(filepath.Join(run, localEventsToken), controllerLocalToken))
			box.tell("SEVERINO_LOCAL_EVENTS_SOCKET", c.LocalEvents)
			box.tell("SEVERINO_LOCAL_EVENTS_TOKEN_FILE", controllerLocalToken)
		}
	} else {
		box.lendSocket("SEVERINO_BRIDGE_SOCKET", volumeAt(filepath.Dir(BridgeSocket)).Name, BridgeSocket)
	}
	if err := c.roots(run, &box); err != nil {
		return err
	}
	if !pass.partial() {
		if err := c.prepareOut(run); err != nil {
			return err
		}
		if pass == Apply {
			// The doorbell's directory, read-only, so the pass hears a ring
			// while it sweeps. A ring carries nothing: the pass still claims
			// what it is for through the bridge.
			box.lend(readOnly(filepath.Dir(ControllerDoorbell), controllerBellDir))
			box.tell("SEVERINO_CONTROLLER_DOORBELL", filepath.Join(controllerBellDir, filepath.Base(ControllerDoorbell)))
		}
		box.lendState(c.ACME, c.LookPath)
		box.lend(readOnly(c.Seal, controllerSeal), writable(filepath.Join(run, "out"), controllerOut))
		box.tell("HQ_SEAL_DIR", controllerSeal)
		box.tell(controllerOutEnv, controllerOut)
		box.tell("SEVERINO_HQ_SOURCE_REPOSITORY", source)
		if err := c.lendHeld(ctx, run, &box); err != nil {
			return err
		}
		c.lendArchive(&box)
		c.unitSocket(&box)
		c.ClientKey.lend(&box)
	}
	switch pass {
	case Apply:
		box.args = []string{"--apply"}
	case Glance:
		box.args = []string{"--glance"}
	case Listen:
		box.args = []string{"listen"}
	}
	command := c.docker(ctx, box)
	command.Stdout, command.Stderr = c.Stdout, c.Stderr
	line.took("readings")
	err = command.Run()
	line.took("container")
	if !pass.partial() {
		// A pass that failed after minting still leaves tokens worth running.
		c.takeHandoffs(run)
		line.took("handoffs")
	}
	return err
}

// docker is the run of box. A stop is passed on to the container (docker run's
// signal proxy), which a killed client would leave running.
func (c *Controller) docker(ctx context.Context, box container) *hostcore.Cmd {
	command := c.Command(ctx, "docker", box.arguments()...)
	command.Cancel = func() error { return command.Process.Signal(syscall.SIGTERM) }
	return command
}

// passLimits bound a pass, a glance and a rehearsal's probe. They leave room
// for a large first read, a change over SSH, op beside it, and the 64 MB its
// scratch may hold; what leaks past them ends the container, not the host.
var passLimits = limits{memory: "256m", processes: 128}

// listenerLimits bound the listener, which holds its sockets and one event at
// a time, and leave room for its scratch.
var listenerLimits = limits{memory: "128m", processes: 64}

// passContainer is what every container of image's controller is, a
// rehearsal's probe among them: its connections and their identities, from
// the directory lent. It reads this host and the tailnet as the host does.
func passContainer(name, image, lent string) container {
	box := container{name: name, image: image, program: ControllerProgram, hostNetwork: true, limits: passLimits, scratch: "64m"}
	box.lend(readOnly(filepath.Join(lent, "connections.json"), controllerConnections),
		readOnly(filepath.Join(lent, "ssh"), controllerSSH))
	box.tell("HQ_CONTROLLER_CONNECTIONS", controllerConnections)
	box.tell("HQ_CONTROLLER_SSH_DIR", controllerSSH)
	return box
}

// lendState gives a pass that plans or applies the certificate state in acme
// and the image it reports on.
func (c *container) lendState(acme string, look func(string) (string, error)) {
	c.lend(writable(acme, controllerACME))
	c.tell("HQ_ACME_DIR", controllerACME)
	c.tell("HQ_CONTROLLER_IMAGE", c.image)
	c.lendOp(look)
}

// lendOp lends the 1Password CLI for the run rather than have it built into an
// image the internet-facing web container shares. Absent, the mount is too.
func (c *container) lendOp(look func(string) (string, error)) {
	if op, err := look("op"); err == nil {
		c.lend(readOnly(op, "/usr/bin/op"))
	}
}

// due is whether an applying pass has anything to do: a grant's token to
// mint, or what HQ says is due (`hq-controller pass-due`), and line's reason
// says which. A pass runs when HQ cannot say, so a missed answer never
// strands work.
func (c *Controller) due(ctx context.Context, line *passLine) bool {
	if i := slices.IndexFunc(c.Grants, func(grant Grant) bool { return grant.Due(c.Now()) }); i >= 0 {
		line.reason = "The " + c.Grants[i].Name + " grant's token is due."
		return true
	}
	var answer runtime.PassDue
	err := c.askHQ(ctx, &answer, "pass-due")
	if err == nil && !answer.OK {
		err = errors.New("HQ answered not ok")
	}
	if err != nil {
		line.reason = "HQ did not say whether a pass is due: " + err.Error()
		return true
	}
	line.reason = answer.Reason
	return answer.Due
}

// passLine is the one line a pass ends with: why it ran and what each phase
// took, so a pass's cost and cause are read from the journal. The
// container's own phases are in the line it prints (runtime.PassPhases).
type passLine struct {
	log             *slog.Logger
	now             func() time.Time
	start, last     time.Time
	pass            Pass
	message, reason string
	phases          []any
}

func (c *Controller) passLine(pass Pass) *passLine {
	now := c.Now()
	return &passLine{log: cmp.Or(c.Log, slog.Default()), now: c.Now, start: now, last: now, pass: pass,
		message: "The controller pass ended."}
}

// took records the phase that ends now.
func (p *passLine) took(phase string) {
	now := p.now()
	p.phases = append(p.phases, slog.Duration(phase, now.Sub(p.last)))
	p.last = now
}

func (p *passLine) end(err error) {
	attrs := []any{slog.String("event", "host.controller.pass"), slog.String("pass", p.pass.String())}
	if p.reason != "" {
		attrs = append(attrs, slog.String("reason", p.reason))
	}
	attrs = append(attrs, p.phases...)
	attrs = append(attrs, slog.Duration("took", p.now().Sub(p.start)))
	if err != nil {
		attrs = append(attrs, slog.Any("error", err))
	}
	p.log.Info(p.message, attrs...)
}

// unitSocket lends the pass the unit socket's directory, the only way it
// asks root to act on a container's unit. A bind's source must exist, so a
// host whose socket unit has not been installed yet lends nothing, and the
// controller refuses that work as out of reach.
func (c *Controller) unitSocket(to *container) {
	dir := filepath.Dir(c.UnitSocket)
	if info, err := os.Lstat(dir); err != nil || !info.IsDir() {
		return
	}
	target := filepath.Dir(UnitSocket)
	to.lend(writable(dir, target))
	to.tell("SEVERINO_UNIT_SOCKET", filepath.Join(target, filepath.Base(c.UnitSocket)))
}

// prepareACME makes the certificate state the controller's, every run and
// the whole tree: issuance replaces a lineage directory and the files in it,
// which an unprivileged process cannot do to what another account owns.
func (c *Controller) prepareACME() error {
	return c.ownTree(c.ACME)
}

// ownTree gives dir and everything beneath it to the controller's account.
func (m *Machine) ownTree(dir string) error {
	root, err := os.OpenRoot(dir)
	if err != nil {
		return err
	}
	defer root.Close()
	return fs.WalkDir(root.FS(), ".", func(name string, _ fs.DirEntry, err error) error {
		if err != nil {
			return err
		}
		return m.Owner(root, name)
	})
}

// pruneRuns removes what a run killed before its cleanup left behind.
func (c *Controller) pruneRuns() {
	entries, _ := os.ReadDir(c.SecretDir)
	for _, entry := range entries {
		if !entry.IsDir() || !strings.HasPrefix(entry.Name(), "run.") {
			continue
		}
		if info, err := entry.Info(); err == nil && c.Now().Sub(info.ModTime()) > 2*time.Hour {
			os.RemoveAll(filepath.Join(c.SecretDir, entry.Name()))
		}
	}
}

// copySecrets lends the run the connections its pass is given (Pass.lends)
// and their identities, and answers how many it lent.
func (c *Controller) copySecrets(ctx context.Context, run string, pass Pass) (int, error) {
	lent, err := lendConnections(ctx, c.Lock, c.Connections, c.SecretDir, run, pass.lends)
	if err != nil {
		return 0, err
	}
	return len(lent), c.ownTree(run)
}

// localEventsToken is the listener's copy of this host's events Worker's
// token in the run directory, which ownTree gives the pass's account.
const localEventsToken = "local-events-token"

// lendLocalEvents copies the token of this host's events Worker into run
// where the host runs one, its listener's socket bound, and answers whether
// it did. One whose token is not minted yet is not running, and is lent
// once the listener's next start finds it.
func (c *Controller) lendLocalEvents(run string) (bool, error) {
	if c.LocalEvents == "" {
		return false, nil
	}
	if _, err := os.Lstat(c.LocalEvents); errors.Is(err, fs.ErrNotExist) {
		return false, nil
	} else if err != nil {
		return false, err
	}
	token, err := os.ReadFile(filepath.Join(c.LocalKeys, LocalEventsTokenName))
	if errors.Is(err, fs.ErrNotExist) {
		return false, nil
	}
	if err != nil {
		return false, err
	}
	return true, os.WriteFile(filepath.Join(run, localEventsToken), token, 0o400) //nolint:gosec // G703: a fixed name in the run directory, which MkdirTemp made under the root-only SecretDir
}

// runnerTransport is whether a connection is the automation worker's way to
// a machine.
func runnerTransport(connection connections.Connection) bool {
	return connection.SSHTransport != nil && connection.SSHTransport.Role == connections.RunnerRole
}

// lendConnections writes into run the rendered document's connections that
// keep admits, as connections.json, and into run/ssh the identity files of
// those alone, with the pinned host keys: a run never holds the key of a
// connection it is not given. It copies under the renderer's lock, held
// shared, so the run holds one generation if a render replaces them
// meanwhile, and answers the connections it lent.
func lendConnections(ctx context.Context, lock func(context.Context) (func(), error), check func() error, secretDir, run string,
	keep func(connections.Connection) bool) ([]connections.Connection, error) {
	if err := os.Mkdir(filepath.Join(run, "ssh"), 0o700); err != nil {
		return nil, err
	}
	document, unlock, err := readConnections(ctx, lock, check, secretDir)
	if err != nil {
		return nil, err
	}
	defer unlock()
	document.Connections = slices.DeleteFunc(document.Connections, func(connection connections.Connection) bool {
		return !keep(connection)
	})
	data, err := document.Encode()
	if err != nil {
		return nil, err
	}
	if err := os.WriteFile(filepath.Join(run, "connections.json"), data, 0o400); err != nil { //nolint:gosec // G703: a fixed name in the run directory, which MkdirTemp made under the root-only SecretDir
		return nil, err
	}
	lent := map[string]bool{}
	for _, connection := range document.Connections {
		lent[connection.Ref] = true
	}
	entries, err := os.ReadDir(filepath.Join(secretDir, "ssh"))
	if errors.Is(err, fs.ErrNotExist) {
		return document.Connections, nil
	}
	if err != nil {
		return nil, err
	}
	for _, entry := range entries {
		name := entry.Name()
		if !entry.Type().IsRegular() || name != project.KnownHosts && !lent[identityOf(name)] {
			continue
		}
		info, err := entry.Info()
		if err != nil {
			return nil, err
		}
		if err := copyFile(filepath.Join(secretDir, "ssh", name), filepath.Join(run, "ssh", name), info.Mode().Perm()); err != nil {
			return nil, err
		}
	}
	return document.Connections, nil
}

// readConnections is the rendered connections document, read under the
// renderer's lock, which is held shared until unlock.
func readConnections(ctx context.Context, lock func(context.Context) (func(), error), check func() error, secretDir string) (document connections.Document, unlock func(), err error) {
	if unlock, err = lock(ctx); err != nil {
		return document, nil, err
	}
	var data []byte
	if err = check(); err == nil {
		data, err = os.ReadFile(filepath.Join(secretDir, "controller-connections.json"))
	}
	if err == nil {
		document, err = connections.Decode(data)
	}
	if err != nil {
		unlock()
		return document, nil, err
	}
	return document, unlock, nil
}

// identityOf is the connection a file of the renderer's ssh directory belongs
// to: an SSH identity is the ref and ref.pub, a signing key ref.key and
// ref.key.pub, and no ref ends in either suffix.
func identityOf(name string) string {
	name = strings.TrimSuffix(name, ".pub")
	return strings.TrimSuffix(name, ".key")
}

var repository = regexp.MustCompile(`^https://github\.com/([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)$`)

// image is what HQ runs, and the repository its OCI source label names,
// blank when it names none: delivery then has nothing to follow.
func (c *Controller) image(ctx context.Context) (string, string, error) {
	// A container's labels hold its image's, save one its run set (moby's
	// daemon/commit.go merge), so the container answers both at once.
	out, err := c.Command(ctx, "docker", "inspect", "--format",
		`{{println .Config.Image}}{{index .Config.Labels "org.opencontainers.image.source"}}`, hostcore.Container).Output()
	if err != nil {
		return "", "", errors.New("could not resolve the image HQ runs")
	}
	reference, label, _ := strings.Cut(string(out), "\n")
	image, err := Pinned(strings.TrimSpace(reference))
	if err != nil {
		return "", "", err
	}
	source := ""
	if found := repository.FindStringSubmatch(strings.TrimSpace(label)); found != nil {
		source = found[1]
	}
	return image, source, nil
}

// give writes data to name in run, the controller's to read, and lends it at
// target.
func (c *Controller) give(to *container, run, name string, data []byte, target string) error {
	path := filepath.Join(run, name)
	if err := os.WriteFile(path, data, 0o400); err != nil { //nolint:gosec // G703: run is MkdirTemp's under the root-only SecretDir, and every name given is a literal or a Renderers entry
		return err
	}
	root, err := os.OpenRoot(run)
	if err != nil {
		return err
	}
	defer root.Close()
	if err := c.Owner(root, name); err != nil {
		return err
	}
	to.lend(readOnly(path, target))
	return nil
}

// roots are the roots this host added to its own trust store. Public roots
// are always trusted; these only add to them.
func (c *Controller) roots(run string, to *container) error {
	var bundle []byte
	certs, _ := filepath.Glob(filepath.Join(c.CertStore, "*.crt"))
	for _, cert := range certs {
		if data, err := os.ReadFile(cert); err == nil {
			bundle = append(bundle, data...)
		}
	}
	if len(bundle) == 0 {
		return nil
	}
	to.tell("HQ_CONTROLLER_CA_FILE", controllerCA)
	return c.give(to, run, "ca.pem", bundle, controllerCA)
}

// backupTarget is where a pass finds the archive it is lent.
const backupTarget = "/var/lib/severino-hq/backups"

// lendArchive is the newest backup archive, for its off-site copy: the
// ciphertext alone, read-only, so the one process here that reaches a
// network is never given what the backup encrypted.
func (c *Controller) lendArchive(to *container) {
	archive := newestArchive(c.Backups)
	if archive == "" {
		return
	}
	target := backupTarget + "/" + filepath.Base(archive)
	to.lend(readOnly(archive, target))
	to.tell("SEVERINO_BACKUP_ARCHIVE", target)
}

// newestArchive is the newest archive in dir, or "" when it holds none. An
// archive's name carries when it was made, so the greatest is the newest.
func newestArchive(dir string) string {
	entries, err := os.ReadDir(dir)
	if err != nil {
		return ""
	}
	newest := ""
	for _, entry := range entries {
		if name := entry.Name(); entry.Type().IsRegular() && IsArchive(name) && name > newest {
			newest = name
		}
	}
	if newest == "" {
		return ""
	}
	return filepath.Join(dir, newest)
}
