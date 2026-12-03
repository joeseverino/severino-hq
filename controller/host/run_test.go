package host

import (
	"context"
	"errors"
	"github.com/joeseverino/severino-hq/controller/internal/hostcore"
	"io"
	"log/slog"
	"os"
	"os/exec"
	"path/filepath"
	"slices"
	"strings"
	"sync"
	"syscall"
	"testing"
	"time"
)

type harness struct {
	runner *WebRunner
	log    []string
	notes  []string
	mu     sync.Mutex
	run    *exec.Cmd
	// migrating is the release phase's container.
	migrating *exec.Cmd
	// inspects counts the health reads, so a scenario can change HQ's
	// health after the first.
	inspects int
	// down is a daemon that does not answer, which comes back after
	// downReads reads; alive is HQ's container as Docker holds it, apart
	// from its client.
	down      bool
	downReads int
	alive     bool
	// detach ends the client attached again to the running container.
	detach context.CancelFunc
}

// docker is the CLI as the runner tests see it: each call recorded, and the
// container a shell that runs until it is sent SIGTERM.
func (h *harness) docker(scenario string) func(context.Context, ...string) *exec.Cmd {
	return func(ctx context.Context, args ...string) *exec.Cmd {
		h.mu.Lock()
		defer h.mu.Unlock()
		h.log = append(h.log, strings.Join(args, " "))
		if h.down {
			h.downReads++
			h.down = h.downReads < 3
			return exec.CommandContext(ctx, "/bin/sh", "-c", "exit 1")
		}
		switch args[0] {
		case "container":
			if h.alive {
				return exec.CommandContext(ctx, "/bin/sh", "-c", "echo "+hostcore.Container+" running")
			}
		case "attach":
			// Ended by the stop through its context, since its process is
			// still being started while the stop runs.
			attached, detach := context.WithCancel(ctx)
			h.detach = detach
			return exec.CommandContext(attached, "/bin/sh", "-c", "exec sleep 10")
		case "inspect":
			h.inspects++
			later := h.inspects > 1
			health := "starting"
			switch {
			case scenario == "healthy", scenario == "unhealthy":
				health = scenario
			case scenario == "stubborn", scenario == "restarted":
				health = "healthy"
			case scenario == "sickens":
				health = "healthy"
				if later {
					health = "unhealthy"
				}
			case scenario == "unreadable" && later:
				return exec.CommandContext(ctx, "/bin/sh", "-c", "exit 1")
			case scenario == "unreadable":
				health = "healthy"
			}
			return exec.CommandContext(ctx, "/bin/sh", "-c", "echo "+health)
		case "run":
			if args[len(args)-1] == "release" {
				script := "exit 0"
				switch scenario {
				case "unmigrated":
					script = "exit 1"
				case "stalled":
					script = "exec sleep 10"
				}
				h.migrating = exec.CommandContext(ctx, "/bin/sh", "-c", script)
				return h.migrating
			}
			script := `trap 'kill $!; exit 0' TERM; sleep 10 & wait`
			switch scenario {
			case "restarted":
				// Its client ends as docker run's does on losing the daemon.
				script = `trap 'kill $!; exit 0' TERM; trap 'kill $!; exit 125' HUP; sleep 10 & wait`
				h.alive = true
			case "crash":
				script = "exit 3"
			case "stubborn":
				// Deaf to the stop, as a container docker cannot end is.
				script = `trap '' TERM; exec sleep 30`
			}
			h.run = exec.CommandContext(ctx, "/bin/sh", "-c", script)
			return h.run
		case "rm":
			if h.migrating != nil && h.migrating.Process != nil && slices.Contains(args, hostcore.Container+ReleaseSuffix) {
				_ = h.migrating.Process.Kill()
			}
		case "stop":
			if h.detach != nil {
				h.alive = false
				h.detach()
			} else if h.run != nil && h.run.Process != nil {
				h.alive = false
				_ = h.run.Process.Signal(syscall.SIGTERM)
			}
		}
		return exec.CommandContext(ctx, "/bin/sh", "-c", "exit 0")
	}
}

func newHarness(t *testing.T, scenario string) *harness {
	t.Helper()
	root := t.TempDir()
	h := &harness{}
	release := filepath.Join(root, "release")
	if err := os.WriteFile(release, []byte("ghcr.io/example/hq@"+digest+"\n"), 0o644); err != nil {
		t.Fatal(err)
	}
	secrets := filepath.Join(root, "web")
	if err := os.Mkdir(secrets, 0o700); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(secrets, hostcore.AppEnvName), []byte("A=1\n"), 0o400); err != nil {
		t.Fatal(err)
	}

	h.runner = &WebRunner{
		Release: release, SecretDir: secrets, RootUID: os.Getuid(), WebUID: os.Getuid(),
		Docker: h.docker(scenario),
		Notify: func(state string) error {
			h.mu.Lock()
			defer h.mu.Unlock()
			h.notes = append(h.notes, state)
			return nil
		},
		Poll: 20 * time.Millisecond, Await: 200 * time.Millisecond, Stop: 5 * time.Second, Migrate: time.Minute,
		Stdout: io.Discard, Stderr: io.Discard,
		Log: slog.New(slog.NewTextHandler(io.Discard, nil)),
	}
	return h
}

func (h *harness) calls() string {
	h.mu.Lock()
	defer h.mu.Unlock()
	if len(h.log) == 0 {
		return ""
	}
	return strings.Join(h.log, "\n") + "\n"
}

// pings is how many watchdog keep-alives were sent, and how many of them
// came before READY=1.
func (h *harness) pings() (all, early int) {
	h.mu.Lock()
	defer h.mu.Unlock()
	ready := false
	for _, note := range h.notes {
		ready = ready || strings.HasPrefix(note, "READY=1")
		if note == "WATCHDOG=1" {
			all++
			if !ready {
				early++
			}
		}
	}
	return all, early
}

func (h *harness) healthReads() int {
	h.mu.Lock()
	defer h.mu.Unlock()
	return h.inspects
}

func (h *harness) ready() bool {
	h.mu.Lock()
	defer h.mu.Unlock()
	for _, note := range h.notes {
		if strings.HasPrefix(note, "READY=1") {
			return true
		}
	}
	return false
}

func TestHQIsReadyOnlyWhenHealthyAndStopsCleanly(t *testing.T) {
	h := newHarness(t, "healthy")
	ctx, cancel := context.WithCancel(context.Background())
	done := make(chan error, 1)
	go func() { done <- h.runner.Run(ctx) }()

	deadline := time.Now().Add(5 * time.Second)
	for !h.ready() && time.Now().Before(deadline) {
		time.Sleep(10 * time.Millisecond)
	}
	if !h.ready() {
		t.Fatal("never ready on a healthy container")
	}
	cancel()
	if err := <-done; err != nil {
		t.Fatalf("a requested stop is not a failure: %v", err)
	}
	calls := h.calls()
	if !strings.HasPrefix(calls, strings.Join(stopping, " ")+"\nrm --force --volumes "+hostcore.Container+"\n") {
		t.Errorf("a stale container is not stopped and removed first:\n%s", calls)
	}
	if strings.Count(calls, strings.Join(stopping, " ")) != 2 {
		t.Errorf("HQ was not asked to stop:\n%s", calls)
	}
}

// A container that outlives its stop fails the run within the runner's bound,
// so the unit's stop ends there rather than at systemd's kill.
func TestAContainerThatOutlivesItsStopFailsTheRunWithinTheBound(t *testing.T) {
	h := newHarness(t, "stubborn")
	h.runner.Stop = 100 * time.Millisecond
	t.Cleanup(func() {
		if h.run != nil && h.run.Process != nil {
			_ = h.run.Process.Kill()
		}
	})
	ctx, cancel := context.WithCancel(context.Background())
	done := make(chan error, 1)
	go func() { done <- h.runner.Run(ctx) }()

	deadline := time.Now().Add(5 * time.Second)
	for !h.ready() && time.Now().Before(deadline) {
		time.Sleep(10 * time.Millisecond)
	}
	if !h.ready() {
		t.Fatal("never ready on a healthy container")
	}
	cancel()
	select {
	case err := <-done:
		if err == nil || !strings.Contains(err.Error(), "still running") {
			t.Fatalf("a container that outlived its stop was a clean stop: %v", err)
		}
	case <-time.After(10 * time.Second):
		t.Fatal("the stop waited on a container that would not exit")
	}
}

// A dockerd restart under live-restore ends the container's client and leaves
// the container running: HQ keeps that container, stays up through the
// restart, and pings again once Docker answers.
func TestHQKeepsItsContainerAcrossADockerRestart(t *testing.T) {
	h := newHarness(t, "restarted")
	ctx, cancel := context.WithCancel(context.Background())
	done := make(chan error, 1)
	go func() { done <- h.runner.Run(ctx) }()
	for deadline := time.Now().Add(5 * time.Second); !h.ready() && time.Now().Before(deadline); {
		time.Sleep(10 * time.Millisecond)
	}
	if !h.ready() {
		t.Fatal("never ready on a healthy container")
	}

	h.mu.Lock()
	h.down = true
	_ = h.run.Process.Signal(syscall.SIGHUP)
	h.mu.Unlock()
	before, _ := h.pings()
	attached := "attach --no-stdin --sig-proxy=false " + hostcore.Container + "\n"
	for deadline := time.Now().Add(5 * time.Second); time.Now().Before(deadline); {
		if all, _ := h.pings(); all >= before+3 && strings.Contains(h.calls(), attached) {
			break
		}
		select {
		case err := <-done:
			t.Fatalf("a Docker restart ended HQ: %v", err)
		case <-time.After(10 * time.Millisecond):
		}
	}
	if all, _ := h.pings(); all < before+3 {
		t.Fatal("the watchdog was not pinged again once Docker answered")
	}
	if strings.Count(h.calls(), strings.Join(stopping, " ")) != 1 {
		t.Errorf("HQ was stopped across a Docker restart:\n%s", h.calls())
	}
	if !strings.Contains(h.calls(), attached) {
		t.Errorf("the running container's output was not attached again:\n%s", h.calls())
	}

	cancel()
	if err := <-done; err != nil {
		t.Fatalf("a requested stop of the kept container is not a failure: %v", err)
	}
}

func TestAStartingContainerIsNotReady(t *testing.T) {
	h := newHarness(t, "starting")
	ctx, cancel := context.WithTimeout(context.Background(), 300*time.Millisecond)
	defer cancel()

	if err := h.runner.Run(ctx); err != nil {
		t.Fatalf("stop: %v", err)
	}
	if h.ready() {
		t.Error("ready before HQ was healthy")
	}
}

func TestAContainerThatDiesFailsTheUnit(t *testing.T) {
	h := newHarness(t, "crash")

	err := h.runner.Run(context.Background())

	if err == nil || !strings.Contains(err.Error(), "stopped on its own") {
		t.Fatalf("a crash was not a failure: %v", err)
	}
}

// Every start migrates in a release phase of its own before the web starts,
// and a release phase that fails, or is still running at its bound, fails the
// start with no web started; a stalled one prints its stacks first.
func TestAStartMigratesBeforeTheWebAndAFailedMigrationStartsNone(t *testing.T) {
	for _, tc := range []struct {
		scenario, says string
	}{
		{"unmigrated", "failed"},
		{"stalled", "timeout"},
	} {
		t.Run(tc.scenario, func(t *testing.T) {
			h := newHarness(t, tc.scenario)
			h.runner.Migrate = 50 * time.Millisecond

			err := h.runner.Run(context.Background())

			if err == nil || !strings.Contains(err.Error(), tc.says) {
				t.Fatalf("a release phase that %s started HQ: %v", tc.scenario, err)
			}
			calls := h.calls()
			if strings.Contains(calls, "run --rm --name "+hostcore.Container+" ") {
				t.Errorf("a web started on a database its release phase did not migrate:\n%s", calls)
			}
			stacks := "exec " + hostcore.Container + ReleaseSuffix + " sh -c " + stacksScript
			if signaled := strings.Contains(calls, stacks); signaled != (tc.scenario == "stalled") {
				t.Errorf("the stacks were asked for: %v, for a release phase that %s:\n%s", signaled, tc.scenario, calls)
			}
		})
	}

	h := newHarness(t, "healthy")
	ctx, cancel := context.WithCancel(context.Background())
	done := make(chan error, 1)
	go func() { done <- h.runner.Run(ctx) }()
	for deadline := time.Now().Add(5 * time.Second); !h.ready() && time.Now().Before(deadline); {
		time.Sleep(10 * time.Millisecond)
	}
	cancel()
	if err := <-done; err != nil {
		t.Fatalf("a requested stop is not a failure: %v", err)
	}
	calls := h.calls()
	migrated, served := strings.Index(calls, "run --rm --name "+hostcore.Container+ReleaseSuffix+" "), strings.Index(calls, "run --rm --name "+hostcore.Container+" ")
	if migrated < 0 || served < migrated {
		t.Errorf("the web did not start after its release phase:\n%s", calls)
	}
}

func TestNoEnvironmentNoContainer(t *testing.T) {
	h := newHarness(t, "healthy")
	os.Remove(filepath.Join(h.runner.SecretDir, hostcore.AppEnvName))

	err := h.runner.Run(context.Background())

	if !errors.Is(err, ErrNotRendered) {
		t.Fatalf("got %v", err)
	}
	if strings.Contains(h.calls(), "run ") {
		t.Errorf("a container was started without its environment:\n%s", h.calls())
	}
}

func TestTheEnvironmentIsWaitedFor(t *testing.T) {
	h := newHarness(t, "healthy")
	file := filepath.Join(h.runner.SecretDir, hostcore.AppEnvName)
	os.Remove(file)
	h.runner.Await = 5 * time.Second
	go func() {
		time.Sleep(100 * time.Millisecond)
		if err := os.WriteFile(file, []byte("A=1\n"), 0o400); err != nil {
			t.Error(err)
		}
	}()
	ctx, cancel := context.WithCancel(context.Background())
	done := make(chan error, 1)
	go func() { done <- h.runner.Run(ctx) }()

	deadline := time.Now().Add(5 * time.Second)
	for !h.ready() && time.Now().Before(deadline) {
		time.Sleep(10 * time.Millisecond)
	}
	cancel()
	if err := <-done; err != nil {
		t.Fatalf("a cancelled run is a clean stop, got %v", err)
	}
	if !h.ready() {
		t.Fatal("HQ did not start once the environment was rendered")
	}
}

func TestNoReleaseNoContainer(t *testing.T) {
	h := newHarness(t, "healthy")
	if err := os.WriteFile(h.runner.Release, []byte("ghcr.io/example/hq:latest\n"), 0o644); err != nil {
		t.Fatal(err)
	}

	if err := h.runner.Run(context.Background()); err == nil {
		t.Fatal("a tag-only release was run")
	}
	if h.calls() != "" {
		t.Errorf("docker was called:\n%s", h.calls())
	}
}

func TestAStopWhileWaitingIsNotAFailure(t *testing.T) {
	h := newHarness(t, "healthy")
	os.Remove(filepath.Join(h.runner.SecretDir, hostcore.AppEnvName))
	h.runner.Await = time.Minute
	ctx, cancel := context.WithTimeout(context.Background(), 100*time.Millisecond)
	defer cancel()

	if err := h.runner.Run(ctx); err != nil {
		t.Fatalf("a stop while waiting failed the unit: %v", err)
	}
}

func TestAnUnhealthyContainerFailsTheStart(t *testing.T) {
	h := newHarness(t, "unhealthy")

	err := h.runner.Run(context.Background())

	if err == nil || !strings.Contains(err.Error(), "did not become healthy") {
		t.Fatalf("got %v", err)
	}
	if h.ready() {
		t.Error("an unhealthy container was reported ready")
	}
	if !strings.Contains(h.calls(), strings.Join(stopping, " ")) {
		t.Errorf("the unhealthy container was not stopped:\n%s", h.calls())
	}
}

func TestAHealthyHQPingsTheWatchdogOnEachPoll(t *testing.T) {
	h := newHarness(t, "healthy")
	ctx, cancel := context.WithCancel(context.Background())
	done := make(chan error, 1)
	go func() { done <- h.runner.Run(ctx) }()

	deadline := time.Now().Add(5 * time.Second)
	for all, _ := h.pings(); all < 3 && time.Now().Before(deadline); all, _ = h.pings() {
		time.Sleep(10 * time.Millisecond)
	}
	cancel()
	if err := <-done; err != nil {
		t.Fatalf("a requested stop is not a failure: %v", err)
	}
	all, early := h.pings()
	if all < 3 {
		t.Fatalf("a healthy HQ sent %d watchdog pings; it pings on every poll", all)
	}
	if early != 0 {
		t.Errorf("%d watchdog pings came before HQ was ready", early)
	}
}

func TestHQTurningUnhealthyStopsItAndFailsTheUnit(t *testing.T) {
	h := newHarness(t, "sickens")
	done := make(chan error, 1)
	go func() { done <- h.runner.Run(context.Background()) }()

	var err error
	select {
	case err = <-done:
	case <-time.After(5 * time.Second):
		// Stop the run that never ended, so the test leaves nothing behind.
		_ = h.runner.Docker(context.Background(), "stop").Run()
		t.Fatal("HQ turned unhealthy after it was ready and the unit kept running")
	}
	if err == nil {
		t.Fatal("HQ turning unhealthy did not fail the unit, so systemd would not restart it")
	}
	if !h.ready() {
		t.Fatal("HQ was never ready, so this is the start path, not a later failure")
	}
	calls := slices.DeleteFunc(strings.Split(strings.TrimSpace(h.calls()), "\n"), func(call string) bool {
		return strings.HasPrefix(call, "container ls ")
	})
	if last := calls[len(calls)-1]; last != strings.Join(stopping, " ") {
		t.Errorf("the unhealthy container was not stopped before the unit failed:\n%s", h.calls())
	}
}

func TestAnUnreadableHealthSendsNoPing(t *testing.T) {
	h := newHarness(t, "unreadable")
	ctx, cancel := context.WithCancel(context.Background())
	done := make(chan error, 1)
	go func() { done <- h.runner.Run(ctx) }()

	deadline := time.Now().Add(5 * time.Second)
	for h.healthReads() < 4 && time.Now().Before(deadline) {
		time.Sleep(10 * time.Millisecond)
	}
	cancel()
	if err := <-done; err != nil {
		t.Fatalf("a requested stop is not a failure: %v", err)
	}
	if h.healthReads() < 4 {
		t.Fatal("the health stopped being read once it could not be")
	}
	if !h.ready() {
		t.Fatal("HQ was never ready")
	}
	if all, _ := h.pings(); all != 0 {
		t.Errorf("%d watchdog pings were sent while the health could not be read", all)
	}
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
