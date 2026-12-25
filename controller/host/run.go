package host

import (
	"context"
	"errors"
	"fmt"
	"io"
	"log/slog"
	"os"
	"path/filepath"
	"strconv"
	"strings"
	"time"

	"github.com/joeseverino/severino-hq/controller/internal/clock"
	"github.com/joeseverino/severino-hq/controller/internal/flock"
	"github.com/joeseverino/severino-hq/controller/internal/hostcore"
)

// WebRunner is the web unit's main process. It waits for the rendered
// environment, runs the container, hands it HQ's port once it answers its
// health check (port.go), and only then tells the service manager HQ is
// ready: a start or a restart of the unit succeeds when HQ serves and fails
// when it cannot, and one that cannot never holds the port. Asked to, it
// hands the port on to another container while the first still serves
// (handover.go).
type WebRunner struct {
	// Release names the image to run (ReleaseFile on a host).
	Release string
	// SecretDir holds the rendered environment (WebSecretDir on a host).
	SecretDir       string
	RootUID, WebUID int
	// Docker builds a docker command; a test substitutes its own.
	Docker func(ctx context.Context, args ...string) *hostcore.Cmd
	// Notify sends one sd_notify state.
	Notify func(state string) error
	// Poll is how often the environment, an ask and a health not yet healthy
	// are looked at (WebPoll on a host); Await
	// bounds the wait for the environment, after which the start fails and
	// the unit tries again.
	Poll, Await time.Duration
	// StartPeriod is the container's health start period (Web.StartPeriod).
	StartPeriod time.Duration
	// Stop bounds a stop, from the ask to the container's exit (StopBound on
	// a host), and Migrate the release phase (ReleaseBound on a host).
	Stop, Migrate time.Duration
	// Hand sends HQ's port to the web waiting in one of the Handoffs
	// (WebHandoffs on a host).
	Hand     func(ctx context.Context, dir string) error
	Handoffs [2]string
	// Asks is how a handover is asked for and answered. HandOver is the one
	// this process was started again to do, and Again starts it again to do
	// one, returning only where it could not.
	Asks     Asks
	HandOver *Handover
	Again    func(Handover) error
	// Overlaps names the image a deploy found may serve beside the one before
	// it (OverlapFile on a host).
	Overlaps string
	// Lock is taken as the unit starts (WebLock on a host), for no longer than
	// Await.
	Lock string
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
	// Key is what holds HQ's sign-in key (Web.ClientKey), read as each web
	// starts.
	Key            func() (ClientKey, error)
	Stdout, Stderr io.Writer
	Log            *slog.Logger
}

// WebPoll is how often a host's web runner looks for what HQ waits on: its
// environment, its first healthy read and an ask to hand over.
const WebPoll = 2 * time.Second

// HealthEvery is how often a healthy HQ's health is read again, and so how
// often it pings the watchdog: as often as the image's HEALTHCHECK can change
// it, and under half the unit's WatchdogSec=, the pace sd_watchdog_enabled(3)
// asks for. A read that is not healthy is followed by one a poll later.
const HealthEvery = 30 * time.Second

// stopping asks docker to stop containers, killing each once StopGrace has
// passed.
func stopping(containers ...string) []string {
	return append([]string{"stop", "--time", strconv.Itoa(int(StopGrace / time.Second))}, containers...)
}

// ErrNotRendered is a start that found no environment to run on.
var ErrNotRendered = errors.New("the application environment was not rendered")

// serving is one web's container, which is known by its id whatever its name,
// so the process that watches it need not be the one that started it.
type serving struct {
	id, image, handoff string
	// exited closes once the container has stopped, as ended says it did.
	exited chan struct{}
	ended  string
	// leave ends the programs that follow it, and leaves it running.
	leave func()
}

// Run returns when the container has stopped, or a stop came while it
// waited: nil after a stop the service manager asked for, an error for
// anything else.
func (r *WebRunner) Run(ctx context.Context) error {
	web, err := r.first(ctx)
	if err != nil {
		if ctx.Err() == nil {
			return err
		}
		_ = r.Notify("STOPPING=1")
		if web != nil {
			return r.stop(web)
		} else if r.HandOver != nil {
			r.clear(context.Background())
		}
		return nil
	}
	return r.supervise(ctx, web)
}

// first is the web this process watches from here: the one that serves, when
// this was started again to hand over from it, and else one it starts. A web
// comes back with an error only where a stop found it still starting.
func (r *WebRunner) first(ctx context.Context) (*serving, error) {
	if r.HandOver != nil {
		return r.adopt(ctx, *r.HandOver)
	}
	web, err := r.web(ctx)
	if err != nil {
		return nil, err
	}
	// Containers left by a crash hold the names, and nothing else may run as HQ.
	r.clear(ctx)
	// Every start migrates first, in a container of its own, as an init
	// container runs before its pod's: a deploy's restart, a boot and the first
	// start on an empty volume alike. A web never starts on a schema its image
	// would not have (hq/config/serve.py migrated).
	if err := r.migrate(ctx, web); err != nil {
		return nil, err
	}
	web.Handoff = r.Handoffs[0]
	started, err := r.start(web)
	if err != nil {
		return nil, err
	}
	if err = r.healthy(ctx, started); err == nil {
		err = r.Hand(ctx, started.handoff)
	}
	if err != nil {
		if ctx.Err() != nil {
			return started, err
		}
		return nil, errors.Join(err, r.stop(started))
	}
	if err := r.Asks.take(); err != nil {
		r.Log.Error("HQ can hand over to no other web until it restarts.", slog.String("event", "host.web.asks"), slog.String("error", err.Error()))
	}
	if err := r.Notify("READY=1\nSTATUS=HQ is healthy."); err != nil {
		return nil, errors.Join(fmt.Errorf("the service manager was not told HQ is ready: %w", err), r.stop(started))
	}
	r.Log.Info("HQ is healthy.", slog.String("event", "host.web.ready"))
	return started, nil
}

// clear stops each web, whoever started it, as a deploy would stop it, then
// removes it with its own temporary space.
func (r *WebRunner) clear(ctx context.Context) {
	_ = r.Docker(ctx, stopping(webNames...)...).Run()
	_ = r.Docker(ctx, removal(webNames...)...).Run()
}

// web is the web container the release recorded now runs, with the
// environment rendered now.
func (r *WebRunner) web(ctx context.Context) (Web, error) {
	// A rollback replacing the database holds it, and says which image to run
	// before it lets go.
	release, err := flock.Lock{Path: r.Lock, Wait: r.Await}.Shared(ctx)
	if err != nil {
		return Web{}, err
	}
	release()
	image, err := r.image()
	if err != nil {
		return Web{}, err
	}
	if err := r.awaitRendered(ctx); err != nil {
		return Web{}, err
	}
	web := Web{Image: image, StartPeriod: r.StartPeriod}
	if r.sealPublic() {
		web.SealPublic = r.SealPublic
	}
	if r.tailnet() {
		web.TailscaleRun = r.TailscaleRun
	}
	web.ClientKey, err = r.Key()
	return web, err
}

// migrate runs web's release phase.
func (r *WebRunner) migrate(ctx context.Context, web Web) error {
	_ = r.Notify("STATUS=Migrating.")
	state, took := releasePhase(ctx, r.Docker, web, r.Migrate, r.Poll, r.Stdout)
	if ctx.Err() != nil {
		return ctx.Err()
	}
	r.Log.Info("The release phase ended.", slog.String("event", "host.web.migrated"),
		slog.String("state", state), slog.Duration("took", took))
	if state != "ok" {
		return fmt.Errorf("the release phase did not migrate: %s after %s", state, took.Round(time.Second))
	}
	return nil
}

// start starts web's container and follows it.
func (r *WebRunner) start(web Web) (*serving, error) {
	r.Log.Info("HQ is starting.", slog.String("event", "host.web.starting"), slog.String("image", web.Image))
	// Not under a stop's context, which would kill the client and leave the
	// container.
	ctx := context.Background()
	id, err := r.Docker(ctx, web.Args()...).Said()
	if err != nil {
		_ = r.Docker(ctx, removal(web.name())...).Run()
		return nil, fmt.Errorf("the container did not start: %w", err)
	}
	return r.follow(&serving{id: id, image: web.Image, handoff: web.Handoff}, time.Time{}), nil
}

// adopt is the web that serves already, which over hands over from.
func (r *WebRunner) adopt(ctx context.Context, over Handover) (*serving, error) {
	const held = `{{.State.Status}} {{.Id}} {{.Config.Image}} {{range .Mounts}}{{if eq .Destination "` + WebSocketDir + `"}}{{.Source}}{{end}}{{end}}`
	for {
		out, err := r.Docker(ctx, "inspect", "--format", held, over.Web).Output()
		if err == nil {
			found := strings.Fields(string(out))
			if len(found) != 4 || found[0] != "running" {
				return nil, fmt.Errorf("no web serves to hand over from: %q", strings.TrimSpace(string(out)))
			}
			return r.follow(&serving{id: found[1], image: found[2], handoff: found[3]}, over.Since), nil
		}
		// Docker may be restarting. The watchdog ends a wait that lasts.
		if err := clock.Sleep(ctx, r.Poll); err != nil {
			return nil, err
		}
	}
}

// follow writes web's output from since on, all of it where since is zero,
// and closes web.exited once its container has stopped, as Docker reads it
// rather than as its client does. A dockerd restart under live-restore leaves
// the container running and ends its clients, so a client's exit is only a
// sign to ask Docker: while it cannot answer the ask is repeated, a container
// still running is followed again, and one that is gone or stopped is HQ
// stopping.
func (r *WebRunner) follow(web *serving, since time.Time) *serving {
	ctx, cancel := context.WithCancel(context.Background())
	left := make(chan struct{})
	web.exited = make(chan struct{})
	web.leave = func() { cancel(); <-left }
	go func() {
		defer close(left)
		for {
			quiet := r.output(ctx, web.id, since)
			_ = r.Docker(ctx, "wait", web.id).Run()
			since = time.Now()
			state, ended, read := r.containerState(ctx, web.id)
			for ; !read && ctx.Err() == nil; state, ended, read = r.containerState(ctx, web.id) {
				_ = clock.Sleep(ctx, r.Poll)
			}
			quiet(read && state != "running")
			if ctx.Err() != nil {
				return
			}
			if state != "running" {
				web.ended = ended
				close(web.exited)
				return
			}
			r.Log.Info("HQ's container outlived its Docker client; following it again.", slog.String("event", "host.web.followed"))
			// At most one client a poll, should following end at once.
			_ = clock.Sleep(ctx, r.Poll)
		}
	}()
	return web
}

// output writes the container's output from since on until quiet, which gives
// one that has ended a moment to write its last.
func (r *WebRunner) output(ctx context.Context, id string, since time.Time) (quiet func(ended bool)) {
	ctx, cancel := context.WithCancel(ctx)
	args := []string{"logs", "--follow"}
	if !since.IsZero() {
		args = append(args, "--since", since.UTC().Format(time.RFC3339Nano))
	}
	logs := r.Docker(ctx, append(args, id)...)
	logs.Stdout, logs.Stderr = r.Stdout, r.Stderr
	wrote := make(chan struct{})
	go func() { defer close(wrote); _ = logs.Run() }()
	return func(ended bool) {
		if ended {
			select {
			case <-wrote:
			case <-time.After(r.Poll):
			}
		}
		cancel()
		<-wrote
	}
}

// containerState is a container's state as Docker lists it ("running",
// "exited") and in its own words ("Exited (3) 2 seconds ago"), "gone" when
// Docker has no such container, and read false when Docker did not answer. A
// listing answers whether or not the container is there, where an inspect
// fails alike for a missing container and a daemon that is down.
func (r *WebRunner) containerState(ctx context.Context, id string) (state, said string, read bool) {
	out, err := r.Docker(ctx, "container", "ls", "--all", "--filter", "id="+id, "--format", "{{.State}} {{.Status}}").Output()
	if err != nil {
		return "", "", false
	}
	if state, said, _ = strings.Cut(strings.TrimSpace(string(out)), " "); state == "" {
		state, said = "gone", "it is gone"
	}
	return state, said, true
}

// healthy waits until web is.
func (r *WebRunner) healthy(ctx context.Context, web *serving) error {
	for {
		if err := clock.Sleep(ctx, r.Poll); err != nil {
			return err
		}
		select {
		case <-web.exited:
			return r.died(web)
		default:
		}
		switch hostcore.Health(ctx, r.Docker, web.id) {
		case "healthy":
			return nil
		case "unhealthy":
			// Past its start period and failing: the start fails now, so a
			// deploy of an image that cannot serve rolls back.
			return errors.New("HQ did not become healthy")
		}
	}
}

func (r *WebRunner) died(web *serving) error {
	return fmt.Errorf("the container stopped on its own: %s", web.ended)
}

// supervise watches the web that serves until it stops. Every read that is
// healthy pings the service manager's watchdog (WatchdogSec= in the unit),
// and one that reads unhealthy stops HQ and fails the unit, which restarts
// it. A read that fails sends no ping, so a Docker that stops answering, or a
// supervisor that stops polling, is the watchdog's to end. A handover runs
// beside it, and the web that takes over is the one watched from then on.
func (r *WebRunner) supervise(ctx context.Context, web *serving) error {
	ticker := time.NewTicker(r.Poll)
	defer ticker.Stop()
	over, stop := context.WithCancel(ctx)
	defer stop()
	// When the health is next read: at once for a web that takes over.
	var due time.Time
	var under *handingOver
	if r.HandOver != nil {
		under = r.handOver(over, web)
	}
	// end stops every web of this process's, each within the one bound, since
	// the service manager gives them one between them.
	end := func(why error) error {
		stop()
		stopped := make(chan error, 1)
		go func() { stopped <- r.stop(web) }()
		if under != nil {
			<-under.done //nolint:errcheck // stopped on purpose, so how it ended says nothing
		}
		return errors.Join(why, <-stopped)
	}
	for {
		var taken chan *serving
		var done chan error
		if under != nil {
			taken, done = under.taken, under.done
		}
		select {
		case <-web.exited:
			return end(r.died(web))
		case <-ctx.Done():
			_ = r.Notify("STOPPING=1")
			return end(nil)
		case web = <-taken:
			due = time.Time{}
		case err := <-done:
			r.answer(r.HandOver.Nonce, err)
			under = nil
		case now := <-ticker.C:
			// An ask waits while a handover is under way.
			if under == nil {
				r.again(web)
			}
			if now.Before(due) {
				continue
			}
			switch hostcore.Health(ctx, r.Docker, web.id) {
			case "healthy":
				// A ping that is not delivered is a missed one, which the
				// watchdog already answers.
				_ = r.Notify("WATCHDOG=1")
				due = now.Add(HealthEvery)
			case "unhealthy":
				_ = r.Notify("STATUS=HQ is unhealthy.")
				return end(errors.New("HQ turned unhealthy"))
			}
		}
	}
}

// stop stops web's container, waits for it to exit, for no longer than
// r.Stop, and removes it: a container still running then fails the run, which
// returns before the service manager's own stop timeout would kill it. Not
// under a context: the stop is what ends HQ.
func (r *WebRunner) stop(web *serving) error {
	ctx, cancel := context.WithTimeout(context.Background(), r.Stop)
	defer cancel()
	defer web.leave()
	// Its outcome is the container's exit, waited for below, which may come
	// before docker has answered.
	go func() { _ = r.Docker(ctx, stopping(web.id)...).Run() }()
	select {
	case <-web.exited:
		return r.Docker(ctx, removal(web.id)...).Run()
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

// enabled is whether the unit whose link systemd keeps at link is enabled
// here. The link stands while the unit is stopped or restarting, so a tool
// that does not answer is told from one this host does not have.
func enabled(link string) bool {
	_, err := os.Lstat(link)
	return err == nil
}

// tailnet is whether this host has one: tailscaled is enabled here. On a host
// with a tailnet HQ must never run unplaced.
func (r *WebRunner) tailnet() bool {
	return r.TailscaleRun != "" && enabled(r.TailscaledUnit)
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
