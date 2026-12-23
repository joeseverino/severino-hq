package main

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net"
	"net/http"
	"net/http/httptest"
	"net/url"
	"os"
	"os/exec"
	"path/filepath"
	"slices"
	"strings"
	"sync"
	"testing"

	"github.com/joeseverino/severino-hq/controller/runtime"
)

// call is one request the stub bridge received.
type call struct {
	Action  string
	Query   url.Values
	Payload []byte
}

// stubBridge plays HQ's bridge: a real HTTP server on a real Unix socket that
// records each call and answers each action from a canned, contract-valid
// response, or refuses every one in the words refusal holds.
type stubBridge struct {
	Socket  string
	refusal string
	mu      sync.Mutex
	calls   []call
}

func (s *stubBridge) ServeHTTP(w http.ResponseWriter, r *http.Request) {
	action := strings.TrimPrefix(r.URL.Path, "/")
	payload, _ := io.ReadAll(r.Body)
	s.mu.Lock()
	s.calls = append(s.calls, call{action, r.URL.Query(), payload})
	s.mu.Unlock()
	if s.refusal != "" {
		w.Header().Set("Content-Type", "application/problem+json")
		w.WriteHeader(http.StatusBadRequest)
		_ = json.NewEncoder(w).Encode(runtime.Problem{Status: http.StatusBadRequest, Title: "Refused", Detail: s.refusal})
		return
	}
	answer, known := responses[action]
	if action == "job" {
		answer, known = jobs[r.URL.Query().Get("name")]
	}
	if r.Method != http.MethodPost || !known {
		http.Error(w, "no such action", http.StatusNotFound)
		return
	}
	w.Header().Set("Content-Type", "application/json")
	_ = json.NewEncoder(w).Encode(answer)
}

func (s *stubBridge) Calls() []call {
	s.mu.Lock()
	defer s.mu.Unlock()
	return slices.Clone(s.calls)
}

// goldenVerdict is the verdict HQ derives for arrangement, from the golden
// file both sides walk (runtime's sweep_golden_test.go).
func goldenVerdict(arrangement string) json.RawMessage {
	data, err := os.ReadFile("../../runtime/testdata/golden/verdicts.json")
	var verdicts map[string]json.RawMessage
	if err == nil {
		err = json.Unmarshal(data, &verdicts)
	}
	verdict, found := verdicts[arrangement]
	if err != nil || !found {
		panic(fmt.Sprintf("the golden verdicts hold no %s: %v", arrangement, err))
	}
	return verdict
}

var responses = map[string]any{
	"registry": runtime.ControllerRegistry{
		OK: true,
		Capabilities: []runtime.Capability{
			{Kind: "adguard.rewrite", Action: "reconcile"},
			{Kind: "pki.authority", Action: "reconcile"},
		},
		Locked:                []runtime.LockedAction{{Kind: "portainer.container", Action: "reconcile", Reason: "Defined outside HQ."}},
		MaterialKinds:         []runtime.ResourceKind{"tls.uploaded_certificate"},
		ConnectionProviders:   map[string][]runtime.ConnectionProvider{"adguard.rewrite": {"adguard"}},
		Observations:          map[string]string{"host.firewall": "local"},
		ConnectionCredentials: []runtime.ConnectionProvider{"adguard", "ssh"},
	},
	"glance-plan": runtime.GlancePlan{OK: true, Panels: []runtime.GlancePanelID{},
		Targets: runtime.GlancePlanTargets{Infrastructure: []runtime.GlanceMachineTarget{}}},
	"claim":       map[string]any{"ok": true, "operation": nil},
	"peek":        map[string]any{"ok": true, "operation": nil},
	"sweep-due":   goldenVerdict("nothing swept yet"),
	"schedule":    map[string]any{"ok": true},
	"connections": map[string]any{"ok": true},
	"inventory":   map[string]any{"ok": true},
	"steps":       map[string]any{"ok": true},
	"glance":      map[string]any{"ok": true},
	"analytics":   map[string]any{"ok": true},
	"events":      map[string]any{"ok": true},
}

// jobs is what the stub answers for each piece of scheduled work asked of it.
var jobs = map[string]any{
	"audit.prune":      runtime.JobOutcome{Name: "audit.prune", State: runtime.JobStateSucceeded, Note: "", Job: "7b6c"},
	"content.sync":     runtime.JobOutcome{Name: "content.sync", State: runtime.JobStateFailed, Note: "The index did not answer."},
	"sessions.clear":   runtime.JobOutcome{Name: "sessions.clear", State: runtime.JobStateLost, Note: "The job did not finish."},
	"registry.refresh": runtime.JobOutcome{Name: "registry.refresh", State: runtime.JobStateRunning, Note: "Already running."},
}

// built is the binary under test, built once for the package so no test pays
// for a build.
var built = sync.OnceValues(func() (string, error) {
	dir, err := os.MkdirTemp("", "hq-controller-test")
	if err != nil {
		return "", err
	}
	binary := filepath.Join(dir, "hq-controller")
	if out, err := exec.CommandContext(context.Background(), "go", "build", "-o", binary, ".").CombinedOutput(); err != nil {
		return "", fmt.Errorf("build: %w\n%s", err, out)
	}
	return binary, nil
})

func TestMain(m *testing.M) {
	code := m.Run()
	if binary, err := built(); err == nil {
		os.RemoveAll(filepath.Dir(binary))
	}
	os.Exit(code)
}

func setUp(t *testing.T) (binary string, bridge *stubBridge) {
	t.Helper()
	binary, err := built()
	if err != nil {
		t.Fatal(err)
	}
	// A directory only this account can enter, short enough for a socket path.
	dir, err := os.MkdirTemp("", "hqb")
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { os.RemoveAll(dir) })
	bridge = &stubBridge{Socket: filepath.Join(dir, "bridge.sock")}
	listener, err := new(net.ListenConfig).Listen(t.Context(), "unix", bridge.Socket)
	if err != nil {
		t.Fatal(err)
	}
	if err := os.Chmod(bridge.Socket, 0o600); err != nil {
		t.Fatal(err)
	}
	server := &http.Server{Handler: bridge}
	go func() { _ = server.Serve(listener) }()
	t.Cleanup(func() { server.Close() })
	return binary, bridge
}

// ran is one run of the binary: what it called, printed and exited with.
type ran struct {
	code           int
	calls          []call
	stdout, stderr string
}

// said is the last line printed.
func (r ran) said() string {
	lines := strings.Split(strings.TrimSpace(r.stdout), "\n")
	return lines[len(lines)-1]
}

// runBinary runs the binary on the bridge, with input on its stdin and extra
// in its environment.
func runBinary(t *testing.T, binary string, bridge *stubBridge, input string, extra []string, args ...string) ran {
	t.Helper()
	before := len(bridge.Calls())
	cmd := exec.CommandContext(t.Context(), binary, args...)
	cmd.Stdin = strings.NewReader(input)
	cmd.Env = append([]string{"PATH=" + os.Getenv("PATH"), BridgeSocket + "=" + bridge.Socket, EventsBridgeSocket + "=" + bridge.Socket, "HQ_CONTROLLER_ID=e2e"}, extra...)
	var stdout, stderr bytes.Buffer
	cmd.Stdout, cmd.Stderr = &stdout, &stderr
	if err := cmd.Run(); err != nil {
		if _, exited := errors.AsType[*exec.ExitError](err); !exited {
			t.Fatal(err)
		}
	}
	return ran{cmd.ProcessState.ExitCode(), bridge.Calls()[before:], stdout.String(), stderr.String()}
}

func actions(calls []call) []string {
	found := []string{}
	for _, call := range calls {
		found = append(found, call.Action)
	}
	return found
}

// Each pass asks HQ only for what is its own: a plan is a preflight that
// writes nothing, and a glance claims nothing, sweeps nothing and never counts
// as the controller arriving.
func TestEachPassCallsOnlyWhatIsItsOwn(t *testing.T) {
	binary, bridge := setUp(t)
	for _, tc := range []struct {
		args string
		code int
		want []string
		said string
	}{
		{"", 0, []string{"registry", "peek"}, `"mode":"plan"`},
		{"--glance", 0, []string{"registry", "glance-plan"}, ""},
		{"--glance --apply", 2, []string{}, "usage"},
		{"--apply", 0, []string{"registry", "claim", "sweep-due", "connections", "inventory", "analytics", "schedule", "claim", "steps"}, `"mode":"apply"`},
	} {
		got := runBinary(t, binary, bridge, "", nil, strings.Fields(tc.args)...)
		if got.code != tc.code || !slices.Equal(actions(got.calls), tc.want) || !strings.Contains(got.said(), tc.said) {
			t.Fatalf("%q exited %d, calling %v: %s\n%s", tc.args, got.code, actions(got.calls), got.said(), got.stderr)
		}
		if tc.args != "--apply" {
			continue
		}
		claim := got.calls[1].Query
		if claim.Get("controller-id") != "e2e" || !slices.Contains(claim["capability"], "adguard.rewrite:reconcile") || strings.Contains(claim.Encode(), "pki.authority") {
			t.Errorf("claimed %v, wanted what this controller handles and nothing else", claim)
		}
		var inventory runtime.Inventory
		if err := json.Unmarshal(got.calls[4].Payload, &inventory); err != nil {
			t.Fatal(err)
		}
		if report := inventory["adguard.rewrite"]; !report.OK || !report.Unconnected || len(report.Records) != 0 {
			t.Errorf("adguard.rewrite with no connection should be reported unconnected: %+v", report)
		}
	}
}

// A bridge that is not there is one JSON line and exit 1, saying which rule
// failed: there is no other way to reach HQ to fall back to.
func TestBridgeFailure(t *testing.T) {
	binary, bridge := setUp(t)
	refused := func(want string) {
		t.Helper()
		if got := runBinary(t, binary, bridge, "", nil, "--apply"); got.code != 1 || !strings.Contains(got.said(), `"ok":false`) || !strings.Contains(got.said(), want) {
			t.Errorf("exit %d, output %s, wanted %q", got.code, got.stdout, want)
		}
	}
	os.Remove(bridge.Socket)
	refused("no socket at its path")
	if err := os.WriteFile(bridge.Socket, nil, 0o600); err != nil {
		t.Fatal(err)
	}
	refused("not a socket")
	bridge.Socket = ""
	refused("SEVERINO_BRIDGE_SOCKET")
}

// TestReady is the healthcheck: ready only on a 200 from the address itself,
// never on a redirect to one, and never when nothing answers.
func TestReady(t *testing.T) {
	binary, bridge := setUp(t)
	mux := http.NewServeMux()
	mux.HandleFunc("/health/ready/", func(http.ResponseWriter, *http.Request) {})
	mux.HandleFunc("/starting/", func(w http.ResponseWriter, _ *http.Request) {
		http.Error(w, "starting", http.StatusServiceUnavailable)
	})
	mux.Handle("/moved/", http.RedirectHandler("/health/ready/", http.StatusFound))
	server := httptest.NewServer(mux)
	closed := httptest.NewServer(mux)
	closed.Close()
	defer server.Close()
	// On a socket, as the image's probe is; a path short enough for one.
	dir, err := os.MkdirTemp("", "hqr")
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { _ = os.RemoveAll(dir) })
	probe := filepath.Join(dir, "ready.sock")
	listener, err := new(net.ListenConfig).Listen(t.Context(), "unix", probe)
	if err != nil {
		t.Fatal(err)
	}
	onSocket := httptest.NewUnstartedServer(mux)
	onSocket.Listener = listener
	onSocket.Start()
	defer onSocket.Close()
	for _, tc := range []struct {
		args []string
		code int
	}{
		{[]string{"ready", server.URL + "/health/ready/"}, 0},
		{[]string{"ready", server.URL + "/starting/"}, 1},
		{[]string{"ready", server.URL + "/moved/"}, 1},
		{[]string{"ready", closed.URL + "/health/ready/"}, 1},
		// The URL names a closed server: only the socket can answer.
		{[]string{"ready", "unix:" + probe, closed.URL + "/health/ready/"}, 0},
		{[]string{"ready", "unix:" + probe, closed.URL + "/starting/"}, 1},
		{[]string{"ready", "unix:" + filepath.Join(dir, "absent.sock"), server.URL + "/health/ready/"}, 1},
		{[]string{"ready"}, 2},
		{[]string{"ready", "::not a url"}, 2},
		{[]string{"ready", "unix:", server.URL + "/health/ready/"}, 2},
		{[]string{"ready", server.URL, server.URL + "/health/ready/"}, 2},
	} {
		t.Run(strings.Join(tc.args, " "), func(t *testing.T) {
			if got := runBinary(t, binary, bridge, "", nil, tc.args...); got.code != tc.code || len(got.calls) != 0 {
				t.Fatalf("exit %d, want %d, calling %v: %s", got.code, tc.code, actions(got.calls), got.stdout)
			}
		})
	}
}

// TestJob asks HQ for one piece of scheduled work and exits as it ended: work
// done or already under way is success, work that failed or was lost fails
// the unit that asked, and nothing but the bridge is called.
func TestJob(t *testing.T) {
	binary, bridge := setUp(t)
	for _, tc := range []struct {
		args []string
		code int
		want string
	}{
		{[]string{"job", "audit.prune"}, 0, `"state":"succeeded"`},
		{[]string{"job", "registry.refresh"}, 0, `"state":"running"`},
		{[]string{"job", "content.sync"}, 1, "The index did not answer."},
		{[]string{"job", "sessions.clear"}, 1, `"state":"lost"`},
		{[]string{"job", "no.such"}, 1, `"ok":false`},
		{[]string{"job"}, 2, "usage"},
		{[]string{"job", "audit.prune", "extra"}, 2, "usage"},
	} {
		t.Run(strings.Join(tc.args, " "), func(t *testing.T) {
			got := runBinary(t, binary, bridge, "", nil, tc.args...)
			if got.code != tc.code || !strings.Contains(got.said(), tc.want) {
				t.Fatalf("exit %d, output %s", got.code, got.stdout)
			}
			for _, made := range got.calls {
				if made.Action != "job" || made.Query.Get("name") != tc.args[1] {
					t.Fatalf("called %s %v", made.Action, made.Query)
				}
			}
		})
	}
}

func TestEvents(t *testing.T) {
	binary, bridge := setUp(t)
	push := `{"provider":"github_app","event":"push","subject":"example/app","delivery_id":"d-1","received_at":"2026-01-15T12:00:00Z"}`
	overlong := strings.Replace(push, `"push"`, `"`+strings.Repeat("a", 121)+`"`, 1)
	for _, tc := range []struct {
		name        string
		args        []string
		input       string
		code        int
		posted      []int
		reconnected bool
	}{
		{"a line is an event", []string{"events"}, push + "\n", 0, []int{1}, false},
		{"every line is one batch", []string{"events"}, push + "\n" + push + "\n", 0, []int{2}, false},
		{"a batch is split at the contract's bound", []string{"events"}, strings.Repeat(push+"\n", runtime.MaxInboundEvents+1), 0, []int{runtime.MaxInboundEvents, 1}, false},
		{"no events says the teller is listening", []string{"events"}, "", 0, []int{0}, false},
		{"a reconnect is told", []string{"events", "--reconnected"}, "", 0, []int{0}, true},
		{"a line out of the contract is dropped alone", []string{"events"}, overlong + "\n" + `{"provider":"github_app","body":"x"}` + "\n" + push + "\n", 0, []int{1}, false},
		{"a source is not named", []string{"events", "worker"}, "", 2, nil, false},
	} {
		t.Run(tc.name, func(t *testing.T) {
			got := runBinary(t, binary, bridge, tc.input, nil, tc.args...)
			if got.code != tc.code {
				t.Fatalf("exit %d, output %s", got.code, got.stdout)
			}
			var posted []int
			for _, made := range got.calls {
				var batch runtime.InboundBatch
				if made.Action != "events" || json.Unmarshal(made.Payload, &batch) != nil || batch.Source != runtime.InboundSourceHost {
					t.Fatalf("called %s %s", made.Action, made.Payload)
				}
				if batch.Reconnected != (tc.reconnected && len(posted) == 0) {
					t.Errorf("batch %d says reconnected %t", len(posted), batch.Reconnected)
				}
				posted = append(posted, len(batch.Events))
			}
			if !slices.Equal(posted, tc.posted) {
				t.Fatalf("posted %v, want %v", posted, tc.posted)
			}
		})
	}
}
