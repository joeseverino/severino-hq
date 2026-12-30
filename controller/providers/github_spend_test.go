package providers

import (
	"bytes"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"net/http"
	"net/url"
	"slices"
	"strconv"
	"strings"
	"sync"
	"testing"
	"testing/synctest"
	"time"

	"github.com/joeseverino/severino-hq/controller/runtime"
)

// What a sweep of the GitHub repositories spends of the installation's hourly
// allowance, counted as GitHub counts it: every answer under an installation
// token but the allowance's own and GraphQL's.

const appAt = "GET api.github.com/repos/example/app"

// covers has the installation cover these repositories, each answering as
// example/app does.
func (e *estate) covers(names ...string) {
	listed := []map[string]string{}
	for _, name := range names {
		listed = append(listed, map[string]string{"full_name": name})
		as := strings.NewReplacer("example/app", name, "example%2Fapp", url.QueryEscape(name))
		said := replies{}
		for request, answer := range e.answers {
			if strings.HasPrefix(request, appAt) || strings.HasPrefix(request, "POST api.github.com/graphql?") {
				said[as.Replace(request)] = []byte(as.Replace(string(answer)))
			}
		}
		e.say(said)
	}
	body, _ := json.Marshal(map[string]any{"total_count": len(names), "repositories": listed})
	e.say(replies{"GET api.github.com/installation/repositories?per_page=100&page=1": body})
}

// moved has a repository's default branch at another commit from now on.
func (e *estate) moved(name string) {
	e.say(replies{"state of " + name: bytes.Replace(e.answers["state of a repository"], []byte("aaaa0000"), []byte("bbbb0000"), 1)})
}

// reads is how many requests were asked of one repository.
func (e *estate) reads(repository string) int {
	return len(slices.DeleteFunc(e.requests(), func(request string) bool {
		return request != "GET api.github.com/repos/"+repository && !strings.HasPrefix(request, "GET api.github.com/repos/"+repository+"/")
	}))
}

// repositories is one sweep's repository reading under what HQ holds, and how
// many requests GitHub counted against the installation for it.
func (e *estate) repositories(c *Controller, held ...runtime.GitHubRepositoryHeld) (runtime.KindReport, int) {
	e.t.Helper()
	e.plan.GithubRepositories.Held = held
	before := e.spent()
	snap, done := c.BeginSnapshot(e.t.Context(), e.plan)
	defer done()
	report := c.readKind(snap, c.readers[string(runtime.ResourceKindGitHubRepository)])
	spent := e.spent() - before
	if counted := c.GitHubSpent(); counted != spent {
		e.t.Errorf("the controller counted %d requests, GitHub %d", counted, spent)
	}
	return report, spent
}

// heldAfter is the plan HQ sends after storing a report: each record read in
// full, with its fingerprint, not due.
func heldAfter(report runtime.KindReport) []runtime.GitHubRepositoryHeld {
	held := []runtime.GitHubRepositoryHeld{}
	for _, record := range report.Records {
		if read, whole := record.(runtime.GitHubRepositoryRecord); whole && !read.Carried {
			held = append(held, runtime.GitHubRepositoryHeld{Repository: read.Repository, Fingerprint: read.Fingerprint})
		}
	}
	return held
}

// carried is the repositories a report carries rather than reads.
func carried(report runtime.KindReport) []string {
	found := []string{}
	for _, record := range report.Records {
		if said := asJSON(record).(map[string]any); said["carried"] == true {
			found = append(found, said["repository"].(string))
		}
	}
	return found
}

// A sweep reads the repositories GitHub says moved since HQ's last reading,
// or the ones an event named, and carries the rest at no request of theirs.
func TestASweepReadsOnlyTheRepositoriesThatMoved(t *testing.T) {
	const app, other = "example/app", "example/other"
	for _, test := range []struct {
		name    string
		since   func(*estate, *Controller)
		carried []string
	}{
		{"nothing moved", func(*estate, *Controller) {}, []string{app, other}},
		{"one moved", func(e *estate, _ *Controller) { e.moved(other) }, []string{app}},
		{"an event's pass, whatever GitHub says moved", func(_ *estate, c *Controller) {
			c.subjects = map[string][]string{string(runtime.ResourceKindGitHubRepository): {other}}
		}, []string{app}},
	} {
		t.Run(test.name, func(t *testing.T) {
			e := newEstate(t)
			e.covers(app, other)
			c := e.controller()
			first, _ := e.repositories(c)
			held := heldAfter(first)
			if !first.OK || len(held) != 2 || held[0].Fingerprint == "" {
				t.Fatalf("first sweep %+v", first)
			}
			test.since(e, c)
			before := map[string]int{app: e.reads(app), other: e.reads(other)}
			report, spent := e.repositories(c, held...)
			if got := carried(report); !report.OK || !slices.Equal(got, test.carried) {
				t.Fatalf("carried %v of %+v", got, report)
			}
			for name, reads := range before {
				if stood := slices.Contains(test.carried, name); (e.reads(name) == reads) != stood {
					t.Errorf("%s was read %d times", name, e.reads(name)-reads)
				}
			}
			// Listing what the installation covers is the one counted request left.
			if len(test.carried) == 2 && spent > 1 {
				t.Errorf("an unchanged sweep spent %d requests", spent)
			}
		})
	}
}

// many is an estate whose installation covers this many repositories.
func many(t *testing.T, count int) (*estate, []string) {
	names := []string{}
	for i := range count {
		names = append(names, "example/many-"+strconv.Itoa(i))
	}
	e := newEstate(t)
	e.covers(names...)
	e.plan.OptedIn, e.plan.DependencyUpdates = nil, runtime.DependencyUpdatesPlan{}
	return e, names
}

// A round where every repository fell due on HQ's clock at once, as the
// first after a quiet night is, reads the plan's first ones and carries the
// rest, still due, within its ceiling and with nothing refused.
func TestARoundWhereEveryRepositoryIsDueFitsItsCeiling(t *testing.T) {
	e, names := many(t, 11)
	var state bytes.Buffer
	_ = json.Compact(&state, e.answers["state of a repository"])
	digest := sha256.Sum256(state.Bytes())
	held := []runtime.GitHubRepositoryHeld{}
	for _, name := range slices.Backward(names) {
		held = append(held, runtime.GitHubRepositoryHeld{Repository: name, Fingerprint: hex.EncodeToString(digest[:16]), Due: true})
	}
	report, spent := e.repositories(e.controller(), held...)
	stood := carried(report)
	if !report.OK || len(report.RefusedParts) != 0 || spent >= githubSweepCeiling || len(stood) == 0 || len(stood) == len(names) || slices.Contains(stood, held[0].Repository) {
		t.Fatalf("spent %d, carried %v, refused %+v", spent, stood, report.RefusedParts)
	}
	if left := slices.Sorted(slices.Values(report.LeftUnread)); !slices.Equal(left, slices.Sorted(slices.Values(stood))) {
		t.Errorf("HQ is told %v were left unread, of %v", left, stood)
	}
}

// limitReason is the words a read refused for the allowance says: until when,
// and that the last reading is kept.
const limitReason = "rate limited until 18:06 UTC, the last reading is kept"

// limitLifts is that moment as the report carries it for HQ to read again at.
var limitLifts = time.Unix(githubReset, 0).UTC()

func TestTheFuseStopsReadsUnderTheFloorAndSaysUntilWhen(t *testing.T) {
	e := newEstate(t)
	c := e.controller()
	first, _ := e.repositories(c)
	e.left = e.spent() + githubFloor - 1
	e.moved("example/app")
	reads := e.reads("example/app")

	report, spent := e.repositories(c, heldAfter(first)...)
	if !report.OK || len(carried(report)) != 1 || spent > 1 || e.reads("example/app") != reads {
		t.Fatalf("a held repository stands while the installation is low: spent %d, %+v", spent, report)
	}
	if len(report.RefusedParts) != 1 || !strings.Contains(report.RefusedParts[0].Reason, limitReason) || report.RefusedParts[0].Refusal == runtime.FailureClassPermission {
		t.Fatalf("the refusal says until when, and is no permission to grant: %+v", report.RefusedParts)
	}

	if !slices.Equal(report.LeftUnread, []string{"example/app"}) || !report.RefusedParts[0].RetryAt.Equal(limitLifts) {
		t.Errorf("it is left for the hour's reset: %+v", report)
	}

	// With nothing held, the reading itself is refused, in the same words.
	fresh, _ := e.repositories(c)
	if fresh.OK || !fresh.RetryAt.Equal(limitLifts) || !strings.Contains(fresh.Error, limitReason) || fresh.Refusal == runtime.RefusalPermission {
		t.Fatalf("refused for the limit: %+v", fresh)
	}
}

// A round whose repositories spend past the ceiling stops them alone: it says
// so, still reads the kinds after them, and an operation after it still
// writes. What it stopped is read first the round after.
func TestARoundSpentAtItsCeilingStopsTheRepositoriesAlone(t *testing.T) {
	e, _ := many(t, 8)
	c := e.controller()
	snap, done := c.BeginSnapshot(t.Context(), e.plan)
	defer done()
	found, err := c.Inventory(snap, runtime.SweepRead{Kinds: []runtime.ResourceKind{
		runtime.ResourceKindGitHubOpenPullRequest, runtime.ResourceKindGitHubProfile, runtime.ResourceKindGitHubRepository,
	}})
	if err != nil {
		t.Fatal(err)
	}
	// A read already asked when the fuse trips still answers.
	if spent := e.spent(); spent < githubSweepCeiling || spent > githubSweepCeiling+githubReadConcurrency+githubProfileCost() {
		t.Errorf("the round spent %d, its ceiling %d", spent, githubSweepCeiling)
	}
	if profile := found[string(runtime.ResourceKindGitHubProfile)]; !profile.OK || profile.Carried || len(profile.RefusedParts) != 0 {
		t.Errorf("the profile was not read: %+v", profile)
	}
	first := found[string(runtime.ResourceKindGitHubRepository)]
	stopped := []string{}
	for _, refused := range first.RefusedParts {
		if strings.Contains(refused.Reason, "HQ's limit for one round") && strings.Contains(refused.Reason, "the last reading is kept") {
			stopped = append(stopped, refused.Scope)
		}
	}
	held := heldAfter(first)
	if len(stopped) == 0 || len(held) == 0 || !slices.Equal(first.LeftUnread, stopped) {
		t.Fatalf("some were read whole, and what the ceiling stopped says so: %+v", first)
	}

	before := len(e.requests())
	e.say(replies{appAt + "/deployments?sha=aaaa&environment=web-01&per_page=20": []byte(`[]`), "POST api.github.com/repos/example/app/deployments": []byte(`{"$status":201,"$body":{"id":43}}`),
		"POST api.github.com/repos/example/app/deployments/43/statuses": []byte(`{"$status":201,"$body":{}}`)})
	if _, err := c.githubDeploy(t.Context(), runtime.GitHubDeploymentSpec{Repository: "example/app", Environment: "web-01", Sha: "aaaa", Run: "1", State: "success"}, nil); err != nil || len(e.wrote(before)) != 2 {
		t.Errorf("an operation after the round was stopped by its ceiling: %v", err)
	}

	// HQ holds what the first round read, and each of those has moved again:
	// none is read again while one the ceiling stopped still waits.
	for _, record := range held {
		e.moved(record.Repository)
	}
	second, _ := e.repositories(c, held...)
	read := heldAfter(second)
	was := func(name string) bool {
		return slices.ContainsFunc(read, func(held runtime.GitHubRepositoryHeld) bool { return held.Repository == name })
	}
	if waiting := slices.DeleteFunc(stopped, was); len(waiting) > 0 && slices.ContainsFunc(held, func(record runtime.GitHubRepositoryHeld) bool { return was(record.Repository) }) {
		t.Errorf("%v, stopped by the first round's ceiling, waited again behind %v", waiting, read)
	}
}

// Wherever in a repository's read the ceiling trips, the repository is sent
// as fully read or not at all: a record missing a part the ceiling stopped
// would stand as read, and HQ's plan would rank it last the round after.
func TestTheCeilingNeverSendsARepositoryReadInPart(t *testing.T) {
	sweep := func(left int) (runtime.KindReport, int) {
		e := newEstate(t)
		c := e.controller()
		snap, done := c.BeginSnapshot(t.Context(), e.plan)
		defer done()
		ledger := c.githubSpend()
		ledger.mu.Lock()
		ledger.budget(7).spent = githubSweepCeiling - left
		ledger.mu.Unlock()
		return c.readKind(snap, c.readers[string(runtime.ResourceKindGitHubRepository)]), c.GitHubSpent() - (githubSweepCeiling - left)
	}
	_, cost := sweep(githubSweepCeiling)
	for left := range cost {
		if report, _ := sweep(left); len(heldAfter(report)) > 0 && len(report.RefusedParts) > 0 {
			t.Errorf("with %d of %d requests left, the repository was sent with parts refused: %v", left, cost, report.RefusedParts)
		}
	}
}

// A repository's reads run beside each other, never more at once than HQ
// means GitHub to see, and none is asked once GitHub has said to stop.
func TestAReadAsksFewAtOnceAndNothingAfterALimit(t *testing.T) {
	for _, limits := range []bool{false, true} {
		synctest.Test(t, func(t *testing.T) {
			e := newEstate(t)
			if limits {
				e.say(replies{appAt + "/rules/branches/main": []byte(`{"$status":429,"$headers":{"Retry-After":"60"}}`)})
			}
			c := e.controller()
			var mu sync.Mutex
			under, most, after, stopped := 0, 0, 0, time.Time{}
			e.live = func(ask asked) (answered, bool, error) {
				if !ask.spends() {
					return answered{}, false, nil
				}
				mu.Lock()
				under++
				most = max(most, under)
				if !stopped.IsZero() && time.Now().After(stopped) {
					after++
				}
				mu.Unlock()
				time.Sleep(time.Second)
				mu.Lock()
				defer mu.Unlock()
				under--
				if limits && strings.HasPrefix(ask.request, appAt+"/rules/") {
					stopped = time.Now()
				}
				return answered{}, false, nil
			}
			report, _ := e.repositories(c)
			if most < 2 || most > githubAtOnce {
				t.Errorf("%d requests were under way at once, of the %d HQ means", most, githubAtOnce)
			}
			if whole := len(heldAfter(report)) == 1; whole == limits || stopped.IsZero() == limits || after != 0 {
				t.Errorf("limited %t: read whole %t, and asked %d times after the limit", limits, whole, after)
			}
		})
	}
}

// A 403 or 429 GitHub gives for its rate limit is the limit, with when it
// lifts: never a refusal of the request, and never a permission to grant.
func TestARefusalForTheRateLimitIsNamedAsTheLimit(t *testing.T) {
	for want, answer := range map[string]string{
		"GitHub's hourly allowance for the app's installation is spent: " + limitReason: `{"$status":403,"$headers":{"X-RateLimit-Remaining":"0"},"$body":{"message":"API rate limit exceeded for installation ID 7."}}`,
		"rate limited until 17:47 UTC, the last reading is kept":                        `{"$status":429,"$headers":{"Retry-After":"60"},"$body":{"message":"You have exceeded a secondary rate limit."}}`,
	} {
		e := newEstate(t, replies{appAt: []byte(answer)})
		if report, _ := e.repositories(e.controller()); report.OK || !strings.Contains(report.Error, want) || report.Refusal == runtime.RefusalPermission {
			t.Errorf("got %+v, want %q", report, want)
		}
	}
}

// Every stop for an allowance, the controller's own or GitHub's, says so in
// a typed mark the worker reads, so a pass it ends is not a failure; a 403
// for anything else is not marked.
func TestEveryStopForAnAllowanceIsMarkedLimited(t *testing.T) {
	now := time.Unix(githubReset-3600, 0).UTC()
	floor := &githubBudget{known: true, remaining: githubFloor - 1}
	floor.check(now)
	for name, test := range map[string]struct {
		err     error
		limited bool
	}{
		"the sweep's ceiling":      {(&githubBudget{spent: githubSweepCeiling}).admit(true), true},
		"the floor left to others": {floor.admit(false), true},
		"GitHub's own limit":       {githubRefusal(http.Header{"Retry-After": {"60"}}, &ProviderError{HTTPStatus: http.StatusTooManyRequests}, now), true},
		"a permission":             {githubRefusal(http.Header{}, &ProviderError{HTTPStatus: http.StatusForbidden, Failure: runtime.FailureClassPermission}, now), false},
	} {
		if refusal, _ := errors.AsType[*ProviderError](test.err); refusal == nil || refusal.Limited != test.limited {
			t.Errorf("%s: %#v", name, test.err)
		}
	}
}

// opened is example/app with this many open pull requests, each head failing
// failing jobs of one workflow's run, as GitHub's REST and GraphQL APIs
// answer them: Renovate's updates while they pass, since a failing one has its
// comments read each time.
func (e *estate) opened(pulls, failing int) {
	listed, states, branch := []string{}, []string{}, "change"
	if failing == 0 {
		branch = string(runtime.GitHubPullBranchUpdate) + "change"
	}
	said := replies{
		appAt + "/actions/runs?per_page=50": []byte(`{"workflow_runs":[{"id":2,"name":"CI","workflow_id":11,"status":"completed","conclusion":"success","event":"push","head_branch":"main","head_sha":"aaaa","created_at":"2030-01-02T00:00:00Z"},
			{"id":90,"name":"CI","workflow_id":11,"status":"completed","conclusion":"failure","event":"pull_request","head_branch":"feature","head_sha":"ffff","check_suite_id":900,"created_at":"2030-01-02T00:00:00Z"}]}`),
		appAt + "/check-suites/900/check-runs?per_page=100": []byte(`{"check_runs":[]}`),
	}
	for i := range pulls {
		number, head := 100+i, fmt.Sprintf("%040x", 0xf000+i)
		listed = append(listed, fmt.Sprintf(`{"number":%d,"title":"Change","user":{"login":"octo"},"created_at":"2030-01-01T00:00:00Z","updated_at":"2030-01-02T00:00:00Z","head":{"sha":%q,"ref":"%s-%d","repo":{"full_name":"example/app"}},"base":{"sha":"dddd","ref":"main"},"labels":[]}`, number, head, branch, i))
		check := func(job int, name, conclusion string) string {
			return fmt.Sprintf(`{"__typename":"CheckRun","databaseId":%d,"name":%q,"status":"COMPLETED","conclusion":%q,"startedAt":"2030-01-01T00:00:00Z","checkSuite":{"databaseId":900,"workflowRun":{"event":"pull_request","displayTitle":"Change"}}}`, job, name, conclusion)
		}
		contexts := []string{check(9000+i, "build", "SUCCESS")}
		for j := range failing {
			job := 10000 + 10*i + j
			contexts = append(contexts, check(job, fmt.Sprintf("test-%d", j), "FAILURE"))
			said[appAt+"/actions/jobs/"+strconv.Itoa(job)] = fmt.Appendf(nil, `{"id":%d,"steps":[{"name":"Test","number":2,"conclusion":"failure"}]}`, job)
			said[appAt+"/actions/jobs/"+strconv.Itoa(job)+"/steps/2/logs"] = e.answers[appAt+"/actions/jobs/61/steps/2/logs"]
		}
		said[fmt.Sprintf(appAt+"/code-scanning/alerts?ref=refs/pull/%d/merge&state=open&per_page=100", number)] = []byte(`[]`)
		states = append(states, fmt.Sprintf(`{"number":%d,"mergeStateStatus":"BLOCKED","reviewDecision":null,"changedFiles":1,"files":{"nodes":[{"path":"README.md"}]},"statusCheckRollup":{"contexts":{"nodes":[%s]}}}`, number, strings.Join(contexts, ",")))
	}
	said[appAt+"/pulls?state=open&per_page=30"] = []byte(`[` + strings.Join(listed, ",") + `]`)
	said["POST api.github.com/graphql?pulls=example/app"] = []byte(`{"data":{"repository":{"pullRequests":{"nodes":[` + strings.Join(states, ",") + `]}}}}`)
	e.say(said)
}

// pass is one pass that reads example/app in full, as an event about it asks,
// under the plan HQ sends once it holds the pass before, and what GitHub
// counted for it.
func (e *estate) pass(c *Controller, before *githubPass) (*githubPass, int) {
	e.t.Helper()
	c.subjects = map[string][]string{string(runtime.ResourceKindGitHubRepository): {"example/app"}}
	if err := json.Unmarshal([]byte(planned(before)), &e.plan.GithubRepositories); err != nil {
		e.t.Fatal(err)
	}
	snap, done := c.BeginSnapshot(e.t.Context(), e.plan)
	defer done()
	spent := e.spent()
	pass := c.githubRepositories(snap)
	if pass.err != nil || len(pass.repositories) != 1 {
		e.t.Fatalf("pass %+v", pass)
	}
	return &pass, e.spent() - spent
}

// planned is the plan HQ sends once it holds a pass's records, as
// github_repositories.plan derives it: each completed run that did not time
// out, each release, the layout of a head whose apps it read, each held pull
// request whose checks had settled with its head and code scanning counts,
// and each failure a job id names. Its moments are spelled as HQ stores them,
// never as GitHub sent them.
func planned(pass *githubPass) string {
	if pass == nil {
		return `{"held":[]}`
	}
	held := runtime.GitHubRepositoryHeld{Repository: "example/app"}
	named := func(failures map[string]runtime.JobFailure) {
		for _, failure := range failures {
			if failure.Job > 0 {
				held.Failures = append(held.Failures, failure)
			}
		}
	}
	repository := pass.repositories[0]
	held.Fingerprint = repository.Fingerprint
	held.Releases, _ = recast[[]runtime.GitHubReleaseHeld](repository.Deployments)
	if len(repository.Compose) > 0 {
		held.Apps = &runtime.GitHubAppsHeld{Head: repository.Head.Sha, Compose: repository.Compose, ComposeImages: repository.ComposeImages, CaddyFolders: *repository.CaddyFolders, Firewalls: *repository.Firewalls, History: repository.History}
	}
	named(repository.Failures)
	for _, run := range pass.runs {
		named(run.Failures)
		if run.Status == "completed" && run.UpdatedAt != "" && run.Conclusion != "timed_out" {
			held.Runs = append(held.Runs, runtime.GitHubRunHeld{ID: run.ID, UpdatedAt: run.UpdatedAt})
		}
	}
	for _, pull := range pass.pulls {
		named(pull.Failures)
		if counts, read := pull.Alerts[string(runtime.PartCodeScanning)]; read && checksEnded(pull.CheckRuns) {
			held.Pulls = append(held.Pulls, runtime.GitHubPullHeld{Number: pull.Number, Head: pull.Head, CheckRuns: pull.CheckRuns, CodeScanning: counts})
		}
	}
	plan, _ := json.Marshal(runtime.GitHubRepositoriesPlan{Held: []runtime.GitHubRepositoryHeld{held}})
	return strings.ReplaceAll(string(plan), `Z"`, `+00:00"`)
}

// settled is the estate once HQ holds what it answers of example/app and reads
// it in full again: as it is, then with its updates left to another.
func settled(t *testing.T) []*estate {
	updated, plain := newEstate(t), newEstate(t)
	c := updated.controller()
	snap, done := c.BeginSnapshot(t.Context(), updated.plan)
	defer done()
	pass := c.githubRepositories(snap)
	for _, e := range []*estate{updated, plain} {
		e.plans([]byte(`{"github_repositories":` + planned(&pass) + `}`))
		e.plan.GithubRepositories.Held[0].Fingerprint = ""
	}
	plain.plan.OptedIn = []string{"example/shared"}
	return []*estate{updated, plain}
}

// A read spends on what moved, not on how many pull requests are open: each
// stays under the round's ceiling, whatever its open pull requests and their
// failing jobs number, a job's why is asked once, and once HQ holds what
// the reads saw, a read spends what a repository with none does.
func TestARepositoryReadSpendsInProportionToWhatChanged(t *testing.T) {
	first, settled := map[[2]int]int{}, map[[2]int]int{}
	for _, size := range [][2]int{{0, 0}, {30, 0}, {30, 1}, {30, 4}} {
		e := newEstate(t)
		e.opened(size[0], size[1])
		c := e.controller()
		var pass *githubPass
		for i := range 12 {
			read, spent := e.pass(c, pass)
			if spent >= githubSweepCeiling {
				t.Errorf("%v: a read spent %d, the round's ceiling", size, spent)
			}
			if i == 0 {
				first[size] = spent
			}
			before := settled[[2]int{0, 0}]
			if pass, settled[size] = read, spent; spent == before {
				break
			}
		}
		if settled[size] != settled[[2]int{0, 0}] {
			t.Errorf("%v: once HQ holds what was read, a read spent %d, a repository with no pull requests %d", size, settled[size], settled[[2]int{0, 0}])
		}
	}
	if alerts := first[[2]int{30, 0}] - first[[2]int{0, 0}]; alerts > 30 {
		t.Errorf("a first read of 30 pull requests spent %d more, over a request for each one's alerts", alerts)
	}
}

// What GitHub keeps as it was written is asked for once: a completed run's
// jobs, a job's why, a release's commit, pull request and approver, and the
// files a commit fixes. Handed back what it reported, a read says the same,
// with a completed run left for HQ to fill. What changed since is read again.
func TestARepositoryIsNeverAskedAgainForWhatHQHolds(t *testing.T) {
	kept := []string{"/check-suites/60/check-runs", "/actions/jobs/61", "/actions/runs/3/approvals", "/commits"}
	e := newEstate(t)
	c := e.controller()
	first, _ := e.pass(c, nil)
	again := func(held func(*runtime.GitHubRepositoryHeld)) ([]string, *githubPass) {
		if err := json.Unmarshal([]byte(planned(first)), &e.plan.GithubRepositories); err != nil {
			t.Fatal(err)
		}
		held(&e.plan.GithubRepositories.Held[0])
		before := len(e.requests())
		snap, done := c.BeginSnapshot(t.Context(), e.plan)
		defer done()
		pass := c.githubRepositories(snap)
		asked := []string{}
		for _, request := range e.requests()[before:] {
			at, _, _ := strings.Cut(strings.TrimPrefix(request, appAt), "?")
			if slices.Contains(kept, at) && !strings.HasSuffix(request, "ref=eeee") && !strings.HasSuffix(request, "ref=dddd") {
				asked = append(asked, at)
			}
		}
		return slices.Compact(slices.Sorted(slices.Values(asked))), &pass
	}
	same, pass := again(func(*runtime.GitHubRepositoryHeld) {})
	for i, run := range first.runs {
		if run.Status == "completed" {
			first.runs[i].Jobs, first.runs[i].Failures, first.runs[i].Kept = nil, nil, true
		}
	}
	pass.repositories[0].ReadAt = first.repositories[0].ReadAt
	if at := lacks("", asJSON([]any{first.repositories, first.runs, first.pulls}), asJSON([]any{pass.repositories, pass.runs, pass.pulls})); at != "" || len(same) != 0 {
		t.Errorf("asked again for %v: %s", same, at)
	}
	for _, test := range []struct {
		name string
		held func(*runtime.GitHubRepositoryHeld)
		asks []string
	}{
		{"a release still waiting for its approver", func(held *runtime.GitHubRepositoryHeld) {
			for i := range held.Releases {
				held.Releases[i].ApprovedBy = nil
			}
		}, []string{"/actions/runs/3/approvals"}},
		{"a release decided with no approver", func(held *runtime.GitHubRepositoryHeld) {
			for i := range held.Releases {
				held.Releases[i].ApprovedBy = new("")
			}
		}, nil},
		{"a run that ran again", func(held *runtime.GitHubRepositoryHeld) {
			for i := range held.Runs {
				held.Runs[i].UpdatedAt = "2030-01-06T00:00:00Z"
			}
		}, []string{"/check-suites/60/check-runs"}},
	} {
		if asked, _ := again(test.held); !slices.Equal(asked, test.asks) {
			t.Errorf("%s: asked %v, want %v", test.name, asked, test.asks)
		}
	}

	// A read GitHub failed one app's file for leaves no layout held.
	e.say(replies{"POST api.github.com/graphql?compose=example/app": []byte(`{"$status":500}`)})
	if cut, _ := e.pass(c, nil); len(cut.repositories[0].Compose) != 0 {
		t.Errorf("a layout a failed read cut short was reported: %v", cut.repositories[0].Compose)
	}
}

// allowance is what one sweep of the repositories reports the installation's
// hour to be, beside them.
func (e *estate) allowance(c *Controller) runtime.GitHubAllowanceRecord {
	e.t.Helper()
	snap, done := c.BeginSnapshot(e.t.Context(), e.plan)
	defer done()
	found, err := c.Inventory(snap, runtime.SweepRead{Kinds: []runtime.ResourceKind{runtime.ResourceKindGitHubRepository}})
	report := found[string(runtime.ResourceKindGitHubAllowance)]
	if err != nil || !report.OK || len(report.Records) != 1 {
		e.t.Fatalf("a sweep of the repositories reports the installation's hour: %+v, %v", report, err)
	}
	return report.Records[0].(runtime.GitHubAllowanceRecord)
}

// A sweep reports where the hour stood and what it spent, so what GitHub
// counted beyond it by the next is exactly what others spent. One that asked
// nothing reports no hour, never one that reads as nothing spent.
func TestOthersSpendIsWhatGitHubCountedBeyondTheSweeps(t *testing.T) {
	e := newEstate(t)
	c := e.controller()
	if records, err := c.githubAllowances(t.Context()); err != nil || len(records) != 0 {
		t.Fatalf("a sweep that read nothing reported %+v, %v", records, err)
	}
	first := e.allowance(c)
	want := runtime.GitHubAllowanceRecord{
		ConnectionRef: "hq-app", Installation: 7, Account: "example", Limit: 5000, Used: 1000, Remaining: 4000, Spent: e.spent(),
		ResetsAt: time.Unix(githubReset, 0).UTC().Format(time.RFC3339), StartedAt: estateNow.UTC().Format(time.RFC3339),
	}
	if first != want || first.Spent == 0 {
		t.Errorf("the sweep reported\n%+v\nGitHub counted\n%+v", first, want)
	}
	const others = 37
	e.left -= others
	second := e.allowance(c)
	if got := second.Used - (first.Used + first.Spent); got != others {
		t.Errorf("others spent %d between the sweeps; their records say %d", others, got)
	}
	if third := e.allowance(c); third.Used != second.Used+second.Spent {
		t.Errorf("nothing else spent between the sweeps; their records say %d", third.Used-(second.Used+second.Spent))
	}
}
