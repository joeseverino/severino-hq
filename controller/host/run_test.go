package host

import (
	"context"
	"io"
	"log/slog"
	"os"
	"path/filepath"
	"slices"
	"strings"
	"sync"
	"testing"
	"testing/synctest"
	"time"

	"github.com/joeseverino/severino-hq/controller/host/hosttest"
	"github.com/joeseverino/severino-hq/controller/internal/hostcore"
)

// webHost is HQ's container, as Docker holds it apart from its client, and
// the daemon that answers for it.
type webHost struct {
	hosttest.Programs
	runner *WebRunner
	mu     sync.Mutex
	// health is what each read of HQ's health answers, the last one from then
	// on; "" is a read that fails.
	health []string
	// release and web are what the client of each container does.
	release, web func(hosttest.Call) error
	// stopped closes as Docker stops HQ, and gone as it removes a release
	// phase still running.
	stopped, gone chan struct{}
	running       bool
	// down is how many calls find no daemon.
	down  int
	notes []string
}

func newWebHost(t *testing.T) *webHost {
	t.Helper()
	root := t.TempDir()
	h := &webHost{health: []string{"starting", "healthy"}, stopped: make(chan struct{}), gone: make(chan struct{})}
	h.release = func(hosttest.Call) error { return nil }
	h.web = func(hosttest.Call) error { <-h.stopped; return nil }
	h.Answer = h.answer
	put(t, filepath.Join(root, "release"), "ghcr.io/example/hq@"+digest+"\n")
	h.runner = &WebRunner{
		Release: filepath.Join(root, "release"), SecretDir: filepath.Join(root, "web"), RootUID: os.Getuid(), WebUID: os.Getuid(),
		Docker: h.Docker,
		Notify: func(state string) error {
			h.mu.Lock()
			defer h.mu.Unlock()
			h.notes = append(h.notes, state)
			return nil
		},
		Poll: WebPoll, Await: time.Minute, Stop: StopBound, Migrate: ReleaseBound,
		Stdout: io.Discard, Stderr: io.Discard, Log: slog.New(slog.DiscardHandler),
	}
	if err := os.Mkdir(h.runner.SecretDir, 0o700); err != nil {
		t.Fatal(err)
	}
	h.render(t)
	return h
}

func (h *webHost) render(t *testing.T) {
	if err := os.WriteFile(filepath.Join(h.runner.SecretDir, hostcore.AppEnvName), []byte("A=1\n"), 0o400); err != nil {
		t.Error(err)
	}
}

func (h *webHost) unrender() { os.Remove(filepath.Join(h.runner.SecretDir, hostcore.AppEnvName)) }

func (h *webHost) answer(c hosttest.Call) error {
	out, runs, err := h.held(c)
	if err != nil {
		return err
	}
	if runs != nil {
		return runs(c)
	}
	return c.Says(out)
}

// held is what the daemon says to c, or the container c starts.
func (h *webHost) held(c hosttest.Call) (out string, runs func(hosttest.Call) error, err error) {
	h.mu.Lock()
	defer h.mu.Unlock()
	if h.down > 0 {
		h.down--
		return "", nil, c.Fails("")
	}
	switch {
	case c.Is("docker run ") && strings.HasSuffix(c.Line, " release"):
		return "", h.release, nil
	case c.Is("docker run "):
		h.running = true
		return "", h.web, nil
	case c.Is("docker attach "):
		return "", func(hosttest.Call) error { <-h.stopped; return nil }, nil
	case c.Is("docker container ls ") && h.running:
		return hostcore.Container + " running\n", nil, nil
	case c.Is("docker inspect "):
		health := h.health[0]
		h.health = h.health[min(1, len(h.health)-1):]
		if health == "" {
			return "", nil, c.Fails("")
		}
		return health + "\n", nil, nil
	case c.Is("docker rm --force "+hostcore.Container+ReleaseSuffix) && h.called(stacksCall) == 1:
		close(h.gone)
	case c.Line == stopCall && h.running:
		h.running = false
		close(h.stopped)
	}
	return "", nil, nil
}

var (
	stopCall   = "docker " + strings.Join(stopping, " ")
	stacksCall = "docker exec " + hostcore.Container + ReleaseSuffix + " sh -c " + stacksScript
	serveCall  = "docker run --pull never --rm --name " + hostcore.Container + " "
)

// called is how many calls start with start.
func (h *webHost) called(start string) (times int) {
	for _, call := range h.Lines() {
		if strings.HasPrefix(call, start) {
			times++
		}
	}
	return times
}

// told is how many times the service manager was told what starts with state.
func (h *webHost) told(state string) (times int) {
	h.mu.Lock()
	defer h.mu.Unlock()
	for _, note := range h.notes {
		if strings.HasPrefix(note, state) {
			times++
		}
	}
	return times
}

// during runs HQ for span, until everything waits, before it is stopped,
// which ends it cleanly.
func (h *webHost) during(t *testing.T, span time.Duration, then func()) {
	t.Helper()
	ctx, stop := context.WithCancel(t.Context())
	ended := make(chan error, 1)
	go func() { ended <- h.runner.Run(ctx) }()
	time.Sleep(span)
	synctest.Wait()
	if then != nil {
		then()
	}
	stop()
	if err := <-ended; err != nil {
		t.Errorf("a requested stop failed the unit: %v", err)
	}
}

// A start removes a container left behind, migrates, then serves, and is
// ready at the first healthy read, from which every poll pings the watchdog.
func TestHQIsReadyOnlyWhenHealthyAndStopsCleanly(t *testing.T) {
	synctest.Test(t, func(t *testing.T) {
		h := newWebHost(t)
		h.during(t, WebPoll*3/2, func() {
			if h.told("READY=1") != 0 || h.told("WATCHDOG=1") != 0 {
				t.Errorf("ready before HQ was healthy: %q", h.notes)
			}
			time.Sleep(4 * WebPoll)
			synctest.Wait()
			if h.told("READY=1") != 1 || h.told("WATCHDOG=1") != 3 {
				t.Errorf("not ready once, and pinged on each poll after: %q", h.notes)
			}
		})
		calls := h.Lines()
		if !slices.Equal(calls[:2], []string{stopCall, "docker rm --force --volumes " + hostcore.Container}) || h.called(stopCall) != 2 {
			t.Errorf("a stale container is not stopped and removed first, or HQ not asked to stop:\n%s", strings.Join(calls, "\n"))
		}
		migrated := slices.IndexFunc(calls, func(call string) bool { return strings.HasSuffix(call, " release") })
		served := slices.IndexFunc(calls, func(call string) bool { return strings.HasPrefix(call, serveCall) })
		if migrated < 0 || served < migrated {
			t.Errorf("the web did not start after its release phase:\n%s", strings.Join(calls, "\n"))
		}
	})
}

// A start that cannot go on, and an HQ that ends or turns unhealthy, each fail
// the unit, which systemd restarts, and leave no container serving. None
// starts a web on a database its release phase did not migrate.
func TestAnHQThatCannotServeFailsItsUnit(t *testing.T) {
	for _, tc := range []struct {
		name, says    string
		change        func(h *webHost)
		serves, ready bool
	}{
		{"its release is a tag", "digest", func(h *webHost) { _ = os.WriteFile(h.runner.Release, []byte("ghcr.io/example/hq:latest\n"), 0o600) }, false, false},
		{"no environment", ErrNotRendered.Error(), (*webHost).unrender, false, false},
		{"it fails to migrate", "did not migrate: failed", func(h *webHost) { h.release = func(c hosttest.Call) error { return c.Fails("") } }, false, false},
		{"it is still migrating at its bound", "did not migrate: timeout", func(h *webHost) { h.release = func(c hosttest.Call) error { <-h.gone; return c.Fails("") } }, false, false},
		{"it never becomes healthy", "did not become healthy", func(h *webHost) { h.health = []string{"starting", "unhealthy"} }, true, false},
		{"it turns unhealthy", "turned unhealthy", func(h *webHost) { h.health = []string{"healthy", "unhealthy"} }, true, true},
		{"it dies", "stopped on its own", func(h *webHost) {
			h.web = func(c hosttest.Call) error { h.mu.Lock(); h.running = false; h.mu.Unlock(); return c.Exits(3, "", "") }
		}, true, false},
	} {
		t.Run(tc.name, func(t *testing.T) {
			synctest.Test(t, func(t *testing.T) {
				h := newWebHost(t)
				tc.change(h)

				// Past every bound of a start, so one that serves ends here.
				ctx, stop := context.WithTimeout(t.Context(), time.Hour)
				defer stop()

				err := h.runner.Run(ctx)

				if err == nil || !strings.Contains(err.Error(), tc.says) {
					t.Fatalf("ended %v, not %q", err, tc.says)
				}
				if h.running || (h.called(serveCall) == 1) != tc.serves || (h.told("READY=1") == 1) != tc.ready {
					t.Errorf("left serving %v, told %q:\n%s", h.running, h.notes, strings.Join(h.Lines(), "\n"))
				}
				if asked := h.called(stacksCall) == 1; asked != strings.HasSuffix(tc.says, "timeout") {
					t.Errorf("the release phase's stacks were asked for: %v", asked)
				}
			})
		})
	}
}

// A container that outlives its stop fails the run within the runner's bound,
// so the unit's stop ends there rather than at systemd's kill.
func TestAContainerThatOutlivesItsStopFailsTheRunWithinTheBound(t *testing.T) {
	synctest.Test(t, func(t *testing.T) {
		h := newWebHost(t)
		h.web = func(hosttest.Call) error { <-h.gone; return nil }
		defer close(h.gone)
		ctx, stop := context.WithTimeout(t.Context(), 3*WebPoll)
		defer stop()
		began := time.Now()

		err := h.runner.Run(ctx)

		if err == nil || !strings.Contains(err.Error(), "still running") || time.Since(began) != 3*WebPoll+StopBound {
			t.Errorf("a container that outlived its stop ended %v after %s", err, time.Since(began))
		}
	})
}

// A dockerd restart under live-restore ends the container's client and leaves
// the container running: HQ keeps that container, stays up through the
// restart, and pings again once Docker answers.
func TestHQKeepsItsContainerAcrossADockerRestart(t *testing.T) {
	synctest.Test(t, func(t *testing.T) {
		h := newWebHost(t)
		restarted := make(chan struct{})
		// Its client ends as docker run's does on losing the daemon.
		h.web = func(c hosttest.Call) error { <-restarted; return c.Exits(125, "", "") }
		h.during(t, 5*WebPoll, func() {
			h.mu.Lock()
			h.down = 3
			h.mu.Unlock()
			close(restarted)
			before := h.told("WATCHDOG=1")
			time.Sleep(10 * WebPoll)
			synctest.Wait()
			if h.told("WATCHDOG=1") < before+3 || h.called(stopCall) != 1 ||
				h.called("docker attach --no-stdin --sig-proxy=false "+hostcore.Container) != 1 {
				t.Errorf("HQ was not kept, attached again and pinged for across a Docker restart: %q\n%s", h.notes, strings.Join(h.Lines(), "\n"))
			}
		})
	})
}

// The environment is waited for, and a stop that comes first is clean.
func TestTheEnvironmentIsWaitedFor(t *testing.T) {
	synctest.Test(t, func(t *testing.T) {
		h := newWebHost(t)
		h.unrender()
		h.during(t, 3*WebPoll, nil)
		if len(h.Calls()) != 0 {
			t.Errorf("a container was started without its environment:\n%s", strings.Join(h.Lines(), "\n"))
		}
		h.during(t, 3*WebPoll, func() {
			h.render(t)
			time.Sleep(4 * WebPoll)
			synctest.Wait()
			if h.told("READY=1") != 1 {
				t.Errorf("HQ did not start once its environment came: %q", h.notes)
			}
		})
	})
}

func TestAnUnreadableHealthSendsNoPing(t *testing.T) {
	synctest.Test(t, func(t *testing.T) {
		h := newWebHost(t)
		h.health = []string{"healthy", ""}
		h.during(t, 9*WebPoll/2, nil)
		if reads := h.called("docker inspect "); reads != 4 || h.told("READY=1") != 1 || h.told("WATCHDOG=1") != 0 {
			t.Errorf("read %d times, told %q", reads, h.notes)
		}
	})
}

func TestTheWebUnitsWatchdogOutlastsTwoPolls(t *testing.T) {
	value := unitValue(t, filepath.Join(shippedUnits, "severino-hq-web.service"), "WatchdogSec")
	limit, err := time.ParseDuration(value)
	if err != nil {
		t.Fatalf("WatchdogSec=%q is not a span this test reads: %v", value, err)
	}
	// sd_watchdog_enabled(3): ping at least every half of the limit.
	if WebPoll > limit/2 {
		t.Errorf("the web runner polls every %s, more than half of WatchdogSec=%s, so a healthy HQ can be killed", WebPoll, value)
	}
}
