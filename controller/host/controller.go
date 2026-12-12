package host

import (
	"cmp"
	"context"
	"errors"
	"fmt"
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
	// Connections checks the connections document before it is read.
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
	// Plan looks at what is queued and changes nothing.
	Plan Pass = iota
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
	return [...]string{Plan: "plan", Apply: "apply", Glance: "glance", Listen: "listen"}[p]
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
	args := []string{
		"run", "--rm", "--user", fmt.Sprintf("%d:%d", hostcore.WebUID, hostcore.WebGID), "--cap-drop", "ALL",
		"--no-healthcheck",
		"--label", "severino-hq.role=" + role,
		own.label(),
		// What the pass leaves out of what it finds (RunsDir).
		"--mount", readOnly(c.Runs, RunsDir),
		"--env", "HQ_CONTROLLER_RUNS=" + RunsDir,
		"--security-opt", "no-new-privileges:true",
		"--tmpfs", "/tmp:size=64m,noexec,nosuid,nodev",
		"--entrypoint", ControllerProgram,
		"--mount", readOnly(filepath.Join(run, "connections.json"), controllerConnections),
		"--mount", readOnly(filepath.Join(run, "ssh"), controllerSSH),
		"--env", "HQ_CONTROLLER_CONNECTIONS=" + controllerConnections,
		"--env", "HQ_CONTROLLER_SSH_DIR=" + controllerSSH,
	}
	// The bridge, from the declaration the web container is given it by: the
	// listener's holds the events action alone.
	bridge, variable := BridgeSocket, "SEVERINO_BRIDGE_SOCKET"
	if pass == Listen {
		// It reaches only public addresses: the Worker, and the resolvers
		// that name it. Nothing on this host, the LAN or the tailnet.
		if err := listenerEgress.confine(ctx, c.Machine); err != nil {
			return err
		}
		_ = c.Command(ctx, "docker", "rm", "--force", ListenerContainer).Run()
		args = append(args, "--name", ListenerContainer, "--network", ListenerNetwork)
		for _, resolver := range PublicResolvers {
			args = append(args, "--dns", resolver)
		}
		bridge, variable = EventsBridgeSocket, "SEVERINO_EVENTS_BRIDGE_SOCKET"
		if local {
			// The socket's directory, which is the web account's alone, and
			// the token, so the listener holds this host's Worker too.
			args = append(args,
				"--mount", "type=bind,source="+filepath.Dir(c.LocalEvents)+",target="+filepath.Dir(c.LocalEvents),
				"--env", "SEVERINO_LOCAL_EVENTS_SOCKET="+c.LocalEvents,
				"--mount", readOnly(filepath.Join(run, localEventsToken), controllerLocalToken),
				"--env", "SEVERINO_LOCAL_EVENTS_TOKEN_FILE="+controllerLocalToken)
		}
	} else {
		// A pass reads this host and the tailnet as the host does.
		args = append(args, "--network", "host")
	}
	if pass.partial() {
		roots, err := c.roots(run)
		if err != nil {
			return err
		}
		args = append(args, roots...)
	} else {
		if err := c.prepareOut(run); err != nil {
			return err
		}
		if pass == Apply {
			// The doorbell's directory, read-only, so the pass hears a ring
			// while it sweeps. A ring carries nothing: the pass still claims
			// what it is for through the bridge.
			args = append(args,
				"--mount", readOnly(filepath.Dir(ControllerDoorbell), controllerBellDir),
				"--env", "SEVERINO_CONTROLLER_DOORBELL="+filepath.Join(controllerBellDir, filepath.Base(ControllerDoorbell)))
		}
		args = append(args,
			"--mount", "type=bind,source="+c.ACME+",target="+controllerACME,
			"--mount", readOnly(c.Seal, controllerSeal),
			"--mount", "type=bind,source="+filepath.Join(run, "out")+",target="+controllerOut,
			"--env", controllerOutEnv+"="+controllerOut,
			"--env", "HQ_ACME_DIR="+controllerACME,
			"--env", "HQ_SEAL_DIR="+controllerSeal,
			"--env", "HQ_CONTROLLER_IMAGE="+image,
			"--env", "SEVERINO_HQ_SOURCE_REPOSITORY="+source,
		)
		readings, err := c.readings(ctx, run)
		if err != nil {
			return err
		}
		args = append(args, readings...)
		args = append(args, c.lendArchive()...)
		grants, err := c.dueGrants(run)
		if err != nil {
			return err
		}
		args = append(args, grants...)
		args = append(args, c.unitSocket()...)
		args = append(args, c.ClientKey.lend()...)
	}
	args = append(args,
		"--mount", "type=volume,source="+volumeAt(filepath.Dir(bridge)).Name+",target="+filepath.Dir(bridge)+",readonly",
		"--env", variable+"="+bridge,
		image)
	switch pass {
	case Apply:
		args = append(args, "--apply")
	case Glance:
		args = append(args, "--glance")
	case Listen:
		args = append(args, "listen")
	}
	command := c.Command(ctx, "docker", args...)
	command.Stdout, command.Stderr = c.Stdout, c.Stderr
	// A stop is passed on to the container (docker run's signal proxy), which
	// a killed client would leave running.
	command.Cancel = func() error { return command.Process.Signal(syscall.SIGTERM) }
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
func (c *Controller) unitSocket() []string {
	dir := filepath.Dir(c.UnitSocket)
	if info, err := os.Lstat(dir); err != nil || !info.IsDir() {
		return nil
	}
	target := filepath.Dir(UnitSocket)
	return []string{
		"--mount", "type=bind,source=" + dir + ",target=" + target,
		"--env", "SEVERINO_UNIT_SOCKET=" + filepath.Join(target, filepath.Base(c.UnitSocket)),
	}
}

func readOnly(source, target string) string {
	return "type=bind,source=" + source + ",target=" + target + ",readonly"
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

// knownHosts is the renderer's file of pinned host keys in its ssh directory
// (project.KnownHosts, held to it by a test).
const knownHosts = "known_hosts"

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
	unlock, err := lock(ctx)
	if err != nil {
		return nil, err
	}
	defer unlock()
	if err := check(); err != nil {
		return nil, err
	}
	data, err := os.ReadFile(filepath.Join(secretDir, "controller-connections.json"))
	if err != nil {
		return nil, err
	}
	document, err := connections.Decode(data)
	if err != nil {
		return nil, err
	}
	document.Connections = slices.DeleteFunc(document.Connections, func(connection connections.Connection) bool {
		return !keep(connection)
	})
	if data, err = document.Encode(); err != nil {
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
		if !entry.Type().IsRegular() || name != knownHosts && !lent[identityOf(name)] {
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

// give writes data to name in run, the controller's to read, and mounts it
// read-only at target.
func (c *Controller) give(run, name string, data []byte, target string) ([]string, error) {
	path := filepath.Join(run, name)
	if err := os.WriteFile(path, data, 0o400); err != nil { //nolint:gosec // G703: run is MkdirTemp's under the root-only SecretDir, and every name given is a literal or a Renderers entry
		return nil, err
	}
	root, err := os.OpenRoot(run)
	if err != nil {
		return nil, err
	}
	defer root.Close()
	if err := c.Owner(root, name); err != nil {
		return nil, err
	}
	return []string{"--mount", readOnly(path, target)}, nil
}

// roots are the roots this host added to its own trust store. Public roots
// are always trusted; these only add to them.
func (c *Controller) roots(run string) ([]string, error) {
	var bundle []byte
	certs, _ := filepath.Glob(filepath.Join(c.CertStore, "*.crt"))
	for _, cert := range certs {
		if data, err := os.ReadFile(cert); err == nil {
			bundle = append(bundle, data...)
		}
	}
	if len(bundle) == 0 {
		return nil, nil
	}
	args, err := c.give(run, "ca.pem", bundle, controllerCA)
	if err != nil {
		return nil, err
	}
	return append(args, "--env", "HQ_CONTROLLER_CA_FILE="+controllerCA), nil
}

// readings are what root reads on the host and hands the container as files:
// each read-only, the controller's to read, and named whether or not it could
// be taken where the controller reports a missing one.
func (c *Controller) readings(ctx context.Context, run string) ([]string, error) {
	var args []string
	give := func(name string, data []byte, target string) error {
		mount, err := c.give(run, name, data, target)
		args = append(args, mount...)
		return err
	}

	roots, err := c.roots(run)
	if err != nil {
		return nil, err
	}
	args = append(args, roots...)

	// The 1Password CLI, lent for the run rather than built into an image the
	// internet-facing web container shares. Absent, the mount is too.
	if op, err := c.LookPath("op"); err == nil {
		args = append(args, "--mount", readOnly(op, "/usr/bin/op"))
	}

	if status, err := Tailnet(ctx, c.Tailscaled, "/localapi/v0/status"); err == nil {
		if err := give("tailnet.json", status, "/run/severino-hq/tailnet.json"); err != nil {
			return nil, err
		}
		args = append(args, "--env", "SEVERINO_TAILNET_STATUS=/run/severino-hq/tailnet.json")
	}
	// Named whether or not the daemon answered, so a status it refused is a
	// failed read in HQ that keeps the last one, rather than no reading at all.
	if lock, err := Tailnet(ctx, c.Tailscaled, "/localapi/v0/tka/status"); err == nil {
		if err := give("tailnet-lock.json", lock, "/run/severino-hq/tailnet-lock.json"); err != nil {
			return nil, err
		}
	}
	args = append(args, "--env", "SEVERINO_TAILNET_LOCK=/run/severino-hq/tailnet-lock.json")

	if chain, err := c.Command(ctx, "nft", "list", "chain", "inet", "host_filter", "input").Output(); err == nil {
		reading, err := ReadFirewall(chain, c.Now())
		if err != nil {
			return nil, err
		}
		if err := give("firewall.json", reading, "/run/severino-hq/firewall.json"); err != nil {
			return nil, err
		}
		args = append(args, "--env", "SEVERINO_HOST_FIREWALL=/run/severino-hq/firewall.json")
	}

	// Each renderer is named whether or not its document is there: one that
	// left none is a finding in HQ, an unnamed one would be silence.
	var named []string
	for _, renderer := range Renderers {
		target := "/run/severino-hq/render-status/" + renderer.Name + ".json"
		named = append(named, renderer.Name+"="+target)
		status := filepath.Join(c.SecretDir, renderer.Status)
		info, err := os.Lstat(status)
		if err != nil || !info.Mode().IsRegular() {
			continue
		}
		data, err := os.ReadFile(status)
		if err != nil {
			continue
		}
		if err := give("render-status-"+renderer.Name+".json", data, target); err != nil {
			return nil, err
		}
	}
	args = append(args, "--env", "SEVERINO_RENDER_STATUS="+strings.Join(named, ","))

	if shipped, err := Shipped(c.UnitDir()); err == nil {
		if units, err := Reported(c.UnitDir(), shipped); err == nil {
			if state, err := c.UnitState(ctx, units); err == nil && len(state) > 0 {
				if err := give("units", state, "/run/severino-hq/units"); err != nil {
					return nil, err
				}
			}
			// Empty when nothing restarts or failed; absent when systemd did not say.
			if state, err := c.Foreign(ctx, units); err == nil {
				if err := give("units-foreign", state, "/run/severino-hq/units-foreign"); err != nil {
					return nil, err
				}
			}
		}
	}
	args = append(args, "--env", "SEVERINO_HOST_UNITS=/run/severino-hq/units",
		"--env", "SEVERINO_HOST_FOREIGN_UNITS=/run/severino-hq/units-foreign")

	// Root reads each filesystem's space here, since a statfs in the
	// container answers for its overlay. Named whether or not it could be
	// taken, so a table root could not read is a failed read in HQ that keeps
	// the last one.
	if table, err := os.ReadFile(c.MountTable); err == nil {
		if reading, err := hostcore.ReadFilesystems(table, c.Statfs, c.Now()); err == nil {
			if err := give("filesystems.json", reading, "/run/severino-hq/filesystems.json"); err != nil {
				return nil, err
			}
		}
	}
	args = append(args, "--env", "SEVERINO_HOST_FILESYSTEMS=/run/severino-hq/filesystems.json")

	// Root reads the restart flag and asks logind what it has scheduled,
	// since the container sees neither the host's /run nor its system bus.
	// Named whether or not it could be taken, as filesystems are.
	if scheduled, err := c.Command(ctx, hostcore.ScheduledShutdown[0], hostcore.ScheduledShutdown[1:]...).Output(); err == nil {
		if reading, err := hostcore.ReadReboot(c.RebootRequired, c.Born, scheduled, c.Now()); err == nil {
			if err := give("reboot.json", reading, "/run/severino-hq/reboot.json"); err != nil {
				return nil, err
			}
		}
	}
	args = append(args, "--env", "SEVERINO_HOST_REBOOT=/run/severino-hq/reboot.json")

	// Root's own records of what it last ran, each once there is one: the
	// dependency run's outcome, and what each page cost in the last
	// release's rehearsal.
	for _, kept := range []struct{ path, name, target, env string }{
		{c.DependencyRun, "dependency-run.json", dependencyRunTarget, "SEVERINO_DEPENDENCY_RUN"},
		{c.RehearsalPagesPath(), "rehearsal-pages.json", rehearsalPagesTarget, "SEVERINO_REHEARSAL_PAGES"},
	} {
		if info, err := os.Lstat(kept.path); err != nil || !info.Mode().IsRegular() {
			continue
		}
		if data, err := os.ReadFile(kept.path); err == nil {
			if err := give(kept.name, data, kept.target); err != nil {
				return nil, err
			}
			args = append(args, "--env", kept.env+"="+kept.target)
		}
	}
	return args, nil
}

// backupTarget is where a pass finds the archive it is lent.
const backupTarget = "/var/lib/severino-hq/backups"

// lendArchive is the newest backup archive, for its off-site copy: the
// ciphertext alone, read-only, so the one process here that reaches a
// network is never given what the backup encrypted.
func (c *Controller) lendArchive() []string {
	archive := newestArchive(c.Backups)
	if archive == "" {
		return nil
	}
	target := backupTarget + "/" + filepath.Base(archive)
	return []string{"--mount", readOnly(archive, target), "--env", "SEVERINO_BACKUP_ARCHIVE=" + target}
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
