package providers

import (
	"encoding/base64"
	"errors"
	"maps"
	"net/http"
	"slices"
	"strings"
	"testing"

	"github.com/joeseverino/severino-hq/controller/providers/githubapi"
	"github.com/joeseverino/severino-hq/controller/runtime"
)

const (
	proposeBase   = "aaaa000000000000000000000000000000000000"
	proposeBranch = "hq/harden/app-proxy-own-network"
	proposePath   = "/repos/example/app/contents/compose/app/compose.yaml"
	proposeCommit = "eeee000000000000000000000000000000000000"
)

var proposeSpec = Object{
	"repository": "example/app", "path": "compose/app/compose.yaml", "branch": proposeBranch, "service": "proxy",
	"set": "ports:\n  - \"127.0.0.1:4180:4180\"\n", "remove": []any{"network_mode"}, "title": "Give proxy a network of its own", "body": "",
}

// proposeRoutes is a repository HQ's plan names, whose default branch holds
// composeBefore, with open the pull requests GitHub lists from the branch.
func proposeRoutes(open string) map[string]string {
	api := func(path string) string { return githubFakeAPI + " /repos/example/app" + path }
	return map[string]string{
		api("/pulls?state=open&head=example:" + proposeBranch + "&per_page=1"): open,
		api(""):              `{"default_branch":"main","html_url":"https://github.com/example/app"}`,
		api("/commits/main"): `{"sha":"` + proposeBase + `"}`,
		api("/contents/compose/app/compose.yaml?ref=" + proposeBase): `{"encoding":"base64","sha":"b10b","content":"` + base64.StdEncoding.EncodeToString([]byte(composeBefore)) + `"}`,
		api("/git/refs"):                      `{"ref":"refs/heads/` + proposeBranch + `"}`,
		githubFakeAPI + " PUT " + proposePath: `{"content":{"path":"compose/app/compose.yaml","sha":"c0de"},"commit":{"sha":"` + proposeCommit + `","parents":[{"sha":"` + proposeBase + `"}]}}`,
		api("/pulls"):                         `{"number":12,"html_url":"https://github.com/example/app/pull/12","head":{"sha":"cccc000000000000000000000000000000000000"},"changed_files":1}`,
	}
}

func proposeHarness(t *testing.T, open string) *githubHarness {
	h := newGitHubHarness(t, proposeRoutes(open), runtime.Environment{})
	h.r.Updates = runtime.DependencyUpdatesPlan{Owners: []runtime.DependencyUpdatesOwner{{Owner: "example", Repositories: []string{"example/app"}}}}
	h.refuse(githubFakeAPI, "/repos/example/app/git/refs", http.StatusCreated)
	h.refuse(githubFakeAPI, "/repos/example/app/pulls", http.StatusCreated)
	return h
}

func TestGitHubProposeCommitsOneFileOnItsOwnBranch(t *testing.T) {
	h := proposeHarness(t, `[]`)
	plan, err := h.r.runAction(t.Context(), runtime.ResourceKindGitHubProposal, "propose", proposeSpec, nil, false)
	if err != nil || !plan.Changed || len(h.recorded()) != 0 {
		t.Fatalf("a plan reaches GitHub not at all: %v %v %v", plan, err, h.recorded())
	}
	result, err := h.r.runAction(t.Context(), runtime.ResourceKindGitHubProposal, "propose", proposeSpec, nil, true)
	if err != nil {
		t.Fatal(err)
	}
	if status := result.Status.(runtime.GitHubProposalStatus); status.Number != 12 || status.HeadSha == "" || status.Committed != proposeCommit || !result.Changed {
		t.Fatalf("result %+v", result)
	}
	writes := h.writes()
	if len(writes) != 3 {
		t.Fatalf("one branch, one commit, one pull request: %v", writes)
	}
	ref, commit, pull := writes[0], writes[1], writes[2]
	if ref.body["ref"] != "refs/heads/"+proposeBranch || ref.body["sha"] != proposeBase {
		t.Errorf("the branch starts at the default branch's head: %v", ref.body)
	}
	content, _ := base64.StdEncoding.DecodeString(commit.body["content"].(string))
	if commit.method != http.MethodPut || commit.path != proposePath || commit.body["branch"] != proposeBranch || commit.body["sha"] != "b10b" {
		t.Errorf("the commit edits the one file on the branch: %s %s %v", commit.method, commit.path, commit.body)
	}
	if strings.Contains(string(content), "network_mode") || !strings.Contains(string(content), "127.0.0.1:4180:4180") {
		t.Errorf("the commit holds the edit:\n%s", content)
	}
	if pull.body["head"] != proposeBranch || pull.body["base"] != "main" {
		t.Errorf("the pull request is from the branch into the default branch: %v", pull.body)
	}
	for _, write := range writes {
		grant, _ := h.grantOf(write)
		if !slices.Equal(grant.Repositories, []string{"app"}) || grant.Permissions != (githubapi.AppPermissions{Contents: "write", PullRequests: "write"}) {
			t.Errorf("each write's token holds its repository and its permissions alone: %+v", grant)
		}
	}
}

func TestGitHubProposeAnswersThePullRequestOpenFromItsBranch(t *testing.T) {
	h := proposeHarness(t, `[{"number":9,"html_url":"https://github.com/example/app/pull/9","head":{"sha":"dddd000000000000000000000000000000000000"}}]`)
	result, err := h.r.runAction(t.Context(), runtime.ResourceKindGitHubProposal, "propose", proposeSpec, nil, true)
	if err != nil {
		t.Fatal(err)
	}
	if status := result.Status.(runtime.GitHubProposalStatus); status.Number != 9 || status.Committed != "" || result.Changed || len(h.writes()) != 0 {
		t.Fatalf("a second press is the same pull request, writing nothing: %+v %v", result, h.writes())
	}
}

func TestGitHubProposeOpensNothingOnACommitAPushLandedUnder(t *testing.T) {
	h := proposeHarness(t, `[]`)
	// A push to the branch between its reset and HQ's commit is the commit's parent.
	h.routes[githubFakeAPI+" PUT "+proposePath] = `{"content":{"path":"compose/app/compose.yaml","sha":"c0de"},"commit":{"sha":"` + proposeCommit + `","parents":[{"sha":"bbbb000000000000000000000000000000000000"}]}}`
	result, err := h.r.runAction(t.Context(), runtime.ResourceKindGitHubProposal, "propose", proposeSpec, nil, true)
	if err == nil {
		t.Fatalf("a commit on someone else's is refused: %+v", result)
	}
	for _, write := range h.writes() {
		if write.path == "/repos/example/app/pulls" {
			t.Errorf("no pull request is opened from it: %v", h.writes())
		}
	}
}

func TestGitHubProposeWritesOnlyWhereItMay(t *testing.T) {
	with := func(key string, value any) Object {
		spec := Object{}
		maps.Copy(spec, proposeSpec)
		spec[key] = value
		return spec
	}
	for _, test := range []struct {
		name string
		spec Object
		plan runtime.DependencyUpdatesPlan
		why  runtime.GitHubProposalRefusal
	}{
		{"the default branch", with("branch", "main"), runtime.DependencyUpdatesPlan{}, ""},
		{"a branch outside HQ's own", with("branch", "renovate/app"), runtime.DependencyUpdatesPlan{}, ""},
		{"a file that is not an app's Compose file", with("path", ".github/workflows/ci.yml"), runtime.DependencyUpdatesPlan{}, ""},
		{"a Compose file outside the apps' directory", with("path", "compose/../compose.yaml"), runtime.DependencyUpdatesPlan{}, ""},
		{"a repository HQ's plan does not name", proposeSpec, runtime.DependencyUpdatesPlan{Owners: []runtime.DependencyUpdatesOwner{{Owner: "example", Repositories: []string{"example/other"}}}}, runtime.GitHubProposalRefusalNotPlanned},
		{"a service the file does not declare", with("service", "worker"), runtime.DependencyUpdatesPlan{}, runtime.GitHubProposalRefusalNoService},
	} {
		t.Run(test.name, func(t *testing.T) {
			h := proposeHarness(t, `[]`)
			if test.plan.Owners != nil {
				h.r.Updates = test.plan
			}
			_, err := h.r.runAction(t.Context(), runtime.ResourceKindGitHubProposal, "propose", test.spec, nil, true)
			refusal, ok := errors.AsType[*ProviderError](err)
			if !ok {
				t.Fatalf("err %v", err)
			}
			if status, _ := refusal.Status.(runtime.GitHubProposalStatus); deref(status.Refused) != test.why {
				t.Errorf("status %+v, want %q", refusal.Status, test.why)
			}
			if len(h.writes()) != 0 {
				t.Errorf("wrote %v", h.writes())
			}
		})
	}
}
