package host

import (
	"bytes"
	"context"
	"encoding/json"
	"fmt"
	"io"
	"os"
	"os/exec"
	"path/filepath"
	"slices"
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
	// SealPublic is the public key the web seals secrets to, root's file
	// (SealPublicKey), when a controller pass has written it. Without it HQ
	// holds no sealed secret.
	SealPublic string
	// TailscaleRun is tailscaled's runtime directory on the host
	// (TailscaleRunDir), on a host that has a tailnet. HQ asks the daemon's
	// socket in it which tailnet device sent each agent call; without it HQ
	// has no tailnet to place a call on, and says so.
	TailscaleRun string
	// Signer is the web's directory of the TPM signer's socket on a host
	// whose configuration names a signer (package sign). HQ signs its
	// sign-in there and never holds the key; without it HQ keeps a key file.
	Signer string
	// Copy, when set, runs the containers on a copy of production rather
	// than on it: the rehearsal's.
	Copy *Copy
}

// Copy is how a rehearsal's containers differ from the live ones, and a
// drill's (`hq-host drill`, CI's boot of an image): each difference is one
// field, and everything else is the live run's.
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

// Spool is the web container's temporary space, made by the image owned by
// HQ's account (Dockerfile). It is no state of HQ's, so no Volume names it
// and no backup reads it.
const Spool = "/spool"

// WebSocketDir is the directory of the web's own sockets, its probe among them
// (hq/config/serve.py PROBE_SOCKET), which the image makes HQ's account's
// alone. The root is read-only, so it is given a tmpfs of its own there,
// with the same owner and mode.
const WebSocketDir = "/run/hq-web"

// webSocketTmpfs is the --tmpfs value for WebSocketDir.
func webSocketTmpfs() string {
	return fmt.Sprintf("%s:uid=%d,gid=%d,mode=0700", WebSocketDir, hostcore.WebUID, hostcore.WebGID)
}

func (w Web) name() string {
	if w.Copy != nil {
		return w.Copy.Name
	}
	return hostcore.Container
}

// Args are the web container's `docker run` arguments, after "docker". Live,
// it is removed when it stops and has no restart policy: the unit restarts
// it, so one thing decides when HQ runs. A copy's runs detached and stays
// until the rehearsal removes it, so its log outlives its exit.
func (w Web) Args() []string {
	period := w.StartPeriod
	if period == 0 {
		period = HealthStartPeriod
	}
	// The real socket peer reaches HQ, not a bridge gateway address.
	head := []string{"run", "--rm", "--name", w.name(), "--network", "host"}
	if w.Copy != nil {
		head = []string{"run", "-d", "--name", w.name(), "--network", "none"}
	}
	args := w.run(append(head,
		// Checked every 2s while starting, not at the image's 30s interval, so
		// the unit is ready when HQ is.
		"--health-start-period", period.String(),
		"--health-start-interval", "2s",
	)...)
	return append(args, w.Image)
}

// ReleaseArgs are the release phase's: the release's image on the web's own
// mounts and limits, with no network, running `manage.py release` to its end
// before a web starts on what it migrated. Live, it keeps the database first
// where a release that fails puts it back (SchemaSnapshot). A drill's may run
// command in its place, as the upgrade drill seeds its database.
func (w Web) ReleaseArgs(command ...string) []string {
	args := w.run("run", "--rm", "--name", w.name()+ReleaseSuffix, "--network", "none")
	if w.Copy == nil {
		args = append(args, "--env", "SEVERINO_SCHEMA_SNAPSHOT=/data/"+SchemaSnapshot)
	}
	if len(command) == 0 {
		command = []string{"python", "manage.py", "release"}
	}
	return append(append(args, w.Image), command...)
}

// run is what both containers share, after head.
func (w Web) run(head ...string) []string {
	args := slices.Concat(head, []string{
		"--cap-drop", "ALL",
		"--security-opt", "no-new-privileges:true",
		"--read-only",
		"--tmpfs", "/tmp:rw,noexec,nosuid,size=256m",
		"--tmpfs", webSocketTmpfs(),
		// A runaway request loop degrades HQ, not the services beside it.
		"--pids-limit", "512",
		"--memory", "1g",
		// Where the database, uploads and exports live is the image's to say
		// (Dockerfile). A request body is spooled whole and an upload written
		// again, so the temporary space is on disk, not the RAM-backed /tmp,
		// and the container's own: a volume with no name, which --rm removes
		// with it, so a web starting beside another never sees its files.
		"--mount", "type=volume,target=" + Spool,
		"--env", "TMPDIR=" + Spool,
		"--env", "SEVERINO_CONTROLLER_DOORBELL=" + ControllerDoorbell,
		"--env", "SEVERINO_BRIDGE_SOCKET=" + BridgeSocket,
		"--env", "SEVERINO_AUTOMATION_BRIDGE_SOCKET=" + AutomationBridgeSocket,
		"--env", "SEVERINO_EVENTS_BRIDGE_SOCKET=" + EventsBridgeSocket,
	})
	runDir, appEnvSource := hostcore.RunDir, filepath.Join(WebSecretDir, hostcore.AppEnvName)
	if w.Copy != nil {
		// Only the image Deploy verified and pulled, never one fetched in its place.
		args = append(args, "--pull", "never")
		if w.Copy.Label != "" {
			args = append(args, w.Copy.Label)
		}
		runDir, appEnvSource = w.Copy.RunDir, w.Copy.AppEnv
	}
	for _, volume := range Volumes {
		source := volume.Name
		if w.Copy != nil {
			source = w.Copy.Volumes[volume.Target]
		}
		// A volume with no source is the container's own.
		mount := "type=volume,target=" + volume.Target
		if source != "" {
			mount = "type=volume,source=" + source + ",target=" + volume.Target
		}
		args = append(args, "--mount", mount)
	}
	appEnv := "/run/secrets/" + hostcore.AppEnvName
	// A bind's source must exist: --mount refuses a missing one instead of
	// creating a directory where a file belongs.
	args = append(args,
		"--mount", "type=bind,source="+runDir+",target="+hostcore.RunDir,
		"--mount", readOnly(appEnvSource, appEnv),
		// HQ reads its environment from where it is mounted, told here once.
		"--env", "SEVERINO_APP_ENV_PATH="+appEnv,
	)
	if w.SealPublic != "" {
		sealPublic := "/run/secrets/seal_public_key"
		args = append(args,
			"--mount", readOnly(w.SealPublic, sealPublic),
			"--env", "SEVERINO_SEAL_PUBLIC_KEY_FILE="+sealPublic,
		)
	}
	if w.TailscaleRun != "" {
		// Read-only is enough: connecting to a Unix socket needs no write to
		// its mount, and the daemon answers whois to any local caller while
		// only a write to it needs root.
		args = append(args,
			"--mount", readOnly(w.TailscaleRun, TailscaleRunDir),
			"--env", "SEVERINO_TAILSCALED_SOCKET="+TailscaledSocket,
		)
	}
	if w.Signer != "" {
		// HQ is told the signer's socket whenever the host names one, so a
		// directory that is not there yet fails sign-in saying so, and never
		// leaves HQ to make a key file of its own. A bind's source must exist.
		args = append(args, "--env", "SEVERINO_SIGNER_SOCKET="+SignSocketTarget+"/"+SignSocketName)
		if info, err := os.Lstat(w.Signer); err == nil && info.IsDir() {
			args = append(args, "--mount", readOnly(w.Signer, SignSocketTarget))
		}
	}
	// No certificate authority: HQ reads none. Provider HTTPS on the private
	// network is the controller's, which builds its bundle from the host's store.
	return args
}

// releasePhase runs web's release phase (ReleaseArgs) to its end, its output
// in log, for no longer than bound. A container still running then prints
// every process's stacks, given grace to, before it is removed, so the log
// says where it stood. It says "ok", "failed" or "timeout", and how long it
// ran. A run the caller cancels ends the same way, as a timeout.
func releasePhase(ctx context.Context, docker func(context.Context, ...string) *exec.Cmd, web Web, bound, grace time.Duration, log io.Writer) (string, time.Duration) {
	name := web.name() + ReleaseSuffix
	ended := context.WithoutCancel(ctx)
	// One a killed run left holds the name.
	_ = docker(ended, "rm", "--force", name).Run()
	args := web.ReleaseArgs()
	fmt.Fprintf(log, "$ docker %s\n", strings.Join(args, " "))
	started := time.Now()
	// Not ctx: cancelling it would kill the client and leave the container.
	run := docker(ended, args...)
	run.Stdout, run.Stderr = log, log
	if err := run.Start(); err != nil {
		fmt.Fprintf(log, "(%v)\n", err)
		return "failed", 0
	}
	exited := make(chan error, 1)
	go func() { exited <- run.Wait() }()
	timer := time.NewTimer(bound)
	defer timer.Stop()
	select {
	case err := <-exited:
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
	case <-exited: //nolint:errcheck // ended on purpose, so how it exited says nothing
	case <-time.After(grace):
	}
	_ = docker(ended, "rm", "--force", name).Run()
	select {
	case <-exited: //nolint:errcheck // removed on purpose
	case <-time.After(StopBound):
	}
	fmt.Fprintf(log, "(the release phase was ended, still running, after %s)\n", time.Since(started).Round(time.Second))
	return "timeout", time.Since(started)
}
