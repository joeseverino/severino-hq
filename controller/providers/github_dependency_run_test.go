package providers

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"log/slog"
	"maps"
	"os"
	"path/filepath"
	"slices"
	"strings"
	"testing"

	"github.com/joeseverino/severino-hq/controller/runtime"
)

const githubTwoInstallations = `[{"id":7,"account":{"login":"example"}},{"id":8,"account":{"login":"Example-Org"}}]`

// dependencyRunHarness is a GitHub fake with two installations, a plan and a
// log, the hand-off directory given unless out is false.
type dependencyRunHarness struct {
	*githubHarness
	log    *bytes.Buffer
	ledger *refusals
}

func newDependencyRunHarness(t *testing.T, plan runtime.DependencyUpdatesPlan, env runtime.Environment) *dependencyRunHarness {
	t.Helper()
	h := newGitHubHarness(t, map[string]string{githubFakeAPI + " " + githubInstallationsPage + "1": githubTwoInstallations}, env)
	h.r.Updates = plan
	log := &bytes.Buffer{}
	h.r.Commands.Log = slog.New(slog.NewTextHandler(log, nil))
	return &dependencyRunHarness{githubHarness: h, log: log, ledger: &refusals{}}
}

func (h *dependencyRunHarness) read(t *testing.T) ([]runtime.GitHubDependencyRunRecord, error) {
	t.Helper()
	records, err := h.r.githubDependencyRuns(context.WithValue(t.Context(), refusalKey{}, h.ledger))
	h.noTokenOutsideTheHandoff(t, records, err)
	return records, err
}

// noTokenOutsideTheHandoff fails when a minted token reached a record, an
// error, a refusal or the log.
func (h *dependencyRunHarness) noTokenOutsideTheHandoff(t *testing.T, records []runtime.GitHubDependencyRunRecord, err error) {
	t.Helper()
	said, _ := json.Marshal(records)
	refusals, _ := json.Marshal(h.ledger.entries)
	text := string(said) + string(refusals) + h.log.String()
	if err != nil {
		text += err.Error()
	}
	if strings.Contains(text, "minted-") {
		t.Fatalf("a token left the hand-off: %s", text)
	}
}

func duePlan(owners ...runtime.DependencyUpdatesOwner) runtime.DependencyUpdatesPlan {
	return runtime.DependencyUpdatesPlan{Due: true, Owners: owners}
}

func owner(name string, repositories ...string) runtime.DependencyUpdatesOwner {
	return runtime.DependencyUpdatesOwner{Owner: name, Repositories: repositories}
}

func readHandoff(t *testing.T, dir, name string) (map[string]any, os.FileMode) {
	t.Helper()
	path := filepath.Join(dir, name)
	info, err := os.Lstat(path)
	if err != nil {
		t.Fatal(err)
	}
	data, _ := os.ReadFile(path)
	var found map[string]any
	if err := json.Unmarshal(data, &found); err != nil {
		t.Fatal(err)
	}
	return found, info.Mode()
}

func sortedMapKeys(value any) []string {
	return slices.Sorted(maps.Keys(value.(map[string]any)))
}

// A due plan hands root one file: a run per owner, each token scoped to
// exactly that owner's repositories and the Renovate grant, minted on that
// owner's installation, and readable by the controller's account alone.
func TestADueRunHandsEachOwnerOneScopedToken(t *testing.T) {
	out := t.TempDir()
	plan := duePlan(owner("example", "example/app", "example/tool"), owner("example-org", "example-org/site"))
	h := newDependencyRunHarness(t, plan, runtime.Environment{Out: out})

	records, err := h.read(t)
	if err != nil {
		t.Fatal(err)
	}

	handoff, mode := readHandoff(t, out, DependencyHandoffName)
	if mode != 0o600 || !mode.IsRegular() {
		t.Fatalf("mode %v", mode)
	}
	if keys := sortedMapKeys(handoff); !slices.Equal(keys, []string{"runs", "version"}) || handoff["version"] != float64(1) {
		t.Fatalf("hand-off %v", handoff)
	}
	runs := handoff["runs"].([]any)
	if len(runs) != 2 {
		t.Fatalf("runs %v", runs)
	}
	want := map[string][]string{"example": {"app", "tool"}, "example-org": {"site"}}
	for _, entry := range runs {
		run := entry.(map[string]any)
		if keys := sortedMapKeys(run); !slices.Equal(keys, []string{"branches", "expires_at", "owner", "repositories", "token"}) {
			t.Fatalf("run %v", keys)
		}
		name := run["owner"].(string)
		if run["expires_at"] != "2030-01-01T00:00:00Z" {
			t.Fatalf("expires %v", run["expires_at"])
		}
		grant, minted := h.grantOf(githubFakeCall{auth: "Bearer " + run["token"].(string)})
		got, _ := json.Marshal(grant.Permissions)
		renovate, _ := json.Marshal(githubRenovate)
		if !minted || !slices.Equal(grant.Repositories, want[name]) || string(got) != string(renovate) {
			t.Fatalf("%s minted %v with %+v", name, minted, grant)
		}
	}
	// Each owner's token comes from the installation on that account.
	mintedOn := map[string]string{}
	for _, call := range h.recorded() {
		if call.method == "POST" {
			repositories, _ := json.Marshal(call.body["repositories"])
			mintedOn[call.path] = string(repositories)
		}
	}
	if !maps.Equal(mintedOn, map[string]string{
		"/app/installations/7/access_tokens": `["app","tool"]`,
		"/app/installations/8/access_tokens": `["site"]`,
	}) {
		t.Fatalf("minted %v", mintedOn)
	}
	if len(records) != 2 {
		t.Fatalf("records %+v", records)
	}
	for _, run := range records {
		if run.Outcome != "handed_off" || run.ExitCode != nil || run.StartedAt == "" {
			t.Fatalf("record %+v", run)
		}
	}
}

// Open PR's plan names one repository and the branches Renovate is to open
// in it: the token names that repository alone, and the hand-off carries the
// branches for root to give Renovate.
func TestAnOpenPRHandsOffOneRepositoryAndItsBranches(t *testing.T) {
	out := t.TempDir()
	plan := duePlan(runtime.DependencyUpdatesOwner{Owner: "example", Repositories: []string{"example/app"}, Branches: []string{"renovate/example-app-2.x"}})
	h := newDependencyRunHarness(t, plan, runtime.Environment{Out: out})

	if _, err := h.read(t); err != nil {
		t.Fatal(err)
	}

	handoff, _ := readHandoff(t, out, DependencyHandoffName)
	run := handoff["runs"].([]any)[0].(map[string]any)
	branches, _ := json.Marshal(run["branches"])
	repositories, _ := json.Marshal(run["repositories"])
	if string(branches) != `["renovate/example-app-2.x"]` || string(repositories) != `["example/app"]` {
		t.Fatalf("run %v", run)
	}
	if grant, _ := h.grantOf(githubFakeCall{auth: "Bearer " + run["token"].(string)}); !slices.Equal(grant.Repositories, []string{"app"}) {
		t.Fatalf("minted %+v", grant)
	}
}

// Without the directory root mounts there is nowhere to hand a token to, so
// none is minted, and the pass says why.
func TestADueRunWithoutTheHandoffDirectoryMintsNothing(t *testing.T) {
	h := newDependencyRunHarness(t, duePlan(owner("example", "example/app")), runtime.Environment{})

	_, err := h.read(t)

	if !errors.Is(err, errCarried) || h.minted() != 0 {
		t.Fatalf("minted %d: %v", h.minted(), err)
	}
	if !strings.Contains(h.log.String(), "HQ_CONTROLLER_OUT") {
		t.Fatalf("log %q", h.log.String())
	}
}

// An owner the App is not installed on is refused alone; the others run.
func TestAnOwnerWithoutAnInstallationIsRefusedAlone(t *testing.T) {
	out := t.TempDir()
	h := newDependencyRunHarness(t, duePlan(owner("example", "example/app"), owner("example-gone", "example-gone/app")), runtime.Environment{Out: out})

	records, err := h.read(t)
	if err != nil {
		t.Fatal(err)
	}

	handoff, _ := readHandoff(t, out, DependencyHandoffName)
	if runs := handoff["runs"].([]any); len(runs) != 1 || runs[0].(map[string]any)["owner"] != "example" || len(records) != 1 {
		t.Fatalf("runs %v records %v", runs, records)
	}
	if len(h.ledger.entries) != 1 || h.ledger.entries[0].Scope != "example-gone" || h.ledger.entries[0].Part != runtime.PartWhole {
		t.Fatalf("refused %+v", h.ledger.entries)
	}
}

// A plan naming a repository under another owner is refused before any mint.
func TestAPlanSpanningTwoOwnersInOneTokenIsRefused(t *testing.T) {
	for _, bad := range []runtime.DependencyUpdatesOwner{
		owner("example", "example-org/site"),
		owner("example", "example/app/extra"),
		owner("Example!", "Example!/app"),
		owner("example"),
		{Owner: "example", Repositories: []string{"example/app", "example/tool"}, Branches: []string{"renovate/app-2.x"}},
		{Owner: "example", Repositories: []string{"example/app"}, Branches: []string{"renovate/../main"}},
	} {
		h := newDependencyRunHarness(t, duePlan(bad), runtime.Environment{Out: t.TempDir()})
		if _, err := h.read(t); err == nil || errors.Is(err, errCarried) || h.minted() != 0 {
			t.Fatalf("%+v: minted %d: %v", bad, h.minted(), err)
		}
	}
}

const dependencyResult = `{"records":[
{"owner":"example","repositories":["example/app"],"exit_code":0,"outcome":"ok","started_at":"2030-01-02T03:00:00Z","finished_at":"2030-01-02T03:20:00Z",
"branches":[{"repository":"example/app","branch":"renovate/example-app-2.x","result":"pr-created","pull_request":52,"upgrades":[]}]},
{"owner":"example-org","repositories":["example-org/site"],"exit_code":1,"outcome":"failed","started_at":"2030-01-02T03:00:00Z","finished_at":"2030-01-02T03:20:00Z","branches":[]}],"refused":""}`

// lastRun is a directory of root's whose last dependency run is document.
func lastRun(t *testing.T, document string) string {
	t.Helper()
	return heldDocument(t, runtime.ResourceKindGitHubDependencyRun, document)
}

// Root's result is the reading when it is newer than the latest run HQ
// holds; a result HQ already holds is carried.
func TestTheRunResultIsReadOnceItIsNews(t *testing.T) {
	plan := runtime.DependencyUpdatesPlan{Owners: []runtime.DependencyUpdatesOwner{owner("example", "example/app")}, LastStartedAt: "2030-01-02T02:59:00+00:00"}
	h := newDependencyRunHarness(t, plan, runtime.Environment{Held: lastRun(t, dependencyResult)})

	records, err := h.read(t)
	if err != nil || len(records) != 2 {
		t.Fatalf("%+v: %v", records, err)
	}
	if ok, failed := records[0], records[1]; ok.ExitCode == nil || *ok.ExitCode != 0 || len(ok.Branches) != 1 || *ok.Branches[0].PullRequest != 52 ||
		failed.Owner != "example-org" || failed.ExitCode == nil || *failed.ExitCode != 1 {
		t.Fatalf("read %+v", records)
	}
	if h.minted() != 0 {
		t.Fatal("a run that is not due mints nothing")
	}

	h.r.Updates.LastStartedAt = "2030-01-02T03:00:00Z"
	if _, err := h.read(t); !errors.Is(err, errCarried) {
		t.Fatalf("a result HQ holds is carried: %v", err)
	}
	h.r.Env.Held = t.TempDir()
	if _, err := h.read(t); !errors.Is(err, errCarried) {
		t.Fatalf("no result yet is nothing to say: %v", err)
	}
}

// A refused result still lets a due run be handed off, since only root's
// next run replaces it; the result is refused beside the run.
func TestARefusedRunResultStillHandsOffADueRun(t *testing.T) {
	out := t.TempDir()
	h := newDependencyRunHarness(t, duePlan(owner("example", "example/app")), runtime.Environment{Out: out, Held: lastRun(t, `{`)})

	records, err := h.read(t)
	if err != nil || len(records) != 1 || records[0].Outcome != dependencyHandedOff {
		t.Fatalf("%+v: %v", records, err)
	}
	if len(h.ledger.entries) != 1 || h.ledger.entries[0].Part != runtime.PartWhole {
		t.Fatalf("refused %+v", h.ledger.entries)
	}
}

// The reading is held: no connection reads it, and with neither a plan nor
// a result there is nothing to read.
func TestTheRunIsReadFromWhatTheControllerHolds(t *testing.T) {
	h := newDependencyRunHarness(t, runtime.DependencyUpdatesPlan{}, runtime.Environment{})
	held := h.r.held[string(runtime.ResourceKindGitHubDependencyRun)]
	if !held.only || held.has() {
		t.Fatal("nothing planned and no result is nothing held")
	}
	h.r.Updates = duePlan(owner("example", "example/app"))
	if !held.has() {
		t.Fatal("a plan is held")
	}
}
