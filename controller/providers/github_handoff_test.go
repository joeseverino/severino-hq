package providers

import (
	"encoding/json"
	"io/fs"
	"maps"
	"os"
	"path/filepath"
	"slices"
	"strings"
	"testing"

	"github.com/joeseverino/severino-hq/controller/providers/githubapi"
	"github.com/joeseverino/severino-hq/controller/runtime"
)

const exampleGrant = `{"name":"example-pull","repositories":["example/notes"],"permissions":{"contents":"read","metadata":"read"}}`

// due is an estate told of a run and a grant that are due, the App on two
// accounts.
func due(t *testing.T, grants string, owners ...runtime.DependencyUpdatesOwner) *estate {
	e := newEstate(t, replies{
		"GET api.github.com/app/installations?per_page=100&page=1": []byte(`[{"id":7,"account":{"login":"example"}},{"id":8,"account":{"login":"Example-Org"}}]`),
		"held github.dependency_run":                               []byte(`null`),
		"held grants":                                              []byte(grants),
	})
	e.declared.DependencyUpdates = runtime.DependencyUpdatesPlan{Due: len(owners) > 0, Owners: owners}
	return e
}

// handed is each run the pass left for root, by its file, with the grant its
// token was minted under and where. Only root's side of the mount reads one.
func (e *estate) handed() map[string]map[string]any {
	found := map[string]map[string]any{}
	if e.env.Out == "" {
		return found
	}
	files, _ := filepath.Glob(filepath.Join(e.env.Out, "*.json"))
	for _, file := range files {
		info, _ := os.Lstat(file)
		if info.Mode() != fs.FileMode(0o600) {
			e.t.Errorf("%s is %v", file, info.Mode())
		}
		data, _ := os.ReadFile(file)
		var handoff struct {
			Version int              `json:"version"`
			Runs    []map[string]any `json:"runs"`
		}
		if err := json.Unmarshal(data, &handoff); err != nil || handoff.Version != 1 {
			e.t.Errorf("%s: %v %v", file, handoff, err)
		}
		for _, run := range handoff.Runs {
			grant := strings.TrimPrefix(run["token"].(string), githubToken)
			var held githubapi.AppsCreateInstallationAccessTokenJSONBody
			_ = json.Unmarshal([]byte(grant), &held)
			for _, ask := range e.asked {
				if ask.sent == grant {
					run["minted"] = ask.request
				}
			}
			run["scope"], run["permissions"] = held.Repositories, held.Permissions
			delete(run, "token")
			found[strings.TrimSuffix(filepath.Base(file), ".json")+" "+run["owner"].(string)] = run
		}
	}
	return found
}

// A due pass hands root one token for each owner of the dependency run and
// for each grant it names: on that owner's installation, for exactly the
// repositories and permissions declared, in a file only the controller's
// account reads, with the branches Renovate is to open.
func TestEachGrantIsMintedForExactlyWhatItDeclares(t *testing.T) {
	e := due(t, `{"records":[`+exampleGrant+`],"refused":""}`,
		runtime.DependencyUpdatesOwner{Owner: "example", Repositories: []string{"example/app"}, Branches: []string{"renovate/example-app-2.x"}},
		runtime.DependencyUpdatesOwner{Owner: "example-org", Repositories: []string{"example-org/site", "example-org/tool"}})
	c := e.controller()
	c.HandOffGrants(t.Context())
	report := c.readKind(t.Context(), c.readers[string(runtime.ResourceKindGitHubDependencyRun)])
	if failed := c.Commands.StepFailures(); len(failed) != 0 || !report.OK || len(report.RefusedParts) != 0 {
		t.Fatalf("failed %+v, report %+v", failed, report)
	}
	if at := lacks("records", []any{map[string]any{"owner": "example", "outcome": "handed_off", "exit_code": nil}, map[string]any{"owner": "example-org", "outcome": "handed_off"}}, asJSON(report.Records)); at != "" {
		t.Error(at)
	}
	on := func(installation string) string {
		return "POST api.github.com/app/installations/" + installation + "/access_tokens"
	}
	run := func(owner, installation string, scope []string, repositories, branches []any, permissions githubapi.AppPermissions) any {
		return asJSON(map[string]any{"owner": owner, "minted": on(installation), "scope": scope, "repositories": repositories, "branches": branches, "permissions": permissions, "expires_at": "2030-01-01T00:00:00Z"})
	}
	want := map[string]any{
		"example-pull example":           run("example", "7", []string{"notes"}, []any{"example/notes"}, []any{}, githubapi.AppPermissions{Contents: "read", Metadata: "read"}),
		"dependency-updates example":     run("example", "7", []string{"app"}, []any{"example/app"}, []any{"renovate/example-app-2.x"}, githubRenovate),
		"dependency-updates example-org": run("example-org", "8", []string{"site", "tool"}, []any{"example-org/site", "example-org/tool"}, []any{}, githubRenovate),
	}
	if got, _ := asJSON(e.handed()).(map[string]any); len(got) != len(want) || lacks("handed", any(want), any(got)) != "" {
		t.Errorf("%s of %v", lacks("handed", any(want), any(got)), got)
	}
}

// What may not be handed off is refused before anything is minted: a grant
// list that is not root's, a grant or a plan naming what this controller
// would not mint, and a pass with nowhere to hand one to.
func TestARefusedHandOffMintsNothing(t *testing.T) {
	grant := func(from, to string) *estate {
		return due(t, `{"records":[`+strings.Replace(exampleGrant, from, to, 1)+`],"refused":""}`)
	}
	planned := func(owner string, branches []string, repositories ...string) *estate {
		return due(t, `null`, runtime.DependencyUpdatesOwner{Owner: owner, Repositories: repositories, Branches: branches})
	}
	nowhere := planned("example", nil, "example/app")
	nowhere.env.Out = ""
	for name, test := range map[string]struct {
		e       *estate
		carried bool
	}{
		"root's refusal":                     {e: due(t, `{"records":[],"refused":"root could not"}`), carried: true},
		"an unknown key":                     {e: grant(`"name"`, `"path":"/etc/shadow","name"`), carried: true},
		"the dependency run's name":          {e: grant("example-pull", "dependency-updates"), carried: true},
		"a name that is a path":              {e: grant("example-pull", "../pull"), carried: true},
		"two accounts in one token":          {e: grant(`["example/notes"]`, `["example/notes","example-org/notes"]`), carried: true},
		"a permission GitHub has not":        {e: grant(`"contents"`, `"everything"`), carried: true},
		"a repository of another owner":      {e: planned("example", nil, "example-org/site")},
		"a repository that is a path":        {e: planned("example", nil, "example/app/extra")},
		"an owner that is no login":          {e: planned("Example!", nil, "Example!/app")},
		"a name HQ would not take back":      {e: planned("Example", nil, "Example/app")},
		"an owner of nothing":                {e: planned("example", nil)},
		"branches across two repositories":   {e: planned("example", []string{"renovate/app-2.x"}, "example/app", "example/tool")},
		"a branch Renovate does not name":    {e: planned("example", []string{"renovate/../main"}, "example/app")},
		"a pass with nowhere to hand one to": {e: nowhere, carried: true},
	} {
		c := test.e.controller()
		c.HandOffGrants(t.Context())
		report := c.readKind(t.Context(), c.readers[string(runtime.ResourceKindGitHubDependencyRun)])
		failed := c.Commands.StepFailures()
		if told := len(failed) == 1 && failed[0].Subject == "hq-app"; told != (test.carried && test.e != nowhere) || report.OK != test.carried || report.Carried != test.carried || (len(report.LeftUnread) == 1) != (test.e == nowhere) {
			t.Errorf("%s: failed %+v, report %+v", name, failed, report)
		}
		if minted := slices.ContainsFunc(test.e.requests(), func(request string) bool { return strings.Contains(request, "/access_tokens") }); minted || len(test.e.handed()) != 0 {
			t.Errorf("%s: asked %v, handed off %v", name, test.e.requests(), test.e.handed())
		}
	}
}

// An account the App is not installed on costs its own token alone, in words
// that say so: a step for a grant, a refused part for the dependency run.
func TestAnAccountTheAppIsNotInstalledOnIsRefusedAlone(t *testing.T) {
	const uncovered = "GET api.github.com/repos/example/notes/installation"
	e := due(t, `{"records":[`+exampleGrant+`],"refused":""}`)
	e.say(replies{
		// GitHub's answers when a token names a repository the installation does not cover.
		"POST api.github.com/app/installations/7/access_tokens": []byte(`{"$status":422,"$body":{"message":"There is at least one repository that does not exist or is not accessible to the parent installation.","status":"422"}}`),
		uncovered: []byte(`{"$status":404,"$body":{"message":"Not Found","status":"404"}}`),
	})
	c := e.controller()
	c.HandOffGrants(t.Context())
	if failed := c.Commands.StepFailures(); len(failed) != 1 || failed[0].Step != "github.grant:example-pull" || failed[0].Subject != "hq-app" || failed[0].Reason != "the GitHub App is not installed on example/notes" {
		t.Errorf("failed %+v", failed)
	}

	e = due(t, `null`, runtime.DependencyUpdatesOwner{Owner: "example", Repositories: []string{"example/app"}}, runtime.DependencyUpdatesOwner{Owner: "example-gone", Repositories: []string{"example-gone/app"}})
	report := e.read(runtime.ResourceKindGitHubDependencyRun)
	if refused := report.RefusedParts; len(refused) != 1 || refused[0].Scope != "example-gone" || refused[0].Part != runtime.PartWhole || !strings.Contains(refused[0].Reason, "the GitHub App is not installed on example-gone") {
		t.Errorf("refused %+v", refused)
	}
	if handed := slices.Collect(maps.Keys(e.handed())); len(report.Records) != 1 || !slices.Equal(handed, []string{"dependency-updates example"}) {
		t.Errorf("handed off %v, report %+v", handed, report)
	}
}

// Root's result is the reading once, when it is newer than the latest run HQ
// holds. One that does not read is refused beside a due run, which is still
// handed off, since only root's next run replaces it.
func TestTheRunResultIsReadOnceItIsNews(t *testing.T) {
	const result = `{"records":[{"owner":"example","repositories":["example/app"],"exit_code":0,"outcome":"ok","started_at":"2030-01-02T03:00:00Z","finished_at":"2030-01-02T03:20:00Z",
		"branches":[{"repository":"example/app","branch":"renovate/example-app-2.x","result":"pr-created","pull_request":52,"upgrades":[]}]}],"refused":""}`
	for _, test := range []struct {
		name, document, held string
		due                  bool
		outcomes             []any
		refused              int
	}{
		{"newer than HQ's", result, "2030-01-02T02:59:00+00:00", false, []any{"ok"}, 0},
		{"the one HQ holds", result, "2030-01-02T03:00:00Z", false, []any{}, 0},
		{"none yet", `null`, "", false, []any{}, 0},
		{"one that does not read, beside a due run", `{`, "", true, []any{"handed_off"}, 1},
	} {
		e := newEstate(t, replies{"held github.dependency_run": []byte(test.document)})
		e.declared.DependencyUpdates.Due, e.declared.DependencyUpdates.LastStartedAt = test.due, test.held
		report := e.read(runtime.ResourceKindGitHubDependencyRun)
		outcomes := []any{}
		for _, record := range report.Records {
			outcomes = append(outcomes, asJSON(record).(map[string]any)["outcome"])
		}
		if !report.OK || !slices.Equal(outcomes, test.outcomes) || report.Carried != (len(outcomes) == 0) || len(report.RefusedParts) != test.refused {
			t.Errorf("%s: %+v", test.name, report)
		}
	}
}
