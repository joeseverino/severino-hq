package host

import (
	"context"
	"errors"
	"os"
	"os/exec"
	"path/filepath"
	"slices"
	"strconv"
	"strings"
	"testing"
	"testing/synctest"
	"time"

	"github.com/joeseverino/severino-hq/controller/host/hosttest"
	"github.com/joeseverino/severino-hq/controller/internal/hostcore"
)

const newImage = "ghcr.io/example/hq@sha256:1123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef"

// takesOver has HQ serving, and its supervisor started again to hand over from
// it, with what change makes of the host. It returns the web that served.
func (h *webHost) takesOver(t *testing.T) *heldWeb {
	t.Helper()
	old := &heldWeb{id: "old", name: hostcore.Container, image: servedImage, handoff: WebHandoffs[0], health: []string{"healthy"}, stopped: make(chan struct{}), healthy: true}
	h.webs, h.port = []*heldWeb{old}, []*heldWeb{old}
	h.runner.HandOver = &Handover{Nonce: "ask", Web: old.id, Since: time.Now()}
	return old
}

// A handover has a web of the release recorded now serve, under HQ's name and
// through the directory the other does not mount, before the one that served
// is asked to stop, and the one that took over is watched from then on.
func TestAHandoverStopsTheOldWebOnlyOnceTheNewOneServes(t *testing.T) {
	for name, tc := range map[string]struct {
		image    string
		migrates int
	}{
		"a new environment": {servedImage, 0},
		"a new release":     {newImage, 1},
	} {
		t.Run(name, func(t *testing.T) {
			synctest.Test(t, func(t *testing.T) {
				h := newWebHost(t)
				old := h.takesOver(t)
				put(t, h.runner.Release, tc.image)
				put(t, h.runner.Overlaps, tc.image)
				h.during(t, WebPoll*3/2, func() {
					if !old.running() || h.runner.Asks.answer("ask") != "" {
						t.Error("the web that serves was stopped, or the ask answered, before another took over")
					}
					time.Sleep(4 * WebPoll)
					synctest.Wait()
					if held := h.left(); !slices.Equal(held, []string{hostcore.Container}) || h.webs[0].image != tc.image ||
						h.webs[0].handoff == old.handoff || h.port[len(h.port)-1] != h.webs[0] {
						t.Errorf("HQ is not served by one web of the release, through a directory of its own: %+v", h.webs)
					}
					if said := h.runner.Asks.answer("ask"); said != handedOver {
						t.Errorf("the ask was answered %q", said)
					}
					if h.told("READY=1") != 0 || h.told("WATCHDOG=1") < 2 {
						t.Errorf("the watchdog was not told of HQ through it: %q", h.notes)
					}
				})
				calls := h.Lines()
				if h.called("docker run --pull never --rm") != tc.migrates || slices.ContainsFunc(calls, func(call string) bool { return strings.Contains(call, "SEVERINO_SCHEMA_SNAPSHOT") }) {
					t.Errorf("a release phase ran where none was due, or kept a database the serving web writes to:\n%s", strings.Join(calls, "\n"))
				}
			})
		})
	}
}

// Once the port is handed on, neither the handover's bound nor a web that is
// slow to stop undoes it or says it did not happen.
func TestAHandoverThatHasHappenedStands(t *testing.T) {
	for name, change := range map[string]func(h *webHost, old *heldWeb){
		"past its bound": func(h *webHost, _ *heldWeb) {
			hand := h.runner.Hand
			h.runner.Hand = func(ctx context.Context, dir string) error {
				time.Sleep(HandoverBound)
				return hand(ctx, dir)
			}
		},
		"with the old web slow to stop": func(_ *webHost, old *heldWeb) { old.deaf = true },
	} {
		t.Run(name, func(t *testing.T) {
			synctest.Test(t, func(t *testing.T) {
				h := newWebHost(t)
				old := h.takesOver(t)
				change(h, old)
				h.during(t, HandoverBound+time.Minute, func() {
					h.mu.Lock()
					serves := h.named(hostcore.Container)
					h.mu.Unlock()
					if said := h.runner.Asks.answer("ask"); said != handedOver || serves == nil || serves == old || !serves.running() {
						t.Errorf("answered %q, and HQ is %+v", said, serves)
					}
					old.deaf = false
					_ = h.runner.Docker(t.Context(), removal(old.id)...).Run()
				})
			})
		})
	}
}

// Whatever fails before the port is handed on leaves the web that serves as it
// was, under its name, and says why to the one that asked.
func TestAHandoverThatFailsLeavesTheOldWebServing(t *testing.T) {
	for _, tc := range []struct {
		name, says string
		change     func(h *webHost)
	}{
		{"no deploy found it may overlap", "restart " + hostcore.WebUnit, func(h *webHost) { _ = os.WriteFile(h.runner.Overlaps, []byte(servedImage), 0o600) }},
		{"its release is a tag", "digest", func(h *webHost) { _ = os.WriteFile(h.runner.Release, []byte("ghcr.io/example/hq:latest"), 0o600) }},
		{"no environment", ErrNotRendered.Error(), (*webHost).unrender},
		{"it fails to migrate", "did not migrate: failed", func(h *webHost) { h.release = func(c hosttest.Call) error { return c.Fails("") } }},
		{"it never becomes healthy", "did not become healthy", func(h *webHost) { h.health = []string{"starting", "unhealthy"} }},
		{"it is healthy at no bound", HandoverBound.String(), func(h *webHost) { h.health = []string{"starting"} }},
		{"it dies", "Exited (3)", func(h *webHost) { h.starts = dies }},
		{"it does not serve on the port", "example refusal", func(h *webHost) { h.refuses = errors.New("example refusal") }},
	} {
		t.Run(tc.name, func(t *testing.T) {
			synctest.Test(t, func(t *testing.T) {
				h := newWebHost(t)
				old := h.takesOver(t)
				put(t, h.runner.Release, newImage)
				put(t, h.runner.Overlaps, newImage)
				tc.change(h)
				h.during(t, HandoverBound+time.Minute, func() {
					if held := h.left(); !old.running() || !slices.Equal(held, []string{hostcore.Container}) || h.told("STOPPING=1") != 0 {
						t.Errorf("the web that served does not serve alone: %q", held)
					}
					if said := h.runner.Asks.answer("ask"); !strings.Contains(said, tc.says) {
						t.Errorf("the ask was answered %q, not %q", said, tc.says)
					}
				})
			})
		})
	}
}

// A stop during a handover ends both webs, within the one bound the service
// manager gives a stop.
func TestAStopDuringAHandoverLeavesNoWeb(t *testing.T) {
	synctest.Test(t, func(t *testing.T) {
		h := newWebHost(t)
		h.takesOver(t)
		h.down = 1
		h.during(t, WebPoll/2, nil)
	})
	synctest.Test(t, func(t *testing.T) {
		h := newWebHost(t)
		h.takesOver(t)
		h.health = []string{"starting"}
		h.during(t, 5*WebPoll, func() {
			if len(h.left()) != 2 {
				t.Fatalf("no handover is under way: %q", h.left())
			}
		})
	})
}

// A supervisor that serves is started again for an ask, and only for one that
// waits; where it cannot be, it goes on and answers so.
func TestASupervisorStartsAgainOnlyForAnAskThatWaits(t *testing.T) {
	synctest.Test(t, func(t *testing.T) {
		h := newWebHost(t)
		var started []string
		h.runner.Again = func(handover Handover) error {
			started = append(started, handover.Nonce)
			if back, err := HandoverOf(handover.String()); err != nil || back.Nonce != handover.Nonce || back.Web != handover.Web || !back.Since.Equal(handover.Since) {
				t.Errorf("the handover %q reads back as %+v (%v)", handover, back, err)
			}
			return errors.New("example refusal")
		}
		h.during(t, 5*WebPoll, func() {
			for _, nonce := range []string{"one", "two"} {
				put(t, h.runner.Asks.asked(), nonce)
				time.Sleep(3 * WebPoll)
				synctest.Wait()
			}
			if !slices.Equal(started, []string{"one", "two"}) || !strings.Contains(h.runner.Asks.answer("two"), "example refusal") {
				t.Errorf("started again for %q, answered %q", started, h.runner.Asks.answer("two"))
			}
			if len(h.left()) != 1 || h.called(serveCall) != 1 {
				t.Errorf("HQ did not go on: %q", h.left())
			}
		})
	})
}

// supervising is a process that takes asks in the directory it returns, and
// does what on each.
func supervising(t *testing.T, what string) (Asks, int) {
	t.Helper()
	asks := Asks(t.TempDir())
	program := exec.CommandContext(t.Context(), "/bin/sh", "-c", `: > ready; while :; do sleep 0.02; if [ -e asked ]; then nonce=$(cat asked); rm asked; `+what+`; fi; done`)
	program.Dir = string(asks)
	if err := program.Start(); err != nil {
		t.Fatal(err)
	}
	// Reaped as it ends, as systemd reaps the unit's.
	go func() { _ = program.Wait() }()
	t.Cleanup(func() { _ = program.Process.Kill() })
	for {
		if _, err := os.Stat(filepath.Join(string(asks), "ready")); err == nil {
			break
		}
		time.Sleep(time.Millisecond)
	}
	put(t, asks.supervisor(), strconv.Itoa(program.Process.Pid))
	return asks, program.Process.Pid
}

// An ask is answered by its own answer alone, and ends when the supervisor
// does.
func TestAnAskIsAnsweredByItsOwnAnswerAlone(t *testing.T) {
	for name, tc := range map[string]struct{ what, says string }{
		"handed over":              {`printf '%s handed over' "$nonce" > answered`, ""},
		"kept":                     {`printf '%s example refusal' "$nonce" > answered`, "example refusal"},
		"answered for another ask": {`printf 'another handed over' > answered; sleep 0.1; printf '%s example refusal' "$nonce" > answered`, "example refusal"},
		"its supervisor ends":      {`exit 1`, "ended before it answered"},
	} {
		t.Run(name, func(t *testing.T) {
			asks, pid := supervising(t, tc.what)
			// What an earlier ask left.
			put(t, asks.answered(), "earlier handed over")
			err := asks.Ask(t.Context(), pid, 5*time.Millisecond)
			if (err == nil) != (tc.says == "") || err != nil && !strings.Contains(err.Error(), tc.says) {
				t.Errorf("answered %v, not %q", err, tc.says)
			}
		})
	}
}

// Nothing but a supervisor that says it takes asks is asked.
func TestOnlyASupervisorThatTakesAsksIsAsked(t *testing.T) {
	for name, change := range map[string]func(asks Asks){
		"one that says nothing": func(asks Asks) { os.Remove(asks.supervisor()) },
		"another process":       func(asks Asks) { put(t, asks.supervisor(), "1") },
	} {
		t.Run(name, func(t *testing.T) {
			asks, pid := supervising(t, `printf '%s handed over' "$nonce" > answered`)
			change(asks)
			if err := asks.Ask(t.Context(), pid, 5*time.Millisecond); err == nil || !strings.Contains(err.Error(), "restart "+hostcore.WebUnit) {
				t.Errorf("asked: %v", err)
			}
		})
	}
}

// The web that serves goes on until the next one has ended its first visits,
// however they end, and no longer than VisitsBound: one that never ends them
// takes over all the same.
func TestAHandoverWaitsForTheNextWebsFirstVisits(t *testing.T) {
	for name, tc := range map[string]struct {
		said  string
		waits time.Duration
	}{
		"they ended":               {webVisited + " pages=2 ms=40", 0},
		"they failed":              {webVisited + "_failed", 0},
		"nobody to visit as":       {webVisited + "_no_operator", 0},
		"they outlast their bound": {"serving", VisitsBound},
	} {
		t.Run(name, func(t *testing.T) {
			synctest.Test(t, func(t *testing.T) {
				h := newWebHost(t)
				old := h.takesOver(t)
				h.said, h.health = tc.said+"\n", []string{"healthy"}
				h.during(t, WebPoll+tc.waits-time.Second, func() {
					if !old.running() || h.runner.Asks.answer("ask") != "" {
						t.Error("the web that serves was stopped before the next one's visits ended")
					}
					time.Sleep(2 * time.Second)
					synctest.Wait()
					if old.running() || h.runner.Asks.answer("ask") != handedOver {
						t.Errorf("not handed over: %q", h.runner.Asks.answer("ask"))
					}
				})
			})
		})
	}
}
