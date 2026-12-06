package providers

import (
	"bytes"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"net/http"
	"slices"
	"strconv"
	"strings"
	"testing"
	"time"

	"github.com/joeseverino/severino-hq/controller/runtime"
)

// What a sweep of the GitHub repositories spends of the installation's hourly
// allowance, counted as GitHub counts it: the fake counts every answer under
// an installation token except /rate_limit, a GraphQL query and a 304.

// repositorySweep is one sweep's repository reading under HQ's plan, and how
// many requests GitHub counted against the installation for it.
func repositorySweep(t *testing.T, h *githubHarness, held ...runtime.GitHubRepositoryHeld) (runtime.KindReport, int) {
	t.Helper()
	return toldSweep(t, h, nil, held...)
}

// toldSweep is repositorySweep for a pass that reads each kind of subjects
// only in part (runtime.SweepRead).
func toldSweep(t *testing.T, h *githubHarness, subjects map[string][]string, held ...runtime.GitHubRepositoryHeld) (runtime.KindReport, int) {
	t.Helper()
	h.r.subjects = subjects
	snap, done := h.r.BeginSnapshot(t.Context())
	defer done()
	h.mu.Lock()
	before := h.counted
	h.mu.Unlock()
	controller := NewController(h.r, runtime.ControllerRegistry{GithubRepositories: runtime.GitHubRepositoriesPlan{Held: held}})
	report := controller.readKind(snap, h.r.readers[string(runtime.ResourceKindGitHubRepository)])
	h.mu.Lock()
	defer h.mu.Unlock()
	if spent := h.r.GitHubSpent(); spent != h.counted-before {
		t.Errorf("the controller counted %d requests, GitHub %d", spent, h.counted-before)
	}
	return report, h.counted - before
}

// heldAfter is the plan HQ sends after storing a report: each record read in
// full, with its fingerprint, not due.
func heldAfter(t *testing.T, report runtime.KindReport) []runtime.GitHubRepositoryHeld {
	t.Helper()
	held := []runtime.GitHubRepositoryHeld{}
	for _, record := range report.Records {
		read, ok := record.(GitHubRepositoryRecord)
		if !ok {
			t.Fatalf("a first read carried %+v", record)
		}
		if read.Fingerprint == "" || read.ReadAt == "" {
			t.Fatalf("%s was read without a fingerprint or a time: %+v", read.Repository, read)
		}
		held = append(held, runtime.GitHubRepositoryHeld{Repository: read.Repository, Fingerprint: read.Fingerprint})
	}
	return held
}

// carried is the repositories a report carries rather than reads.
func carried(report runtime.KindReport) []string {
	found := []string{}
	for _, record := range report.Records {
		if stub, ok := record.(githubCarried); ok && stub.Carried {
			found = append(found, stub.Repository)
		}
	}
	return found
}

func repositoryReads(h *githubHarness, repository string) int {
	reads := 0
	for _, call := range h.recorded() {
		if call.method == "GET" && strings.HasPrefix(call.path, "/repos/"+repository+"/") || call.path == "/repos/"+repository {
			reads++
		}
	}
	return reads
}

func TestASweepOfUnchangedRepositoriesSpendsNothingCounted(t *testing.T) {
	h := newGitHubHarness(t, withSecondRepository(githubRepositoryRoutes()), runtime.Environment{})
	first, full := repositorySweep(t, h)
	if !first.OK || len(first.Records) != 2 {
		t.Fatalf("first sweep %+v", first)
	}
	held := heldAfter(t, first)
	before := repositoryReads(h, "example/app") + repositoryReads(h, "example/other")
	report, spent := repositorySweep(t, h, held...)
	if got := carried(report); !report.OK || len(got) != 2 {
		t.Fatalf("an unchanged repository is carried: %+v", report)
	}
	if after := repositoryReads(h, "example/app") + repositoryReads(h, "example/other"); after != before {
		t.Errorf("an unchanged repository was read %d times", after-before)
	}
	// Listing what the installation covers is the one counted request left.
	if spent > 1 {
		t.Errorf("an unchanged sweep spent %d requests, a full one %d", spent, full)
	}
	t.Logf("two repositories: a full sweep spent %d counted requests, an unchanged one %d", full, spent)
}

func TestOnlyTheRepositoryThatChangedIsRead(t *testing.T) {
	h := newGitHubHarness(t, withSecondRepository(githubRepositoryRoutes()), runtime.Environment{})
	first, _ := repositorySweep(t, h)
	held := heldAfter(t, first)
	h.mu.Lock()
	h.nodes["example/other"] = strings.Replace(githubFakeNode, "aaaa0000", "bbbb0000", 1)
	h.mu.Unlock()
	app, other := repositoryReads(h, "example/app"), repositoryReads(h, "example/other")
	report, spent := repositorySweep(t, h, held...)
	if got := carried(report); len(got) != 1 || got[0] != "example/app" {
		t.Fatalf("the unchanged repository is carried and the changed one read: %v", got)
	}
	if repositoryReads(h, "example/app") != app || repositoryReads(h, "example/other") == other {
		t.Errorf("read the unchanged one %d times, the changed one %d", repositoryReads(h, "example/app")-app, repositoryReads(h, "example/other")-other)
	}
	t.Logf("one repository changed: the sweep spent %d counted requests", spent)
}

// An event's pass reads its repository in full, though the change query would
// say nothing moved, and carries the other unprobed.
func TestAnEventsPassReadsOnlyItsRepository(t *testing.T) {
	h := newGitHubHarness(t, withSecondRepository(githubRepositoryRoutes()), runtime.Environment{})
	first, _ := repositorySweep(t, h)
	held := heldAfter(t, first)
	app, other := repositoryReads(h, "example/app"), repositoryReads(h, "example/other")
	told := map[string][]string{string(runtime.ResourceKindGitHubRepository): {"example/other"}}
	report, spent := toldSweep(t, h, told, held...)
	if got := carried(report); !report.OK || len(got) != 1 || got[0] != "example/app" {
		t.Fatalf("the told repository is read and the other carried: %v %+v", got, report)
	}
	if repositoryReads(h, "example/app") != app || repositoryReads(h, "example/other") == other {
		t.Errorf("read the other %d times, the told one %d", repositoryReads(h, "example/app")-app, repositoryReads(h, "example/other")-other)
	}
	t.Logf("an event's pass of one repository spent %d counted requests", spent)
}

// manyRepositories is an installation covering count repositories, each
// answering as example/app does, named in the order the installation lists them.
func manyRepositories(count int) ([]string, map[string]string) {
	routes := githubRepositoryRoutes()
	names, listed := []string{}, []string{}
	for i := range count {
		name := "example/many-" + strconv.Itoa(i)
		names = append(names, name)
		listed = append(listed, `{"full_name":"`+name+`"}`)
		for key, body := range githubRepositoryRoutes() {
			if rest, ok := strings.CutPrefix(key, githubFakeAPI+" /repos/example/app"); ok {
				routes[githubFakeAPI+" /repos/"+name+rest] = body
			}
		}
	}
	routes[githubFakeAPI+" "+githubRepositoriesPage+"1"] = `{"total_count":` + strconv.Itoa(count) + `,"repositories":[` + strings.Join(listed, ",") + `]}`
	return names, routes
}

// A round where every repository fell due on HQ's clock at once, as the
// first after a quiet night is, reads the plan's first ones and carries the
// rest, still due, within its ceiling and with nothing refused.
func TestARoundWhereEveryRepositoryIsDueFitsItsCeiling(t *testing.T) {
	names, routes := manyRepositories(11)
	h := newGitHubHarness(t, routes, runtime.Environment{})
	var compact bytes.Buffer
	_ = json.Compact(&compact, []byte(githubFakeNode))
	digest := sha256.Sum256(compact.Bytes())
	held := []runtime.GitHubRepositoryHeld{}
	for _, name := range slices.Backward(names) {
		held = append(held, runtime.GitHubRepositoryHeld{Repository: name, Fingerprint: hex.EncodeToString(digest[:16]), Due: true})
	}
	report, spent := repositorySweep(t, h, held...)
	stood := carried(report)
	if !report.OK || len(report.RefusedParts) != 0 || spent >= githubSweepCeiling || len(stood) == len(names) || slices.Contains(stood, held[0].Repository) {
		t.Fatalf("spent %d, carried %v, refused %+v", spent, stood, report.RefusedParts)
	}
	t.Logf("%d of 11 due repositories read, %d counted requests", len(names)-len(stood), spent)
}

// limitReason is the words a read refused for the allowance says: until when,
// and that the last reading is kept.
const limitReason = "rate limited until 18:06 UTC, the last reading is kept"

func TestTheFuseStopsReadsUnderTheFloorAndSaysUntilWhen(t *testing.T) {
	h := newGitHubHarness(t, githubRepositoryRoutes(), runtime.Environment{})
	first, _ := repositorySweep(t, h)
	held := heldAfter(t, first)
	h.mu.Lock()
	h.remaining = githubFloor - 1
	h.nodes["example/app"] = strings.Replace(githubFakeNode, "aaaa0000", "bbbb0000", 1)
	h.mu.Unlock()
	reads := repositoryReads(h, "example/app")

	report, spent := repositorySweep(t, h, held...)
	if got := carried(report); !report.OK || len(got) != 1 {
		t.Fatalf("a held repository stands while the installation is low: %+v", report)
	}
	if spent > 1 || repositoryReads(h, "example/app") != reads {
		t.Errorf("under the floor the sweep spent %d and read the repository %d times", spent, repositoryReads(h, "example/app")-reads)
	}
	if len(report.RefusedParts) != 1 || !strings.Contains(report.RefusedParts[0].Reason, limitReason) || report.RefusedParts[0].Refusal == runtime.FailureClassPermission {
		t.Fatalf("the refusal says until when, and is no permission to grant: %+v", report.RefusedParts)
	}

	// With nothing held, the reading itself is refused, in the same words.
	fresh, _ := repositorySweep(t, h)
	if fresh.OK || !strings.Contains(string(fresh.Error), limitReason) || fresh.Refusal == runtime.RefusalPermission {
		t.Fatalf("refused for the limit: %+v", fresh)
	}
}

func TestTheFuseStopsASweepAtItsCeiling(t *testing.T) {
	_, routes := manyRepositories(8)
	h := newGitHubHarness(t, routes, runtime.Environment{})
	report, spent := repositorySweep(t, h)
	// A read already asked when the fuse trips still answers.
	if spent > githubSweepCeiling+githubReadConcurrency {
		t.Errorf("the sweep spent %d past its ceiling of %d", spent, githubSweepCeiling)
	}
	stopped := 0
	for _, refused := range report.RefusedParts {
		if strings.Contains(refused.Reason, "HQ's limit for one round") && strings.Contains(refused.Reason, "the last reading is kept") {
			stopped++
		}
	}
	if stopped == 0 {
		t.Fatalf("what the ceiling stopped says so: %+v", report.RefusedParts)
	}
}

// Wherever in a repository's read the ceiling trips, the repository is sent
// as fully read or not at all: a record missing a part the ceiling stopped
// would stand as read, and HQ's plan would rank it last the round after.
func TestTheCeilingNeverSendsARepositoryReadInPart(t *testing.T) {
	sweep := func(left int) (runtime.KindReport, int) {
		h := newGitHubHarness(t, githubRepositoryRoutes(), runtime.Environment{})
		h.refuse(githubFakeAPI, "/repos/example/app/releases/latest", 404)
		snap, done := h.r.BeginSnapshot(t.Context())
		defer done()
		ledger := h.r.githubSpend()
		ledger.mu.Lock()
		ledger.budget(7).spent = githubSweepCeiling - left
		ledger.mu.Unlock()
		report := NewController(h.r, runtime.ControllerRegistry{}).readKind(snap, h.r.readers[string(runtime.ResourceKindGitHubRepository)])
		return report, h.r.GitHubSpent() - (githubSweepCeiling - left)
	}
	whole, cost := sweep(githubSweepCeiling)
	refused := func(report runtime.KindReport) []runtime.ReadingPartName {
		parts := []runtime.ReadingPartName{}
		for _, part := range report.RefusedParts {
			parts = append(parts, part.Part)
		}
		return parts
	}
	for left := range cost {
		report, _ := sweep(left)
		if len(report.Records) > 0 && !slices.Equal(refused(report), refused(whole)) {
			t.Errorf("with %d of %d requests left, the repository was sent with parts refused: %v", left, cost, refused(report))
		}
	}
}

// A 403 or 429 GitHub gives for its rate limit is the limit, with when it
// lifts: never "the service answered 403", and never a permission to grant.
func TestARefusalForTheRateLimitIsNamedAsTheLimit(t *testing.T) {
	for _, c := range []struct {
		name    string
		status  int
		headers map[string]string
		body    string
		want    string
	}{
		{"primary", 403, map[string]string{"X-RateLimit-Remaining": "0", "X-RateLimit-Reset": strconv.Itoa(githubFakeReset)},
			`{"message":"API rate limit exceeded for installation ID 7."}`, "GitHub's hourly allowance for the app's installation is spent: " + limitReason},
		{"secondary", 429, map[string]string{"Retry-After": "60"},
			`{"message":"You have exceeded a secondary rate limit."}`, "rate limited until 17:47 UTC, the last reading is kept"},
	} {
		t.Run(c.name, func(t *testing.T) {
			h := newGitHubHarness(t, githubRepositoryRoutes(), runtime.Environment{})
			key := githubFakeAPI + " /repos/example/app"
			h.mu.Lock()
			h.status[key], h.headers[key] = c.status, c.headers
			h.mu.Unlock()
			h.routes[key] = c.body
			report, _ := repositorySweep(t, h)
			if report.OK || !strings.Contains(string(report.Error), c.want) || report.Refusal == runtime.RefusalPermission {
				t.Fatalf("got %+v, want %q", report, c.want)
			}
		})
	}
	// A 403 that is not for the limit is still a refusal of permission.
	h := newGitHubHarness(t, githubRepositoryRoutes(), runtime.Environment{})
	h.refuse(githubFakeAPI, "/repos/example/app", 403)
	if report, _ := repositorySweep(t, h); report.Refusal != runtime.RefusalPermission {
		t.Fatalf("%+v", report)
	}
}

// Every stop for an allowance, the controller's own or GitHub's, says so in
// a typed mark the worker reads, so a pass it ends is not a failure; a 403
// for anything else is not marked.
func TestEveryStopForAnAllowanceIsMarkedLimited(t *testing.T) {
	now := time.Unix(githubFakeReset-3600, 0).UTC()
	limited := func(err error) bool {
		refusal, ok := errors.AsType[*ProviderError](err)
		return ok && refusal.Limited
	}
	floor := &githubBudget{known: true, remaining: githubFloor - 1}
	floor.check(now)
	for name, refusal := range map[string]error{
		"the sweep's ceiling":      (&githubBudget{spent: githubSweepCeiling}).admit(true),
		"the floor left to others": floor.admit(false),
	} {
		if !limited(refusal) {
			t.Errorf("%s: %#v", name, refusal)
		}
	}
	secondary := githubRefusal(http.Header{"Retry-After": {"60"}}, &ProviderError{HTTPStatus: http.StatusTooManyRequests}, now)
	if !limited(secondary) {
		t.Errorf("GitHub's own limit: %#v", secondary)
	}
	refused := githubRefusal(http.Header{}, &ProviderError{HTTPStatus: http.StatusForbidden, Failure: runtime.FailureClassPermission}, now)
	if limited(refused) {
		t.Errorf("a refusal of permission is no limit: %#v", refused)
	}
}

// What one read of a repository spends of the installation's allowance as its
// open pull requests and their failing jobs grow, and what a second read
// spends once HQ holds the first: a pull request's checks are GraphQL's, and
// what HQ holds of a job that failed or of a settled head is not asked again.

// githubBudgetPulls is example/app with pulls open pull requests, each head
// failing failing jobs of one workflow's run, as GitHub's REST and GraphQL
// APIs answer them.
func githubBudgetPulls(h *githubHarness, pulls, failing int) {
	api := func(path string) string { return githubFakeAPI + " /repos/example/app" + path }
	listed, states := []string{}, []string{}
	h.mu.Lock()
	h.routes[api("/actions/runs?per_page=50")] = `{"workflow_runs":[{"id":2,"name":"CI","workflow_id":11,"status":"completed","conclusion":"success","event":"push","head_branch":"main","head_sha":"aaaa","created_at":"2030-01-02T00:00:00Z"},
		{"id":90,"name":"CI","workflow_id":11,"status":"completed","conclusion":"failure","event":"pull_request","head_branch":"feature","head_sha":"ffff","check_suite_id":900,"created_at":"2030-01-02T00:00:00Z"}]}`
	h.routes[api("/check-suites/900/check-runs?per_page=100")] = `{"check_runs":[]}`
	h.mu.Unlock()
	for i := range pulls {
		number, head := 100+i, fmt.Sprintf("%040x", 0xf000+i)
		listed = append(listed, fmt.Sprintf(`{"number":%d,"title":"Change %d","html_url":"https://github.com/example/app/pull/%d","user":{"login":"octo"},"draft":false,
			"created_at":"2030-01-01T00:00:00Z","updated_at":"2030-01-02T00:00:00Z","head":{"sha":"%s","ref":"change-%d","repo":{"full_name":"example/app"}},"base":{"sha":"dddd","ref":"main"},"labels":[]}`, number, i, number, head, i))
		runs := []string{`{"id":` + strconv.Itoa(9000+i) + `,"name":"build","status":"completed","conclusion":"success","started_at":"2030-01-01T00:00:00Z","check_suite":{"id":900}}`}
		contexts := []string{`{"__typename":"CheckRun","databaseId":` + strconv.Itoa(9000+i) + `,"name":"build","status":"COMPLETED","conclusion":"SUCCESS","startedAt":"2030-01-01T00:00:00Z","checkSuite":{"databaseId":900,"workflowRun":{"event":"pull_request","displayTitle":"Change"}}}`}
		for j := range failing {
			job := 10000 + 10*i + j
			runs = append(runs, fmt.Sprintf(`{"id":%d,"name":"test-%d","status":"completed","conclusion":"failure","started_at":"2030-01-01T00:00:00Z","check_suite":{"id":900}}`, job, j))
			contexts = append(contexts, fmt.Sprintf(`{"__typename":"CheckRun","databaseId":%d,"name":"test-%d","status":"COMPLETED","conclusion":"FAILURE","startedAt":"2030-01-01T00:00:00Z","checkSuite":{"databaseId":900,"workflowRun":{"event":"pull_request","displayTitle":"Change"}}}`, job, j))
			h.answer("/repos/example/app/actions/jobs/"+strconv.Itoa(job), fmt.Sprintf(`{"id":%d,"steps":[{"name":"Test","number":2,"conclusion":"failure"}]}`, job))
			h.stepLog(job, 2, githubLog("go test ./...", "##[error]Process completed with exit code 1."))
		}
		h.answer("/repos/example/app/commits/"+head+"/check-runs?per_page=100", `{"check_runs":[`+strings.Join(runs, ",")+`]}`)
		h.answer(fmt.Sprintf("/repos/example/app/code-scanning/alerts?ref=refs/pull/%d/merge&state=open&per_page=100", number), `[]`)
		states = append(states, fmt.Sprintf(`{"number":%d,"mergeStateStatus":"BLOCKED","reviewDecision":null,"statusCheckRollup":{"contexts":{"nodes":[%s]}}}`, number, strings.Join(contexts, ",")))
	}
	h.answer("/repos/example/app/pulls?state=open&per_page=30", `[`+strings.Join(listed, ",")+`]`)
	h.answer("/repos/example/app/pull_states", `{"data":{"repository":{"pullRequests":{"nodes":[`+strings.Join(states, ",")+`]}}}}`)
}

// githubBudgetRead is one pass that reads example/app in full, as an event
// about it asks, under the plan HQ sends, and what GitHub counted for it.
func githubBudgetRead(t *testing.T, h *githubHarness, plan string) (githubPass, int) {
	t.Helper()
	h.r.subjects = map[string][]string{string(runtime.ResourceKindGitHubRepository): {"example/app"}}
	if err := json.Unmarshal([]byte(plan), &h.r.Repositories); err != nil {
		t.Fatal(err)
	}
	ctx, done := h.r.BeginSnapshot(t.Context())
	defer done()
	h.mu.Lock()
	before := h.counted
	h.mu.Unlock()
	pass := h.r.githubRepositories(ctx)
	if pass.err != nil || len(pass.repositories) != 1 {
		t.Fatalf("pass %+v", pass)
	}
	h.mu.Lock()
	defer h.mu.Unlock()
	return pass, h.counted - before
}

// githubBudgetPlan is the plan HQ sends once it holds a pass's records, as
// github_repositories.plan derives it: each held pull request whose checks
// had settled with its head and code scanning counts, and each failure a job
// id names.
func githubBudgetPlan(t *testing.T, pass githubPass) string {
	t.Helper()
	records := func(of []any) []map[string]any {
		data, _ := json.Marshal(of)
		var found []map[string]any
		if err := json.Unmarshal(data, &found); err != nil {
			t.Fatal(err)
		}
		return found
	}
	failures := []any{}
	held := func(checks any) {
		named, _ := checks.(map[string]any)
		said, _ := named["failures"].(map[string]any)
		for _, failure := range said {
			if job, _ := failure.(map[string]any)["job"].(float64); job > 0 {
				failures = append(failures, failure)
			}
		}
	}
	repository := records(pass.repositories)[0]
	held(repository["checks"])
	for _, run := range records(pass.runs) {
		held(map[string]any{"failures": run["failures"]})
	}
	pulls := []any{}
	for _, pull := range records(pass.pulls) {
		held(pull["checks"])
		checks, _ := pull["checks"].(map[string]any)
		alerts, _ := pull["alerts"].(map[string]any)
		if counts, read := alerts[string(runtime.PartCodeScanning)]; read && checks != nil && checks["running"] == float64(0) {
			pulls = append(pulls, map[string]any{"number": pull["number"], "head": pull["head"], "check_runs": pull["check_runs"], "code_scanning": counts})
		}
	}
	plan, _ := json.Marshal(map[string]any{"held": []any{map[string]any{
		"repository": "example/app", "fingerprint": repository["fingerprint"], "due": false, "pulls": pulls, "failures": failures,
	}}})
	return string(plan)
}

// A read spends on what moved, not on how many pull requests are open: each
// stays under the round's ceiling, whatever its open pull requests and their
// failing jobs number, a job's why is asked once, and once HQ holds what
// the reads saw, a read spends what a repository with none does.
func TestARepositoryReadSpendsInProportionToWhatChanged(t *testing.T) {
	settled := map[[2]int]int{}
	for _, size := range [][2]int{{0, 0}, {10, 0}, {10, 1}, {30, 0}, {30, 1}, {30, 4}} {
		h := newGitHubHarness(t, githubRepositoryRoutes(), runtime.Environment{})
		githubBudgetPulls(h, size[0], size[1])
		plan, reads := `{"held":[]}`, []int{}
		for range 12 {
			pass, spent := githubBudgetRead(t, h, plan)
			if spent >= githubSweepCeiling {
				t.Errorf("%v: a read spent %d, the round's ceiling", size, spent)
			}
			reads, plan = append(reads, spent), githubBudgetPlan(t, pass)
		}
		settled[size] = reads[len(reads)-1]
		t.Logf("%d open pull requests, %d failing jobs each: reads spent %v", size[0], size[1], reads)
		if first := reads[0]; size[1] == 0 && first > settled[[2]int{0, 0}]+size[0] {
			t.Errorf("%v: a first read spent %d, more than a request for each pull request's alerts", size, first)
		}
	}
	for size, spent := range settled {
		if spent != settled[[2]int{0, 0}] {
			t.Errorf("%v: once HQ holds what was read, a read spent %d, a repository with no pull requests %d", size, spent, settled[[2]int{0, 0}])
		}
	}
}
