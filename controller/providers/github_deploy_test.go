package providers

import (
	"net/http"
	"slices"
	"testing"

	"github.com/joeseverino/severino-hq/controller/providers/githubapi"
	"github.com/joeseverino/severino-hq/controller/runtime"
)

const (
	deployCommit = "ffff000000000000000000000000000000000000"
	deployRun    = "00000000-0000-4000-8000-000000000001"
	deployLog    = "https://hq.example.com/automation/runs/" + deployRun + "/"
	deploysRoute = "/repos/example/app/deployments"
)

func deploySpec(state runtime.GitHubDeploymentState) Object {
	return Object{"repository": "example/app", "environment": "web-01", "sha": deployCommit, "run": deployRun, "state": string(state), "log_url": deployLog}
}

// deployRoutes is the commit's deployments to web-01, as GitHub lists them
// newest first, and the newest status of the one with ID 42.
func deployRoutes(listed, statuses string) map[string]string {
	return map[string]string{
		githubFakeAPI + " " + deploysRoute + "?sha=" + deployCommit + "&environment=web-01&per_page=20": listed,
		githubFakeAPI + " " + deploysRoute + "/42/statuses?per_page=1":                                  statuses,
		githubFakeAPI + " " + deploysRoute:                                                              `{"id":43,"sha":"` + deployCommit + `","environment":"web-01","created_at":"2026-01-15T12:00:00Z"}`,
		githubFakeAPI + " " + deploysRoute + "/43/statuses":                                             `{"state":"in_progress","created_at":"2026-01-15T12:00:00Z","description":"","target_url":""}`,
		githubFakeAPI + " " + deploysRoute + "/42/statuses":                                             `{"state":"success","created_at":"2026-01-15T12:00:00Z","description":"","target_url":""}`,
	}
}

func deployHarness(t *testing.T, listed, statuses string) *githubHarness {
	h := newGitHubHarness(t, deployRoutes(listed, statuses), runtime.Environment{})
	for _, made := range []string{deploysRoute, deploysRoute + "/42/statuses", deploysRoute + "/43/statuses"} {
		h.refuse(githubFakeAPI, made, http.StatusCreated)
	}
	return h
}

// A deployment another run made of the same commit.
const otherRunsDeployment = `[{"id":41,"sha":"` + deployCommit + `","environment":"web-01","created_at":"2026-01-15T11:00:00Z","payload":{"run":"00000000-0000-4000-8000-000000000009"}}]`

func TestGitHubDeployMakesTheRunsDeploymentUnderADeploymentsToken(t *testing.T) {
	h := deployHarness(t, otherRunsDeployment, `[]`)

	plan, err := h.r.runAction(t.Context(), runtime.ResourceKindGitHubDeployment, "reconcile", deploySpec(runtime.GitHubDeploymentStateInProgress), nil, false)
	if err != nil || !plan.Changed || len(h.recorded()) != 0 {
		t.Fatalf("a plan reaches GitHub not at all: %v %v %v", plan, err, h.recorded())
	}
	result, err := h.r.runAction(t.Context(), runtime.ResourceKindGitHubDeployment, "reconcile", deploySpec(runtime.GitHubDeploymentStateInProgress), nil, true)
	if err != nil || !result.Changed {
		t.Fatalf("result %+v %v", result, err)
	}
	writes := h.writes()
	if len(writes) != 2 || writes[0].path != deploysRoute || writes[1].path != deploysRoute+"/43/statuses" {
		t.Fatalf("writes %v", writes)
	}
	made := writes[0].body
	payload, _ := made["payload"].(map[string]any)
	contexts, listed := made["required_contexts"].([]any)
	if made["ref"] != deployCommit || made["environment"] != "web-01" || payload["run"] != deployRun || made["auto_merge"] != false || !listed || len(contexts) != 0 {
		t.Errorf("the deployment is of the commit, to the machine's environment, names its run, and asks GitHub to merge and verify nothing: %v", made)
	}
	if status := writes[1].body; status["state"] != "in_progress" || status["log_url"] != deployLog {
		t.Errorf("its status says the state asked and links the run: %v", status)
	}
	for _, write := range writes {
		grant, _ := h.grantOf(write)
		if !slices.Equal(grant.Repositories, []string{"app"}) || grant.Permissions != (githubapi.AppPermissions{Deployments: "write"}) {
			t.Errorf("a deployment's token holds its repository and Deployments write alone: %+v", grant)
		}
	}
}

func TestGitHubDeployReusesTheRunsDeployment(t *testing.T) {
	ours := `[{"id":42,"sha":"` + deployCommit + `","environment":"web-01","created_at":"2026-01-15T12:00:00Z","payload":{"run":"` + deployRun + `"}}]`
	underWay := `[{"state":"in_progress","log_url":"` + deployLog + `","created_at":"2026-01-15T12:00:00Z","description":"","target_url":""}]`

	h := deployHarness(t, ours, underWay)
	result, err := h.r.runAction(t.Context(), runtime.ResourceKindGitHubDeployment, "reconcile", deploySpec(runtime.GitHubDeploymentStateSuccess), nil, true)
	if err != nil || !result.Changed {
		t.Fatalf("result %+v %v", result, err)
	}
	if writes := h.writes(); len(writes) != 1 || writes[0].path != deploysRoute+"/42/statuses" || writes[0].body["state"] != "success" {
		t.Fatalf("an ended run posts its end on the deployment it made, and makes none: %v", writes)
	}

	h = deployHarness(t, ours, underWay)
	result, err = h.r.runAction(t.Context(), runtime.ResourceKindGitHubDeployment, "reconcile", deploySpec(runtime.GitHubDeploymentStateInProgress), nil, true)
	if err != nil || result.Changed || len(h.writes()) != 0 {
		t.Fatalf("a state its newest status says already is posted not again: %+v %v %v", result, err, h.writes())
	}
}
