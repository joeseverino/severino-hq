package host

import (
	"context"
	"errors"
	"fmt"
	"io"
	"log/slog"
	"os"
	"path/filepath"
	"regexp"
	"slices"
	"strings"
	"sync"
	"testing"
	"testing/synctest"
	"time"

	"github.com/joeseverino/severino-hq/controller/host/hosttest"
	"github.com/joeseverino/severino-hq/controller/internal/hostcore"
)

const servedImage = "ghcr.io/example/hq@" + digest

// heldWeb is one web's container, as Docker holds it.
type heldWeb struct {
	id, name, image, handoff string
	// health is what each read of it answers, the last one from then on; ""
	// is a read that fails.
	health []string
	// stopped closes as it stops, and healthy is that it once read healthy.
	stopped chan struct{}
	healthy bool
	// deaf is that a stop does not stop it.
	deaf bool
}

func (w *heldWeb) running() bool {
	select {
	case <-w.stopped:
		return false
	default:
		return true
	}
}

// webHost is the containers a web runner starts, and the daemon that answers
// for them.
type webHost struct {
	hosttest.Programs
	runner *WebRunner
	mu     sync.Mutex
	webs   []*heldWeb
	// health is each new web's.
	health []string
	// said is what a new web's log holds, and ready that it answers its
	// health check once asked.
	said  string
	ready bool
	// starts is what a new web does as it starts.
	starts func(*heldWeb)
	// release is what the client of a release phase does, and gone closes as
	// Docker removes one still running.
	release func(hosttest.Call) error
	gone    chan struct{}
	// lost ends every client that follows a container, and down is how many
	// calls then find no daemon.
	lost chan struct{}
	down int
	// port is the webs that hold HQ's port, and refuses why none will.
	port    []*heldWeb
	refuses error
	notes   []string
	// deaf is that a stop stops nothing.
	deaf bool
}

func newWebHost(t *testing.T) *webHost {
	t.Helper()
	root := t.TempDir()
	h := &webHost{health: []string{"starting", "healthy"}, gone: make(chan struct{}), lost: make(chan struct{})}
	h.said = webVisited + " pages=2 ms=40\n"
	h.release = func(hosttest.Call) error { return nil }
	h.starts = func(*heldWeb) {}
	h.Answer = h.answer
	put(t, filepath.Join(root, "release"), servedImage+"\n")
	h.runner = &WebRunner{
		Release: filepath.Join(root, "release"), SecretDir: filepath.Join(root, "web"), RootUID: os.Getuid(), WebUID: os.Getuid(),
		Docker: h.Docker,
		Notify: func(state string) error {
			h.mu.Lock()
			defer h.mu.Unlock()
			h.notes = append(h.notes, state)
			return nil
		},
		Hand: func(_ context.Context, dir string) error {
			h.mu.Lock()
			defer h.mu.Unlock()
			waits := slices.DeleteFunc(slices.Clone(h.webs), func(web *heldWeb) bool { return !web.running() || web.handoff != dir })
			if len(waits) != 1 || !waits[0].healthy {
				t.Errorf("HQ's port is sent through %s, where %d webs wait, not one that is healthy", dir, len(waits))
				return h.refuses
			}
			if h.refuses == nil {
				h.port = append(h.port, waits[0])
			}
			// Among the notes, READY=1 follows it.
			h.notes = append(h.notes, "serves")
			return h.refuses
		},
		Handoffs: WebHandoffs, Asks: Asks(t.TempDir()), Overlaps: filepath.Join(root, "overlaps"),
		Again: func(Handover) error { return errors.New("example refusal") },
		Key:   func() (ClientKey, error) { return ClientKey{}, nil },
		Lock:  filepath.Join(t.TempDir(), "web.lock"),
		Poll:  WebPoll, Await: time.Minute, Stop: StopBound, Migrate: ReleaseBound,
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

var (
	webName    = regexp.MustCompile(` --name (\S+) `)
	webHandoff = regexp.MustCompile(`source=([^,]+),target=` + WebSocketDir + `\b`)
	stacksCall = "docker exec " + hostcore.Container + ReleaseSuffix + " sh -c " + stacksScript
	serveCall  = "docker run --pull never -d --name " + hostcore.Container
)

// named is the web an argument names, by its id or its name.
func (h *webHost) named(argument string) *heldWeb {
	at := slices.IndexFunc(h.webs, func(web *heldWeb) bool { return web.id == argument || web.name == argument })
	if at < 0 {
		return nil
	}
	return h.webs[at]
}

// held is what the daemon says to c, or what c does until it ends.
func (h *webHost) held(c hosttest.Call) (out string, runs func(hosttest.Call) error, err error) {
	h.mu.Lock()
	defer h.mu.Unlock()
	if h.down > 0 {
		h.down--
		return "", nil, c.Fails("")
	}
	words := strings.Fields(c.Line)
	last := h.named(words[len(words)-1])
	switch {
	case c.Is("docker run ") && strings.HasSuffix(c.Line, " release"):
		return "", h.release, nil
	case c.Is("docker run "):
		web := &heldWeb{
			id: fmt.Sprintf("web%d", len(h.webs)+1), name: webName.FindStringSubmatch(c.Line)[1], image: words[len(words)-1],
			handoff: webHandoff.FindStringSubmatch(c.Line)[1], health: h.health, stopped: make(chan struct{}),
		}
		if h.named(web.name) != nil {
			return "", nil, c.Fails("the name is in use")
		}
		h.webs = append(h.webs, web)
		h.starts(web)
		return web.id + "\n", nil, nil
	case c.Is("docker logs "):
		if last == nil {
			return "", nil, c.Fails("no such container")
		}
		lost, said := h.lost, h.said
		return "", func(hosttest.Call) error {
			_ = c.Says(said)
			select {
			case <-last.stopped:
			case <-c.Ctx.Done():
			case <-lost:
				return c.Fails("")
			}
			return nil
		}, nil
	case c.Is("docker container ls "):
		for _, web := range h.webs {
			if strings.Contains(c.Line, "id="+web.id+" ") && web.running() {
				return "running Up 2 seconds\n", nil, nil
			} else if strings.Contains(c.Line, "id="+web.id+" ") {
				return "exited Exited (3) 2 seconds ago\n", nil, nil
			}
		}
	case c.Is("docker inspect ") && strings.Contains(c.Line, ".Config.Image"):
		if last == nil {
			return "", nil, c.Fails("no such container")
		}
		return fmt.Sprintf("running %s %s %s\n", last.id, last.image, last.handoff), nil, nil
	case c.Is("docker inspect "):
		health := last.health[0]
		last.health = last.health[min(1, len(last.health)-1):]
		if health == "" {
			return "", nil, c.Fails("")
		}
		last.healthy = last.healthy || health == "healthy"
		return health + "\n", nil, nil
	case c.Is("docker exec ") && strings.Contains(c.Line, " hq-controller ready unix:"+ProbeSocket+" "):
		if !h.ready {
			return "", nil, c.Fails("not ready")
		}
		h.named(words[2]).healthy = true
	case c.Is("docker rename "):
		if last != nil {
			return "", nil, c.Fails("the name is in use")
		}
		h.named(words[2]).name = words[3]
	case c.Is("docker rm ") && strings.HasSuffix(c.Line, hostcore.Container+ReleaseSuffix):
		if h.called(stacksCall) == 1 {
			close(h.gone)
		}
	case c.Is("docker stop "), c.Is("docker rm "):
		for _, word := range words[2:] {
			web := h.named(word)
			if web == nil || h.deaf || web.deaf {
				continue
			}
			if web.running() {
				close(web.stopped)
			}
			if words[1] == "rm" {
				h.webs = slices.DeleteFunc(h.webs, func(held *heldWeb) bool { return held == web })
			}
		}
	}
	return "", nil, nil
}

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

// left is the webs still held, by name, for a runner that ended.
func (h *webHost) left() (names []string) {
	h.mu.Lock()
	defer h.mu.Unlock()
	for _, web := range h.webs {
		names = append(names, web.name)
	}
	return names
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
	if left := h.left(); len(left) > 0 {
		t.Errorf("a stop left %q", left)
	}
}

// A start removes a container left behind, migrates, then serves, and is
// ready at the first healthy read, from which every read, HealthEvery apart, pings the watchdog.
func TestHQIsReadyOnlyWhenHealthyAndStopsCleanly(t *testing.T) {
	synctest.Test(t, func(t *testing.T) {
		h := newWebHost(t)
		for _, name := range webNames {
			h.webs = append(h.webs, &heldWeb{id: "left-" + name, name: name, stopped: make(chan struct{})})
		}
		h.during(t, WebPoll*3/2, func() {
			if h.told("READY=1") != 0 || h.told("WATCHDOG=1") != 0 {
				t.Errorf("ready before HQ was healthy: %q", h.notes)
			}
			time.Sleep(4*WebPoll + 2*HealthEvery)
			synctest.Wait()
			if h.told("serves") != 1 || h.told("READY=1") != 1 || h.told("WATCHDOG=1") != 3 ||
				slices.Index(h.notes, "serves") > slices.IndexFunc(h.notes, func(note string) bool { return strings.HasPrefix(note, "READY=1") }) {
				t.Errorf("not handed its port and then ready, once, and pinged on each read after: %q", h.notes)
			}
			if held := h.left(); !slices.Equal(held, []string{hostcore.Container}) {
				t.Errorf("a stale container stands beside HQ: %q", held)
			}
		})
		calls := h.Lines()
		migrated := slices.IndexFunc(calls, func(call string) bool { return strings.HasSuffix(call, " release") })
		served := slices.IndexFunc(calls, func(call string) bool { return strings.HasPrefix(call, serveCall) })
		if migrated < 0 || served < migrated || !strings.Contains(calls[migrated], "SEVERINO_SCHEMA_SNAPSHOT") {
			t.Errorf("the web did not start after a release phase that keeps the database:\n%s", strings.Join(calls, "\n"))
		}
	})
}

// A web is handed its port as soon as it says it serves and answers its health
// check, with no wait for a poll or for Docker's own check; one that says so
// and does not answer is waited for as one that says nothing is.
func TestAWebIsHandedThePortAsSoonAsItServes(t *testing.T) {
	for _, ready := range []bool{true, false} {
		t.Run(fmt.Sprintf("answers %t", ready), func(t *testing.T) {
			synctest.Test(t, func(t *testing.T) {
				h := newWebHost(t)
				h.said, h.ready = webServes+"\n", ready
				h.during(t, time.Millisecond, func() {
					if (h.told("READY=1") == 1) != ready {
						t.Errorf("ready is not %t as it serves: %q", ready, h.notes)
					}
					time.Sleep(3 * WebPoll)
					synctest.Wait()
					if h.told("READY=1") != 1 {
						t.Errorf("never ready: %q", h.notes)
					}
				})
			})
		})
	}
}

// What the supervisor waits for is what the web says.
func TestTheWebSaysWhatIsWaitedFor(t *testing.T) {
	for file, words := range map[string]string{"hq/config/serve.py": webServes, "hq/platform/core/page_costs.py": webVisited} {
		source, err := os.ReadFile(filepath.Join("..", "..", file))
		if err != nil {
			t.Fatal(err)
		}
		if !strings.Contains(string(source), `host.info("`+words) {
			t.Errorf("%s never says %q to the host", file, words)
		}
	}
}

// dies stops a web as it starts.
func dies(web *heldWeb) { close(web.stopped) }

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
		{"its host's configuration does not read", "example refusal", func(h *webHost) {
			h.runner.Key = func() (ClientKey, error) { return ClientKey{}, errors.New("example refusal") }
		}, false, false},
		{"it fails to migrate", "did not migrate: failed", func(h *webHost) { h.release = func(c hosttest.Call) error { return c.Fails("") } }, false, false},
		{"it is still migrating at its bound", "did not migrate: timeout", func(h *webHost) { h.release = func(c hosttest.Call) error { <-h.gone; return c.Fails("") } }, false, false},
		{"it never becomes healthy", "did not become healthy", func(h *webHost) { h.health = []string{"starting", "unhealthy"} }, true, false},
		{"it does not serve on its port", "example refusal", func(h *webHost) { h.refuses = errors.New("example refusal") }, true, false},
		{"it turns unhealthy", "turned unhealthy", func(h *webHost) { h.health = []string{"healthy", "unhealthy"} }, true, true},
		{"it dies", "Exited (3)", func(h *webHost) { h.starts = dies }, true, false},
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
				if len(h.left()) > 0 || (h.called(serveCall) == 1) != tc.serves || (h.told("READY=1") == 1) != tc.ready {
					t.Errorf("left %q, told %q:\n%s", h.left(), h.notes, strings.Join(h.Lines(), "\n"))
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
		h.deaf = true
		ctx, stop := context.WithTimeout(t.Context(), 3*WebPoll)
		defer stop()
		began := time.Now()

		err := h.runner.Run(ctx)

		if err == nil || !strings.Contains(err.Error(), "still running") || time.Since(began) != 3*WebPoll+StopBound {
			t.Errorf("a container that outlived its stop ended %v after %s", err, time.Since(began))
		}
	})
}

// A dockerd restart under live-restore ends the container's clients and leaves
// the container running: HQ keeps that container, stays up through the
// restart, and pings again once Docker answers.
func TestHQKeepsItsContainerAcrossADockerRestart(t *testing.T) {
	synctest.Test(t, func(t *testing.T) {
		h := newWebHost(t)
		h.during(t, 5*WebPoll, func() {
			h.mu.Lock()
			h.down = 3
			close(h.lost)
			h.lost = make(chan struct{})
			h.mu.Unlock()
			before := h.told("WATCHDOG=1")
			time.Sleep(3 * HealthEvery)
			synctest.Wait()
			if h.told("WATCHDOG=1") < before+2 || h.called(serveCall) != 1 || h.called("docker logs --follow --since ") != 1 {
				t.Errorf("HQ was not kept, followed again and pinged for across a Docker restart: %q\n%s", h.notes, strings.Join(h.Lines(), "\n"))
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
		if h.told("READY=1") != 1 || h.told("WATCHDOG=1") != 0 {
			t.Errorf("told %q", h.notes)
		}
	})
}
