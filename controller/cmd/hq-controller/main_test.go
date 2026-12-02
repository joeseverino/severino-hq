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
// response.
type stubBridge struct {
	Socket string
	mu     sync.Mutex
	calls  []call
}

func (s *stubBridge) ServeHTTP(w http.ResponseWriter, r *http.Request) {
	action := strings.TrimPrefix(r.URL.Path, "/")
	payload, _ := io.ReadAll(r.Body)
	s.mu.Lock()
	s.calls = append(s.calls, call{action, r.URL.Query(), payload})
	s.mu.Unlock()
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

// strict decodes one contract value, refusing unknown fields.
func strict(t *testing.T, data []byte, into any) {
	t.Helper()
	decoder := json.NewDecoder(bytes.NewReader(data))
	decoder.DisallowUnknownFields() //nolint:forbidigo // reads the generated bridge types as the bridge client does, on v1.
	if err := decoder.Decode(into); err != nil {
		t.Fatalf("not contract-valid %T: %v\n%s", into, err, data)
	}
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
	for action, value := range responses {
		data, _ := json.Marshal(value)
		switch action {
		case "registry":
			strict(t, data, new(runtime.ControllerRegistry))
		case "glance-plan":
			strict(t, data, new(runtime.GlancePlan))
		case "claim", "peek":
			strict(t, data, new(runtime.Pending))
		case "sweep-due":
			strict(t, data, new(runtime.SweepVerdict))
		default:
			strict(t, data, new(runtime.Acknowledgement))
		}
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

func runBinary(t *testing.T, binary string, bridge *stubBridge, args ...string) (int, []call, []string) {
	t.Helper()
	return runFed(t, binary, bridge, "", args...)
}

// runFed is runBinary with input on the binary's stdin.
func runFed(t *testing.T, binary string, bridge *stubBridge, input string, args ...string) (int, []call, []string) {
	t.Helper()
	cmd := exec.CommandContext(t.Context(), binary, args...)
	cmd.Stdin = strings.NewReader(input)
	cmd.Env = []string{"PATH=" + os.Getenv("PATH"), BridgeSocket + "=" + bridge.Socket, EventsBridgeSocket + "=" + bridge.Socket, "HQ_CONTROLLER_ID=e2e"}
	var stdout, stderr bytes.Buffer
	cmd.Stdout, cmd.Stderr = &stdout, &stderr
	err := cmd.Run()
	code := 0
	if exited, ok := errors.AsType[*exec.ExitError](err); ok {
		code = exited.ExitCode()
	} else if err != nil {
		t.Fatal(err)
	}
	lines := strings.Split(strings.TrimSpace(stdout.String()), "\n")
	if code != 0 {
		t.Logf("stderr: %s", stderr.String())
	}
	return code, bridge.Calls(), lines
}

func actions(calls []call) []string {
	found := []string{}
	for _, call := range calls {
		found = append(found, call.Action)
	}
	return found
}

// TestOneApplyCycle runs the binary for one full apply pass against the stub bridge.
func TestOneApplyCycle(t *testing.T) {
	binary, bridge := setUp(t)
	code, calls, lines := runBinary(t, binary, bridge, "--apply")
	if code != 0 {
		t.Fatalf("exit %d, output %v", code, lines)
	}
	want := []string{"registry", "claim", "sweep-due", "connections", "inventory", "analytics", "schedule", "claim", "steps"}
	if got := actions(calls); !slices.Equal(got, want) {
		t.Fatalf("calls %v, want %v", got, want)
	}
	claim := calls[1].Query
	if claim.Get("controller-id") != "e2e" || !slices.Contains(claim["capability"], "adguard.rewrite:reconcile") {
		t.Fatalf("claim %v", claim)
	}
	if strings.Contains(claim.Encode(), "pki.authority") {
		t.Fatalf("claimed an action this controller has no handler for: %v", claim)
	}
	var final map[string]any
	if err := json.Unmarshal([]byte(lines[len(lines)-1]), &final); err != nil || final["ok"] != true || final["mode"] != "apply" || final["claimed"] != false {
		t.Fatalf("final line %v", lines)
	}
	payload := func(index int) []byte { return calls[index-1].Payload }
	var connections []runtime.ConnectionRecord
	strict(t, payload(4), &connections)
	var inventory runtime.Inventory
	strict(t, payload(5), &inventory)
	if report, ok := inventory["adguard.rewrite"]; !ok || !report.OK || report.Connected == nil || *report.Connected || len(report.Records) != 0 {
		t.Fatalf("adguard.rewrite with no connection should be reported unconnected: %+v", inventory["adguard.rewrite"])
	}
	var analytics runtime.AnalyticsReadings
	strict(t, payload(6), &analytics)
	var steps []runtime.StepFailure
	strict(t, payload(9), &steps)
	if len(steps) != 0 {
		t.Fatalf("steps %+v", steps)
	}
}

// TestPlanMode is a preflight: it peeks, probes, and writes nothing to HQ.
func TestPlanMode(t *testing.T) {
	binary, bridge := setUp(t)
	code, calls, lines := runBinary(t, binary, bridge)
	if code != 0 {
		t.Fatalf("exit %d, output %v", code, lines)
	}
	if got := actions(calls); !slices.Equal(got, []string{"registry", "peek"}) {
		t.Fatalf("calls %v", got)
	}
	var plan map[string]any
	if err := json.Unmarshal([]byte(lines[len(lines)-1]), &plan); err != nil || plan["ok"] != true || plan["mode"] != "plan" {
		t.Fatalf("plan %v", lines)
	}
}

// TestGlanceMode is the glance pass: it asks only for the glance plan, so it
// claims nothing, sweeps nothing and never counts as the controller arriving.
func TestGlanceMode(t *testing.T) {
	binary, bridge := setUp(t)
	code, calls, lines := runBinary(t, binary, bridge, "--glance")
	if code != 0 {
		t.Fatalf("exit %d, output %v", code, lines)
	}
	if got := actions(calls); !slices.Equal(got, []string{"registry", "glance-plan"}) {
		t.Fatalf("calls %v", got)
	}
	if code, _, _ := runBinary(t, binary, bridge, "--glance", "--apply"); code != 2 {
		t.Fatalf("--glance with --apply exit %d, want 2", code)
	}
}

// TestBridgeFailure reports a bridge that is not there as one JSON line and
// exit 1, saying which rule failed: there is no other way to reach HQ to fall
// back to.
func TestBridgeFailure(t *testing.T) {
	binary, bridge := setUp(t)
	// In this order: each case leaves the path as the next one finds it.
	for _, tc := range []struct {
		name    string
		arrange func(*testing.T)
		want    string
	}{
		{"HQ is not serving", func(*testing.T) { os.Remove(bridge.Socket) }, "no socket at its path"},
		{"something else is here", func(t *testing.T) {
			if err := os.WriteFile(bridge.Socket, nil, 0o600); err != nil {
				t.Fatal(err)
			}
		}, "not a socket"},
		{"no socket is named", func(*testing.T) { bridge.Socket = "" }, "SEVERINO_BRIDGE_SOCKET"},
	} {
		t.Run(tc.name, func(t *testing.T) {
			tc.arrange(t)
			code, _, lines := runBinary(t, binary, bridge, "--apply")
			last := lines[len(lines)-1]
			if code != 1 || !strings.Contains(last, `"ok":false`) || !strings.Contains(last, tc.want) {
				t.Fatalf("exit %d, output %v", code, lines)
			}
		})
	}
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
			code, calls, lines := runBinary(t, binary, bridge, tc.args...)
			if code != tc.code {
				t.Fatalf("exit %d, want %d, output %v", code, tc.code, lines)
			}
			if len(calls) != 0 {
				t.Fatalf("a healthcheck called the bridge: %v", actions(calls))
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
			before := len(bridge.Calls())
			code, calls, lines := runBinary(t, binary, bridge, tc.args...)
			if code != tc.code || len(lines) == 0 || !strings.Contains(lines[len(lines)-1], tc.want) {
				t.Fatalf("exit %d, output %v", code, lines)
			}
			for _, made := range calls[before:] {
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
			before := len(bridge.Calls())
			code, calls, lines := runFed(t, binary, bridge, tc.input, tc.args...)
			if code != tc.code {
				t.Fatalf("exit %d, output %v", code, lines)
			}
			var posted []int
			for _, made := range calls[before:] {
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
