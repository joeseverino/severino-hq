package providers

import (
	"maps"
	"slices"
	"strings"
	"testing"

	"github.com/joeseverino/severino-hq/controller/runtime"
)

// githubInstallation is one item of GET /app/installations, in the shape
// GitHub's description gives installation.
const githubInstallation = `{"id":7,"account":{"login":"example","id":1,"type":"User"},"repository_selection":"selected",` +
	`"access_tokens_url":"https://api.github.com/app/installations/7/access_tokens","repositories_url":"https://api.github.com/installation/repositories",` +
	`"html_url":"https://github.com/settings/installations/7","app_id":3,"app_slug":"example-hq","target_id":1,"target_type":"User",` +
	`"permissions":{"metadata":"read","contents":"write","merge_queues":"read","deployments":"read"},"events":["push"],` +
	`"created_at":"2030-01-01T00:00:00Z","updated_at":"2030-01-01T00:00:00Z","single_file_name":null}`

// The installation reading is each installation's account, the repositories
// it lets the App reach and every permission it grants, the ones no token
// request names included; its repositories are listed under a token that
// reads metadata alone.
func TestTheInstallationReadingSaysWhatEachInstallationGrants(t *testing.T) {
	h := newGitHubHarness(t, map[string]string{
		githubFakeAPI + " " + githubInstallationsPage + "1": `[` + githubInstallation + `]`,
		githubFakeAPI + " " + githubRepositoriesPage + "1":  `{"total_count":2,"repositories":[{"full_name":"example/web"},{"full_name":"example/app"}]}`,
	}, runtime.Environment{})
	report := NewController(h.r, runtime.ControllerRegistry{}).readKind(t.Context(), h.r.readers[string(runtime.ResourceKindGitHubInstallation)])
	if !report.OK || len(report.Records) != 1 {
		t.Fatalf("report %+v", report)
	}
	record := report.Records[0].(runtime.GitHubInstallationRecord)
	if record.Installation != 7 || record.Account != "example" || record.App != "example-hq" || record.Selection != "selected" ||
		record.URL != "https://github.com/settings/installations/7" {
		t.Errorf("record %+v", record)
	}
	if !slices.Equal(record.Repositories, []string{"example/app", "example/web"}) {
		t.Errorf("repositories %v", record.Repositories)
	}
	if want := map[string]string{"metadata": "read", "contents": "write", "merge_queues": "read", "deployments": "read"}; !maps.Equal(record.Permissions, want) {
		t.Errorf("permissions %v", record.Permissions)
	}
	for _, call := range h.recorded() {
		if strings.HasSuffix(call.path, "/access_tokens") && !maps.Equal(call.body["permissions"].(map[string]any), map[string]any{"metadata": "read"}) {
			t.Errorf("a token asked for %v", call.body["permissions"])
		}
	}
}
