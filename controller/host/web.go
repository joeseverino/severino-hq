package host

import (
	"bytes"
	"cmp"
	"context"
	"encoding/json"
	"fmt"
	"io"
	"maps"
	"os"
	"path/filepath"
	"strings"
	"time"

	"github.com/joeseverino/severino-hq/controller/internal/hostcore"
)

// askHQ runs `hq-controller` with args in the running web container, the
// host's way to ask HQ something before it starts a container of its own,
// and decodes its answer into answer.
func (m *Machine) askHQ(ctx context.Context, answer any, args ...string) error {
	ask, cancel := context.WithTimeout(ctx, time.Minute)
	defer cancel()
	out, err := m.Command(ask, "docker", append([]string{"exec", hostcore.Container, "hq-controller"}, args...)...).Output()
	if err != nil {
		return fmt.Errorf("%w: %s", err, bytes.TrimSpace(out))
	}
	return json.Unmarshal(out, answer)
}

// Web is the web container as the host runs it, and its release phase, the
// container that migrates before it. Everything about how they are run is
// here, in one typed place: the unit runs `hq-host run-web`, which runs these
// arguments, the rehearsal and CI's drills run them on a copy (Copy), and
// nothing else starts either container.
type Web struct {
	// Image is the digest-pinned reference ReleaseFile names.
	Image string
	// StartPeriod is how long HQ may take to answer healthy; zero is
	// HealthStartPeriod.
	StartPeriod time.Duration
	// Address is where HQ is reached (Config.Address).
	Address string
	// Settings are HQ's own that the host chooses (Config.Settings).
	Settings Settings
	// SecretKey is the key HQ signs with (SecretKeyFile), "" for a copy whose
	// application environment holds one of its own.
	SecretKey string
	// SealPublic is the public key the web seals secrets to, root's file
	// (SealPublicKey), when a controller pass has written it. Without it HQ
	// holds no sealed secret.
	SealPublic string
	// Roots is what HQ trusts a server's certificate by (HostRoots): its
	// identity provider's, whose authority may be the operator's own.
	Roots string
	// TailscaleRun is tailscaled's runtime directory on the host
	// (TailscaleRunDir), on a host that has a tailnet. HQ asks the daemon's
	// socket in it which tailnet device sent each agent call; without it HQ
	// has no tailnet to place a call on, and says so.
	TailscaleRun string
	// ClientKey is what holds HQ's sign-in key (ClientKeyOf), live; a copy's
	// is always a file (key).
	ClientKey ClientKey
	// Handoff is the host directory the web waits for its listener in
	// (WebHandoffs). Without one, a copy's or a drill's, it serves on a listener
	// of its own.
	Handoff string
	// Name is the web container's, hostcore.Container where it is empty.
	Name string
	// Overlaps is that another web serves while this one's release phase
	// migrates, which keeps no database: what that web writes would be lost
	// with it.
	Overlaps bool
	// Copy, when set, runs the containers on a copy of production rather
	// than on it: the rehearsal's.
	Copy *Copy
}

// Copy is how a rehearsal's containers differ from the live ones, and a
// drill's (`hq-host drill`, CI's boot of an image): each difference is one
// field, beside the image fetched never and the background weight every
// copy runs at, and everything else is the live run's.
type Copy struct {
	// Name is the web container's; the release phase's adds ReleaseSuffix.
	Name string
	// Label marks each container as one run's (ownRun.label); a drill's has
	// none.
	Label string
	// Volumes stand in for the declared Volumes, by target. A target it does
	// not name is given a volume with no name, which goes with its container.
	Volumes map[string]string
	// RunDir is bound at hostcore.RunDir, the copy's doorbell, and AppEnv is
	// the application environment, bound read-only.
	RunDir, AppEnv string
}

// ReleaseSuffix names a release phase's container after its web's.
const ReleaseSuffix = "-release"

// stacksScript has each of a container's processes print every thread's
// stack (the image's PYTHONFAULTHANDLER): PID 1 by name, since kill -1
// leaves it out.
const stacksScript = "kill -s ABRT 1 -1"

// TailscaleRunDir is where tailscaled keeps its local API socket on a Linux
// host, TailscaledSocket, and where the web container is given it: the same
// path, so HQ's setting names the socket on both sides. The directory is
// bound rather than the socket, which the daemon unlinks and makes anew on
// every restart: a bind of the file would keep the old inode.
const (
	TailscaleRunDir  = "/var/run/tailscale"
	TailscaledSocket = TailscaleRunDir + "/tailscaled.sock"
)

// AddressEnv tells a web where HQ is reached (hq/config/settings.py).
const AddressEnv = "SEVERINO_ADDRESS"

// startedWeb is what the running web was told as it started, which a change of
// host.json since reaches only by a restart.
type startedWeb struct {
	address, clientKey string
	// signer is that the signer's socket directory is mounted.
	signer   bool
	settings Settings
}

// startedShown has docker inspect print each variable a startedWeb is read
// from, by name, so nothing else of the web's environment is read, and
// "mounted" where the signer's socket directory is.
var startedShown = `{{range .Config.Env}}{{if eq (index (split . "=") 0) "` + strings.Join(append([]string{AddressEnv, ClientKeyEnv}, installers...), `" "`) + `"}}{{println .}}{{end}}{{end}}` +
	`{{range .Mounts}}{{if eq .Destination "` + SignSocketTarget + `"}}mounted{{end}}{{end}}`

// startedOn asks docker what the running web was told.
func startedOn(ctx context.Context, command func(context.Context, string, ...string) *hostcore.Cmd) (startedWeb, error) {
	shown, err := command(ctx, "docker", "inspect", "--format", startedShown, hostcore.Container).Said()
	if err != nil {
		return startedWeb{}, err
	}
	web := startedWeb{settings: Settings{}}
	for line := range strings.Lines(shown) {
		switch name, value, _ := strings.Cut(strings.TrimRight(line, "\n"), "="); name {
		case "":
		case "mounted":
			web.signer = true
		case AddressEnv:
			web.address = value
		case ClientKeyEnv:
			web.clientKey = value
		default:
			web.settings[name] = value
		}
	}
	return web, nil
}

// configured is whether it was told the address and settings config names.
func (w startedWeb) configured(config Config) bool {
	return w.address == config.Address && maps.Equal(w.settings, config.Settings)
}

// Spool is the web container's temporary space, made by the image owned by
// HQ's account (Dockerfile). It is no state of HQ's, so no Volume names it
// and no backup reads it.
const Spool = "/spool"

// WebSocketDir is the directory of the web's own sockets, its probe among them
// (hq/config/serve.py PROBE_SOCKET), which the image makes HQ's account's
// alone. The root is read-only, so it is given its handoff directory there,
// or a tmpfs of its own with the same owner and mode.
const WebSocketDir = "/run/hq-web"

// ProbeSocket is where a web answers for itself, whichever web holds the
// port, and readyURL what its health asks there, as the image's HEALTHCHECK
// does.
const (
	ProbeSocket = WebSocketDir + "/ready.sock"
	readyURL    = "http://" + WebPort + "/health/ready/"
)

// WebPort is the address HQ listens on, loopback alone, which systemd holds
// (severino-hq-web.socket).
const WebPort = "127.0.0.1:8000"

// webSocketTmpfs is the --tmpfs value for WebSocketDir.
func webSocketTmpfs() string {
	return fmt.Sprintf("%s:uid=%d,gid=%d,mode=0700", WebSocketDir, hostcore.WebUID, hostcore.WebGID)
}

// key is what holds the web's sign-in key: a copy's is copyKey, whatever
// ClientKey says.
func (w Web) key() ClientKey {
	if w.Copy != nil {
		return copyKey
	}
	return w.ClientKey
}

// copyKey is what holds the client key of a container that runs a release on
// a copy (a rehearsal's web, a drill): a file, by the host's own
// choice for one with no signer, so it never reaches the signer and is told
// a value it accepts.
var copyKey = ClientKeyOf(Config{}, "")

// copied is image's web on a copy, given what this host's own is: its
// address, and its signing key where the host holds one, which signs for the
// copy of the database it runs on.
func (m *Machine) copied(image string, as Copy) Web {
	web := Web{Image: image, Copy: &as, Roots: m.Roots}
	as.AppEnv = m.AppEnv
	// One that does not read was refused before a copy is run.
	config, _ := LoadConfig(m.HostConfig)
	web.Address, web.Settings = config.Address, config.Settings
	if _, err := os.Lstat(m.SecretKey); err == nil {
		web.SecretKey = m.SecretKey
	}
	return web
}

func (w Web) name() string {
	if w.Copy != nil {
		return w.Copy.Name
	}
	return cmp.Or(w.Name, hostcore.Container)
}

// Args are the web container's `docker run` arguments, after "docker". It has
// no restart policy: the unit restarts it, so one thing decides when HQ runs.
// It runs detached and stays until what ran it removes it, so its log
// outlives its exit, and a live one outlives the program that started it.
func (w Web) Args() []string {
	box := w.container()
	box.healthStart = cmp.Or(w.StartPeriod, HealthStartPeriod)
	box.detached, box.kept = true, true
	box.trust(w.Roots)
	if w.Copy == nil {
		// The real socket peer reaches HQ, not a bridge gateway address.
		box.hostNetwork = true
	}
	if w.Handoff != "" {
		box.tmpfs = nil
		box.lend(writable(w.Handoff, WebSocketDir))
		box.tell(handoffEnv, WebSocketDir+"/"+handoffSocket)
	}
	return box.arguments()
}

// ReleaseArgs are the release phase's: the release's image on the web's own
// mounts and limits, with no network, running `manage.py release` to its end
// before a web starts on what it migrated. Live, it keeps the database first
// where a release that fails puts it back (SchemaSnapshot). A drill's may run
// command in its place, as the upgrade drill seeds its database.
func (w Web) ReleaseArgs(command ...string) []string {
	box := w.container()
	box.name += ReleaseSuffix
	if w.Copy == nil && !w.Overlaps {
		box.tell("SEVERINO_SCHEMA_SNAPSHOT", "/data/"+SchemaSnapshot)
	}
	if box.args = command; len(command) == 0 {
		box.args = []string{"python", "manage.py", "release"}
	}
	return box.arguments()
}

// webLimits bound HQ and its release phase: a runaway request loop degrades
// HQ, not the services beside it.
var webLimits = limits{memory: "1g", processes: 512}

// container is what both are.
func (w Web) container() container {
	appEnv := "/run/secrets/" + hostcore.AppEnvName
	box := container{
		name: w.name(), image: w.Image, imageUser: true, checked: true,
		limits:  webLimits,
		scratch: "256m", tmpfs: []string{webSocketTmpfs()},
		// Where the database, uploads and exports live is the image's to say
		// (Dockerfile). A request body is spooled whole and an upload written
		// again, so the temporary space is on disk, not the RAM-backed /tmp,
		// and the container's own, so a web starting beside another never sees
		// its files.
		mounts: []mount{volume("", Spool)},
		env: []string{
			"TMPDIR=" + Spool,
			"SEVERINO_CONTROLLER_DOORBELL=" + ControllerDoorbell,
			"SEVERINO_BRIDGE_SOCKET=" + BridgeSocket,
			"SEVERINO_AUTOMATION_BRIDGE_SOCKET=" + AutomationBridgeSocket,
			"SEVERINO_EVENTS_BRIDGE_SOCKET=" + EventsBridgeSocket,
			// HQ reads its environment from where it is mounted, told here once.
			"SEVERINO_APP_ENV_PATH=" + appEnv,
			AddressEnv + "=" + w.Address,
		},
	}
	for _, name := range w.Settings.names() {
		box.tell(name, w.Settings[name])
	}
	runDir, appEnvSource := hostcore.RunDir, filepath.Join(WebSecretDir, hostcore.AppEnvName)
	if w.Copy != nil {
		box.label, box.background = w.Copy.Label, true
		runDir, appEnvSource = w.Copy.RunDir, w.Copy.AppEnv
	}
	for _, declared := range Volumes {
		source := declared.Name
		if w.Copy != nil {
			source = w.Copy.Volumes[declared.Target]
		}
		box.lend(volume(source, declared.Target))
	}
	box.lend(writable(runDir, hostcore.RunDir), readOnly(appEnvSource, appEnv))
	if w.SecretKey != "" {
		secretKey := "/run/secrets/django_secret_key" //nolint:gosec // G101: a file's path
		box.lend(readOnly(w.SecretKey, secretKey))
		box.tell("DJANGO_SECRET_KEY_FILE", secretKey)
	}
	if w.SealPublic != "" {
		sealPublic := "/run/secrets/seal_public_key"
		box.lend(readOnly(w.SealPublic, sealPublic))
		box.tell("SEVERINO_SEAL_PUBLIC_KEY_FILE", sealPublic)
	}
	if w.TailscaleRun != "" {
		// Read-only is enough: connecting to a Unix socket needs no write to
		// its mount, and the daemon answers whois to any local caller while
		// only a write to it needs root.
		box.lend(readOnly(w.TailscaleRun, TailscaleRunDir))
		box.tell("SEVERINO_TAILSCALED_SOCKET", TailscaledSocket)
	}
	w.key().lend(&box)
	return box
}

// releasePhase runs web's release phase (ReleaseArgs, of command) to its end, its output
// in log, for no longer than bound. A container still running then prints
// every process's stacks, given grace to, before it is removed, so the log
// says where it stood. It says "ok", "failed" or "timeout", and how long it
// ran. A run the caller cancels ends the same way, as a timeout.
func releasePhase(ctx context.Context, docker func(context.Context, ...string) *hostcore.Cmd, web Web, bound, grace time.Duration, log io.Writer, command ...string) (string, time.Duration) {
	name := web.name() + ReleaseSuffix
	ended := context.WithoutCancel(ctx)
	// One a killed run left holds the name.
	_ = docker(ended, removal(name)...).Run()
	args := web.ReleaseArgs(command...)
	fmt.Fprintf(log, "$ docker %s\n", strings.Join(args, " "))
	started := time.Now()
	// Not ctx: cancelling it would kill the client and leave the container.
	run := docker(ended, args...)
	run.Stdout, run.Stderr = log, log
	// Closed rather than sent on, so every wait below sees an exit that
	// came while an earlier one waited.
	exited := make(chan struct{})
	var err error
	go func() { err = run.Run(); close(exited) }()
	timer := time.NewTimer(bound)
	defer timer.Stop()
	select {
	case <-exited:
		if err != nil {
			fmt.Fprintf(log, "(%v)\n", err)
			return "failed", time.Since(started)
		}
		return "ok", time.Since(started)
	case <-timer.C:
	case <-ctx.Done():
	}
	_ = docker(ended, "exec", name, "sh", "-c", stacksScript).Run()
	select {
	case <-exited:
	case <-time.After(grace):
	}
	_ = docker(ended, removal(name)...).Run()
	select {
	case <-exited:
	case <-time.After(StopBound):
	}
	fmt.Fprintf(log, "(the release phase was ended, still running, after %s)\n", time.Since(started).Round(time.Second))
	return "timeout", time.Since(started)
}
