package providers

import (
	"context"
	"maps"
	"slices"
	"strings"
	"testing"

	"github.com/joeseverino/severino-hq/controller/runtime"
)

// What a round of GitHub reads leaves to what comes after the repositories:
// the ceiling stops the repositories alone, never a reading of another kind
// or an operation, and what it stopped is read first the round after.

// spentRound is routes for a round whose repositories spend past the
// ceiling, with the profile routes beside them.
func spentRound(t *testing.T, extra map[string]string, env runtime.Environment) *githubHarness {
	t.Helper()
	_, routes := manyRepositories(8)
	for key, body := range profileRoutes(0) {
		if !strings.HasSuffix(key, " /rate_limit") {
			routes[key] = body
		}
	}
	maps.Copy(routes, extra)
	h := newGitHubHarness(t, routes, env)
	h.refuse(githubFakeAPI, "/repos/example/quiet/releases/latest", 404)
	h.r.Picture = func(context.Context, string, int) (string, []byte, error) { return "image/png", []byte("picture"), nil }
	return h
}

func TestARoundTheRepositoriesSpendOutStillReadsTheProfile(t *testing.T) {
	h := spentRound(t, nil, runtime.Environment{})
	controller := NewController(h.r, runtime.ControllerRegistry{GithubProfiles: runtime.GitHubProfilePlan{Accounts: []string{"example"}, Due: true}})
	snap, done := h.r.BeginSnapshot(t.Context())
	defer done()
	found, err := controller.Inventory(snap, runtime.SweepRead{Kinds: []runtime.ResourceKind{
		runtime.ResourceKindGitHubOpenPullRequest, runtime.ResourceKindGitHubProfile, runtime.ResourceKindGitHubRepository,
	}})
	if err != nil {
		t.Fatal(err)
	}
	if spent := h.r.GitHubSpent(); spent < githubSweepCeiling {
		t.Fatalf("the round spent %d, short of the ceiling it is meant to reach", spent)
	}
	profile := found[string(runtime.ResourceKindGitHubProfile)]
	if !profile.OK || profile.Carried || len(profile.Records) != 1 || len(profile.RefusedParts) != 0 {
		t.Fatalf("the profile was not read: %+v", profile)
	}
}

func TestWhatTheCeilingStoppedIsReadFirstTheRoundAfter(t *testing.T) {
	h := spentRound(t, nil, runtime.Environment{})
	first, _ := repositorySweep(t, h)
	stopped := []string{}
	for _, refused := range first.RefusedParts {
		stopped = append(stopped, refused.Scope)
	}
	if len(stopped) == 0 {
		t.Fatalf("the first round read every repository: %+v", first)
	}
	// HQ holds what the first round read; each of those has moved again.
	held := []runtime.GitHubRepositoryHeld{}
	for _, record := range first.Records {
		if read, ok := record.(runtime.GitHubRepositoryRecord); ok {
			held = append(held, runtime.GitHubRepositoryHeld{Repository: read.Repository, Fingerprint: read.Fingerprint})
			h.mu.Lock()
			h.nodes[read.Repository] = strings.Replace(githubFakeNode, "aaaa0000", "bbbb0000", 1)
			h.mu.Unlock()
		}
	}
	second, _ := repositorySweep(t, h, held...)
	read := []string{}
	for _, record := range second.Records {
		if found, ok := record.(runtime.GitHubRepositoryRecord); ok {
			read = append(read, found.Repository)
		}
	}
	// The first round may stop more than one round reads, so the promise is
	// the order: no repository the first round read is read again while one
	// it stopped still waits.
	waiting := slices.DeleteFunc(slices.Clone(stopped), func(name string) bool { return slices.Contains(read, name) })
	for _, record := range held {
		if len(waiting) > 0 && slices.Contains(read, record.Repository) {
			t.Errorf("%v, stopped by the first round's ceiling, waited again behind %s", waiting, record.Repository)
		}
	}
}

func TestADeliveryIsConfirmedAfterARoundSpentItsCeiling(t *testing.T) {
	queued, _ := checkRunsRoute(running, "")
	routes := deliveryRoutes(running, `{"workflow_runs":[]}`)
	routes[queued] = `{"check_runs":[{"id":10,"status":"queued","conclusion":null}]}`
	routes[githubFakeAPI+" /repos/example/ext/commits/"+running+"/pulls"] = `[]`
	h := spentRound(t, routes, runtime.Environment{SourceRepository: "example/host", Image: "ghcr.io/example/host:v1"})
	if _, spent := repositorySweep(t, h); spent < githubSweepCeiling {
		t.Fatalf("the round spent %d, short of the ceiling it is meant to reach", spent)
	}
	h.r.Extensions = []runtime.AdmittedExtension{{Plugin: "ext", SourceRepository: "example/ext", SourceWorkflow: ".github/workflows/admit.yml", SourceCommit: running}}
	before := len(h.writes())
	// The reconcile the pass claims after its sweep, on a context of its own.
	if _, err := h.r.runAction(t.Context(), runtime.ResourceKindGitHubDelivery, "reconcile", deliverySpec, nil, true); err != nil {
		t.Fatal(err)
	}
	writes := h.writes()[before:]
	if len(writes) != 1 || writes[0].method+" "+writes[0].path != "PATCH /repos/example/ext/check-runs/10" ||
		writes[0].body["status"] != "completed" || writes[0].body["conclusion"] != "success" {
		t.Fatalf("the running commit's queued check was not confirmed: %+v", writes)
	}
}
