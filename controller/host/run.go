package host

import (
	"context"
	"errors"
	"fmt"
	"github.com/joeseverino/severino-hq/controller/internal/clock"
	"github.com/joeseverino/severino-hq/controller/internal/hostcore"
	"io"
	"log/slog"
	"os"
	"os/exec"
	"path/filepath"
	"strconv"
	"strings"
	"time"
)

// WebRunner is the web unit's main process. It waits for the rendered
// environment, runs the container in the foreground, and tells the service
// manager HQ is ready only once HQ answers its health check: a start or a
// restart of the unit succeeds when HQ is healthy and fails when it is not.
type WebRunner struct {
	// Release names the image to run (ReleaseFile on a host).
	Release string
	// SecretDir holds the rendered environment (WebSecretDir on a host).
	SecretDir       string
	RootUID, WebUID int
	// Docker builds a docker command; a test substitutes its own.
	Docker func(ctx context.Context, args ...string) *exec.Cmd
	// Notify sends one sd_notify state.
	Notify func(state string) error
	// Poll is how often the environment and the health are looked at
	// (WebPoll on a host); Await
	// bounds the wait for the environment, after which the start fails and
	// the unit tries again.
	Poll, Await time.Duration
	// StartPeriod is the container's health start period (Web.StartPeriod).
	StartPeriod time.Duration
	// Stop bounds a stop, from the ask to the container's exit (StopBound on
	// a host), and Migrate the release phase (ReleaseBound on a host).
	Stop, Migrate time.Duration
	// SealPublic is where a controller pass writes the public sealing key
	// (SealPublicKey on a host), given to HQ when it is there.
	SealPublic string
	// TailscaledUnit is the link systemd keeps for an enabled tailscaled
	// (TailscaledEnabledUnit on a host): the durable sign that this host has
	// a tailnet, whether or not the daemon is up at this moment. On such a
	// host HQ is always given TailscaleRun, so a daemon that is away makes
	// a call wait rather than run unplaced.
	TailscaledUnit string
	// TailscaleRun is the daemon's runtime directory (TailscaleRunDir on a
	// host), given to HQ on a host with a tailnet.
	TailscaleRun string
	// Signer is the web's socket directory of the TPM signer, on a host
	// whose configuration names one (Web.Signer).
	Signer         string
	Stdout, Stderr io.Writer
	Log            *slog.Logger
}

// WebPoll is how often a host's web runner reads HQ's health, and so how
// often a healthy HQ pings the watchdog: well under half the unit's
// WatchdogSec=, the pace sd_watchdog_enabled(3) asks for.
const WebPoll = 2 * time.Second

// stopping asks docker to stop HQ, killing it once StopGrace has passed.
var stopping = []string{"stop", "--time", strconv.Itoa(int(StopGrace / time.Second)), hostcore.Container}

// ErrNotRendered is a start that found no environment to run on.
var ErrNotRendered = errors.New("the application environment was not rendered")

// Run returns when the container has stopped, or a stop came while it
// waited: nil after a stop the service manager asked for, an error for
// anything else.
func (r *WebRunner) Run(ctx context.Context) error {
	image, err := r.image()
	if err != nil {
		return err
	}
	if err := r.awaitRendered(ctx); err != nil {
		if ctx.Err() != nil {
			return nil
		}
		return err
	}
	// A container left by a crash, or by the compose deployment this
	// replaces, holds the name. It is stopped as a deploy would stop it,
	// then removed with its own temporary space. Nothing else may run as HQ.
	_ = r.Docker(ctx, stopping...).Run()
	_ = r.Docker(ctx, "rm", "--force", "--volumes", hostcore.Container).Run()

	// Not ctx: cancelling it would kill the client; the stop below ends HQ.
	web := Web{Image: image, StartPeriod: r.StartPeriod}
	if r.sealPublic() {
		web.SealPublic = r.SealPublic
	}
	if r.tailnet() {
		web.TailscaleRun = r.TailscaleRun
	}
	web.Signer = r.Signer
	// Every start migrates first, in a container of its own, as an init
	// container runs before its pod's: a deploy's restart, a boot and the first
	// start on an empty volume alike. A web never starts on a schema its image
	// would not have (hq/config/serve.py migrated).
	_ = r.Notify("STATUS=Migrating.")
	state, took := releasePhase(ctx, r.Docker, web, r.Migrate, r.Poll, r.Stdout)
	if ctx.Err() != nil {
		return nil
	}
	r.Log.Info("The release phase ended.", slog.String("event", "host.web.migrated"),
		slog.String("state", state), slog.Duration("took", took))
	if state != "ok" {
		return fmt.Errorf("the release phase did not migrate: %s after %s", state, took.Round(time.Second))
	}
	container := r.Docker(context.WithoutCancel(ctx), web.Args()...)
	container.Stdout, container.Stderr = r.Stdout, r.Stderr
	if err := container.Start(); err != nil {
		return fmt.Errorf("docker could not start the container: %w", err)
	}
	exited := make(chan error, 1)
	go r.follow(context.WithoutCancel(ctx), container, exited)
	r.Log.Info("HQ is starting.", slog.String("event", "host.web.starting"), slog.String("image", image))
	return r.supervise(ctx, exited)
}

// follow sends on exited once HQ's container has stopped, as Docker reads it
// rather than as its client does. A dockerd restart under live-restore leaves
// the container running and ends the client, which exits 125 on losing its
// wait (docker/cli's waitExitOrRemoved), so a client's exit is only a sign to
// ask Docker: while it cannot answer the ask is repeated, a container still
// running gets a client attached again for its output, and one that is gone
// or stopped is HQ stopping.
func (r *WebRunner) follow(ctx context.Context, client *exec.Cmd, exited chan<- error) {
	err := client.Wait()
	for {
		state, read := r.containerState(ctx)
		switch {
		case !read:
			_ = clock.Sleep(ctx, r.Poll)
			continue
		case state != "running":
			exited <- err
			return
		}
		r.Log.Info("HQ's container outlived its Docker client; attaching again.", slog.String("event", "host.web.reattached"))
		client = r.Docker(ctx, "attach", "--no-stdin", "--sig-proxy=false", hostcore.Container)
		client.Stdout, client.Stderr = r.Stdout, r.Stderr
		if err = client.Start(); err == nil {
			err = client.Wait()
		}
		// At most one client a poll, should attaching end at once.
		_ = clock.Sleep(ctx, r.Poll)
	}
}

// containerState is HQ's container's state as Docker lists it ("running",
// "exited"), empty when Docker has no such container, and read false when
// Docker did not answer. A listing answers whether or not the container is
// there, where an inspect fails alike for a missing container and a daemon
// that is down.
func (r *WebRunner) containerState(ctx context.Context) (state string, read bool) {
	out, err := r.Docker(ctx, "container", "ls", "--all", "--filter", "name="+hostcore.Container, "--format", "{{.Names}} {{.State}}").Output()
	if err != nil {
		return "", false
	}
	for line := range strings.Lines(string(out)) {
		if name, state, _ := strings.Cut(strings.TrimSpace(line), " "); name == hostcore.Container {
			return state, true
		}
	}
	return "", true
}

// supervise watches HQ until it stops. Before ready it waits for the first
// healthy answer; after, every poll that reads healthy pings the service
// manager's watchdog (WatchdogSec= in the unit), and one that reads
// unhealthy stops HQ and fails the unit, which restarts it. A read that fails
// sends no ping, so a Docker that stops answering, or a supervisor that
// stops polling, is the watchdog's to end.
func (r *WebRunner) supervise(ctx context.Context, exited <-chan error) error {
	ticker := time.NewTicker(r.Poll)
	defer ticker.Stop()
	ready := false
	for {
		select {
		case err := <-exited:
			if err == nil {
				err = errors.New("exited")
			}
			return fmt.Errorf("the container stopped on its own: %w", err)
		case <-ctx.Done():
			_ = r.Notify("STOPPING=1")
			return r.stop(ctx, exited)
		case <-ticker.C:
			switch r.health(ctx) {
			case "healthy":
				if ready {
					// A ping that is not delivered is a missed one, which
					// the watchdog already answers.
					_ = r.Notify("WATCHDOG=1")
					continue
				}
				ready = true
				if err := r.Notify("READY=1\nSTATUS=HQ is healthy."); err != nil {
					return fmt.Errorf("the service manager was not told HQ is ready: %w", err)
				}
				r.Log.Info("HQ is healthy.", slog.String("event", "host.web.ready"))
			case "unhealthy":
				_ = r.Notify("STATUS=HQ is unhealthy.")
				stopped := r.stop(ctx, exited)
				if ready {
					return errors.Join(errors.New("HQ turned unhealthy"), stopped)
				}
				// Past its start period and failing: the start fails now,
				// so a deploy of an image that cannot serve rolls back.
				return errors.Join(errors.New("HQ did not become healthy"), stopped)
			}
		}
	}
}

// stop stops the container and waits for it to exit, for no longer than
// r.Stop: a container still running then fails the run, which returns before
// the service manager's own stop timeout would kill it. Not ctx, which may be
// cancelled: the stop is what ends HQ.
func (r *WebRunner) stop(ctx context.Context, exited <-chan error) error {
	ctx, cancel := context.WithTimeout(context.WithoutCancel(ctx), r.Stop)
	defer cancel()
	// Its outcome is the container's exit, waited for below, which may come
	// before docker has answered.
	go func() { _ = r.Docker(ctx, stopping...).Run() }()
	select {
	case <-exited: //nolint:errcheck // stopped on purpose, so how it exited says nothing
		return nil
	case <-ctx.Done():
		return fmt.Errorf("HQ was still running %s after it was asked to stop", r.Stop)
	}
}

// sealPublic is whether HQ is given the public sealing key: only root's file,
// in root's directory, that no other account can write, so the account HQ
// shares with the controller cannot choose the key HQ seals to. Anything
// else, a host whose first pass has not written it included, leaves HQ
// holding no sealed secret rather than not starting.
func (r *WebRunner) sealPublic() bool {
	for _, path := range []string{filepath.Dir(r.SealPublic), r.SealPublic} {
		info, err := os.Lstat(path)
		if err != nil {
			return false
		}
		uid, _, ok := hostcore.Ownership(info)
		if !ok || uid != r.RootUID || info.Mode().Perm()&0o022 != 0 {
			return false
		}
	}
	info, err := os.Lstat(r.SealPublic)
	return err == nil && info.Mode().IsRegular()
}

// tailnet is whether this host has one: tailscaled is enabled here. Read
// from the unit's link rather than the socket, which is gone while the
// daemon restarts; on a host with a tailnet HQ must never run unplaced.
func (r *WebRunner) tailnet() bool {
	if r.TailscaledUnit == "" || r.TailscaleRun == "" {
		return false
	}
	_, err := os.Lstat(r.TailscaledUnit)
	return err == nil
}

func (r *WebRunner) image() (string, error) {
	data, err := os.ReadFile(r.Release)
	if err != nil {
		return "", fmt.Errorf("no release is recorded at %s; a deploy writes it", r.Release)
	}
	return Pinned(strings.TrimSpace(string(data)))
}

func (r *WebRunner) awaitRendered(ctx context.Context) error {
	deadline := time.Now().Add(r.Await)
	said := false
	for {
		err := Rendered(r.SecretDir, r.RootUID, r.WebUID)
		if err == nil {
			return nil
		}
		if !said {
			said = true
			_ = r.Notify("STATUS=Waiting for the application environment.")
			r.Log.Info("Waiting for the application environment.", slog.String("event", "host.web.awaiting"), slog.String("reason", err.Error()))
		}
		if time.Now().After(deadline) {
			return fmt.Errorf("%w: %w", ErrNotRendered, err)
		}
		if err := clock.Sleep(ctx, r.Poll); err != nil {
			return err
		}
	}
}

func (r *WebRunner) health(ctx context.Context) string {
	return hostcore.Health(ctx, r.Docker, hostcore.Container)
}
