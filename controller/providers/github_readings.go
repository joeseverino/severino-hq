package providers

import (
	"cmp"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"net/http"
	"slices"
	"strconv"
	"strings"
	"sync"
	"time"

	"github.com/joeseverino/severino-hq/controller/api"
	"github.com/joeseverino/severino-hq/controller/providers/githubapi"
	"github.com/joeseverino/severino-hq/controller/runtime"
)

// What the GitHub App reads about each repository its installations cover:
// one record per repository, every call under a token scoped to that
// repository alone with read permissions only.

// githubRead is every permission a reading's token carries; the app may hold
// more, and a reading asks for none of it.
var githubRead = githubapi.AppPermissions{
	Metadata:             githubapi.AppPermissionsMetadataRead,
	Contents:             githubapi.AppPermissionsContentsRead,
	Checks:               githubapi.AppPermissionsChecksRead,
	Issues:               githubapi.AppPermissionsIssuesRead,
	PullRequests:         githubapi.AppPermissionsPullRequestsRead,
	Actions:              githubapi.AppPermissionsActionsRead,
	Deployments:          githubapi.AppPermissionsDeploymentsRead,
	SecurityEvents:       githubapi.AppPermissionsSecurityEventsRead,
	VulnerabilityAlerts:  githubapi.AppPermissionsVulnerabilityAlertsRead,
	SecretScanningAlerts: githubapi.AppPermissionsSecretScanningAlertsRead,
	Administration:       githubapi.AppPermissionsAdministrationRead,
	Packages:             githubapi.AppPermissionsPackagesRead,
	ActionsVariables:     githubapi.AppPermissionsActionsVariablesRead,
}

// githubReadConcurrency is how many repositories are read at once: each is a
// couple of dozen requests under a token of its own.
const githubReadConcurrency = 4

// githubProduction is the environment whose deployments are releases, as
// Deploy records them (.github/workflows/deploy.yml): a record keeps the
// last githubReleasesKept of it, and the newest deployment of any other.
const githubProduction = "production"

// Page sizes, each the number of items a record keeps or reads.
const (
	githubRunsPage        = 50
	githubPullsPage       = 30
	githubDeploymentsPage = 20
	githubStatusesPage    = 10
	githubReleasesKept    = 10
	githubListPage        = 100
	githubArtifactsKept   = 20
	githubTagsPage        = 1000
)

var (
	// The conclusions that fail a check, as HQ declares them.
	githubFailed  = nameSet(api.MustWords("GitHubFailingConclusion", "enum"))
	githubRunning = map[string]bool{"queued": true, "in_progress": true, "requested": true, "pending": true, "waiting": true}
)

// GitHubRepositoryRecord is one repository as the app's read-only token sees it.
// A nil part is one refused; HQ's record says which.
type GitHubRepositoryRecord struct {
	ConnectionRef string       `json:"connection_ref"`
	Repository    string       `json:"repository"`
	Private       bool         `json:"private"`
	Archived      bool         `json:"archived"`
	URL           string       `json:"url"`
	DefaultBranch string       `json:"default_branch"`
	PushedAt      string       `json:"pushed_at"`
	Head          GitHubHead   `json:"head"`
	Checks        GitHubChecks `json:"checks"`
	// PullRequestChecks is the check names the newest pull request runs.
	PullRequestChecks []string                                   `json:"pull_request_checks"`
	Waiting           []GitHubWaitingRun                         `json:"waiting"`
	Release           *GitHubRelease                             `json:"release"`
	Deployments       []GitHubDeployment                         `json:"deployments"`
	Alerts            map[runtime.ReadingPartName]map[string]int `json:"alerts"`
	DependabotAlerts  []GitHubDependabotAlert                    `json:"dependabot_alerts"`
	Artifacts         []GitHubArtifact                           `json:"artifacts"`
	Rules             *GitHubRules                               `json:"rules"`
	Environments      []GitHubEnvironment                        `json:"environments"`
	Runners           []GitHubRunner                             `json:"runners"`
	Images            []GitHubImage                              `json:"images"`
	Access            *GitHubAccess                              `json:"access"`
	Variables         []string                                   `json:"variables"`
	Pins              []GitHubPin                                `json:"pins"`
	CalledWorkflows   []string                                   `json:"called_workflows"`
	// Compose is each app's Compose files on the default branch, read for a
	// repository opted in to updates (github_compose.go).
	Compose []string `json:"compose"`
	// Updater is the login HQ's dependency update run opens its pull
	// requests as: the App's bot (githubBot).
	Updater string `json:"updater"`
	// ComposeImages is each service's image those files pin at the head.
	ComposeImages []GitHubComposeImage `json:"compose_images"`
	// Builds is each app built on its host and the revisions that build what
	// the head does.
	Builds []GitHubBuild `json:"builds"`
	// Fingerprint is what GitHub's change query answered before the read,
	// hashed, and ReadAt when the read was made: what HQ's plan sends back.
	Fingerprint string `json:"fingerprint"`
	ReadAt      string `json:"read_at"`
	// Carried is false on a record read; a carried repository is sent as
	// githubCarried, which names only itself.
	Carried bool `json:"carried"`
}

type GitHubHead struct {
	SHA     string `json:"sha"`
	Message string `json:"message"`
	Author  string `json:"author"`
	Date    string `json:"date"`
	URL     string `json:"url"`
}

// GitHubOpenPullRequestRecord is one open pull request, read in the same
// pass as its repository and carried with it.
type GitHubOpenPullRequestRecord struct {
	ConnectionRef string   `json:"connection_ref"`
	Repository    string   `json:"repository"`
	Number        int      `json:"number"`
	Title         string   `json:"title"`
	URL           string   `json:"url"`
	Author        string   `json:"author"`
	Draft         bool     `json:"draft"`
	CreatedAt     string   `json:"created_at"`
	UpdatedAt     string   `json:"updated_at"`
	Head          string   `json:"head"`
	Base          string   `json:"base"`
	Branch        string   `json:"branch"`
	BaseBranch    string   `json:"base_branch"`
	Labels        []string `json:"labels"`
	// HeadRepository is the repository its head branch lives in, as
	// owner/name: another repository's for a fork, "" once the fork is gone.
	HeadRepository string `json:"head_repository"`
	// Checks is the head commit's checks, as CheckRuns are, nil for no head
	// or where that part is refused. Files is what it
	// changes (one page of githubPullFilesPage), ChangedFiles how many files
	// GitHub says it changes, and Apps the images it moves, read for an
	// update's pull request (its branch an update's, isUpdateBranch) and nil or
	// 0 for any other; Apps is read in a repository opted in to updates.
	Checks       *GitHubChecks     `json:"checks"`
	Files        []GitHubPullFile  `json:"files"`
	ChangedFiles int               `json:"changed_files"`
	Apps         []GitHubAppChange `json:"apps"`
	// ArtifactProblem is what the updater's run said it could not update
	// (githubArtifactProblem), read for an update's pull request whose
	// checks fail.
	ArtifactProblem []string `json:"artifact_problem,omitempty"`
	// Alerts is the open code scanning alerts on its merge ref by severity
	// (pullAlerts), nil where they were not read.
	Alerts map[runtime.ReadingPartName]map[string]int `json:"alerts,omitempty"`
	// MergeableState, ReviewState and CheckRuns are what GitHub's GraphQL
	// says of it (github_pulls.go), left empty where that part is refused.
	MergeableState string           `json:"mergeable_state"`
	ReviewState    string           `json:"review_state"`
	CheckRuns      []GitHubCheckRun `json:"check_runs"`
	// Carried is false on a record read; a carried repository is sent as
	// githubCarried.
	Carried bool `json:"carried"`
}

// GitHubCheckRun is one check as its last run stands, in GitHub's words,
// lower-cased: a workflow run's job, another app's check, or a commit status.
type GitHubCheckRun struct {
	Name       string `json:"name"`
	Status     string `json:"status"`
	Conclusion string `json:"conclusion"`
	// When it started and finished, and its page, where GitHub says them.
	StartedAt   string `json:"started_at,omitempty"`
	CompletedAt string `json:"completed_at,omitempty"`
	URL         string `json:"url,omitempty"`
}

// GitHubWorkflowRunRecord is a github.workflow_run record: one workflow's
// newest run on one branch, and its jobs, read in the same pass as its
// repository and carried with it.
type GitHubWorkflowRunRecord struct {
	ConnectionRef string `json:"connection_ref"`
	Repository    string `json:"repository"`
	GitHubRun
	Jobs []GitHubCheckRun `json:"jobs"`
	// Failures is why each failing job failed, by its name (githubFailure).
	Failures map[string]GitHubFailure `json:"failures,omitempty"`
	Carried  bool                     `json:"carried"`
	// Kept is a completed run HQ's plan holds at the same updated_at, sent
	// without its jobs for HQ to fill from its record.
	Kept bool `json:"kept,omitempty"`
}

// githubRunBranchesKept is the most branches besides the default one whose
// runs a repository's read keeps: the ones run most lately, each a check-runs
// call for its jobs.
const githubRunBranchesKept = 10

// GitHubPullFile is one file a pull request changes, and App the app whose
// directory holds it (appDirectory), "" for a file outside every app's.
type GitHubPullFile struct {
	Path      string `json:"path"`
	Status    string `json:"status"`
	Additions int    `json:"additions"`
	Deletions int    `json:"deletions"`
	App       string `json:"app"`
}

// isUpdateBranch is whether a pull request is opened from one of the
// branches HQ's app updates come from: Renovate's, and HQ's own proposals.
func isUpdateBranch(branch string) bool {
	return slices.ContainsFunc([]runtime.GitHubPullBranch{runtime.GitHubPullBranchUpdate, runtime.GitHubPullBranchProposal}, func(prefix runtime.GitHubPullBranch) bool {
		return strings.HasPrefix(branch, string(prefix))
	})
}

// githubPullFilesPage is the one page of files an update's read keeps.
const githubPullFilesPage = 100

type GitHubRun struct {
	ID         int    `json:"id"`
	Name       string `json:"name"`
	Status     string `json:"status"`
	Conclusion string `json:"conclusion"`
	Event      string `json:"event"`
	Branch     string `json:"branch"`
	SHA        string `json:"sha"`
	URL        string `json:"url"`
	CreatedAt  string `json:"created_at"`
	UpdatedAt  string `json:"updated_at"`
}

// GitHubWaitingRun is a run held for a person's approval, and the
// environments it waits on.
type GitHubWaitingRun struct {
	GitHubRun
	Environments []string `json:"environments"`
}

type GitHubRelease struct {
	Tag         string `json:"tag"`
	URL         string `json:"url"`
	PublishedAt string `json:"published_at"`
}

type GitHubArtifact struct {
	Name      string `json:"name"`
	ExpiresAt string `json:"expires_at"`
	SHA       string `json:"sha"`
}

// githubPass is one read of every repository the installations cover, and
// the records of each kind it is read as: a sweep reads it once, whichever of
// the kinds asks first (cached), and each kind reports its share.
type githubPass struct {
	repositories, runs, pulls []any
	refused                   []runtime.RefusedPart
	err                       error
}

// githubPassReaders are the kinds a repository's read is reported as, each
// with the refused parts that are its own: a repository refused whole is
// refused for every kind, and a part for the kind whose records it fills.
func (r *Registry) githubPassReaders() {
	share := func(kind runtime.ResourceKind, records func(githubPass) []any, owns func(runtime.ReadingPartName) bool) {
		r.leftover(kind, func(ctx context.Context) ([]any, error) {
			pass, _ := cached(ctx, "github.pass", func() (githubPass, error) { return r.githubRepositories(ctx), nil })
			if ledger, _ := ctx.Value(refusalKey{}).(*refusals); ledger != nil {
				ledger.mu.Lock()
				for _, refused := range pass.refused {
					if refused.Part == runtime.PartWhole || owns(refused.Part) {
						ledger.entries = append(ledger.entries, refused)
					}
				}
				ledger.mu.Unlock()
			}
			if pass.err != nil {
				return nil, pass.err
			}
			return records(pass), nil
		})
	}
	share(runtime.ResourceKindGitHubRepository, func(pass githubPass) []any { return pass.repositories },
		func(part runtime.ReadingPartName) bool { return part != runtime.PartPullStates })
	share(runtime.ResourceKindGitHubWorkflowRun, func(pass githubPass) []any { return pass.runs },
		func(runtime.ReadingPartName) bool { return false })
	share(runtime.ResourceKindGitHubOpenPullRequest, func(pass githubPass) []any { return pass.pulls },
		func(part runtime.ReadingPartName) bool { return part == runtime.PartPullStates })
}

// githubRepositories reads every repository the installations cover, a few at
// once, each in full only when GitHub's change query says it moved since the
// record HQ holds, or HQ's clock says its full read is due; the rest are
// carried, as one record of each kind that names only it. A repository that
// cannot be read is refused alone, and carried where HQ holds it; every
// repository refused is a refused read.
func (r *Registry) githubRepositories(ctx context.Context) githubPass {
	ledger := &refusals{}
	ctx = context.WithValue(ctx, refusalKey{}, ledger)
	pass := r.githubRead(ctx)
	pass.refused = ledger.entries
	return pass
}

func (r *Registry) githubRead(ctx context.Context) githubPass {
	c, err := r.githubConnection("")
	if err != nil {
		return githubPass{err: err}
	}
	names, err := r.githubInstallationRepositories(ctx, c)
	if err != nil {
		return githubPass{err: err}
	}
	held := map[string]runtime.GitHubRepositoryHeld{}
	order := map[string]int{}
	for i, repository := range r.Repositories.Held {
		held[repository.Repository], order[repository.Repository] = repository, i
	}
	// A pass an event asked for reads in full the repositories it names, and
	// any HQ holds no record of, and carries the rest unprobed.
	asked, told := r.subjects[string(runtime.ResourceKindGitHubRepository)]
	reads := func(name string) bool { _, isHeld := held[name]; return !isHeld || slices.Contains(asked, name) }
	probed := names
	if told {
		probed = slices.DeleteFunc(slices.Clone(names), func(name string) bool { return !reads(name) })
	}
	// A query that failed leaves every repository unknown, so each is read
	// in full, as far as the fuse allows.
	fingerprints, _ := r.githubFingerprints(ctx, c, probed)
	updater := sync.OnceValues(func() (string, error) { return r.githubBot(ctx, c) })
	records := make([]*githubRepositoryRead, len(names))
	failures := make([]error, len(names))
	// A read takes from HQ's plan what it holds that cannot have moved, the
	// plan leaving out what an event told of since; one only HQ's clock asked
	// for reads every pull request's alerts afresh. It is stamped as it
	// starts, so an event that arrives during it is one HQ's next plan takes.
	read := func(i int, due bool) {
		if failures[i] = ctx.Err(); failures[i] != nil {
			return
		}
		g := r.githubRepository(ctx, c, names[i])
		g.updater = updater
		g.holding(held[names[i]], due)
		readAt := r.Now().UTC().Format(time.RFC3339)
		found, err := g.read(ctx)
		found.record.Fingerprint, found.record.ReadAt = fingerprints[names[i]], readAt
		records[i], failures[i] = &found, err
	}
	moved, due := []int{}, []int{}
	for i, name := range names {
		if told {
			if reads(name) {
				moved = append(moved, i)
			}
			continue
		}
		standing, isHeld := held[name]
		if fingerprint := fingerprints[name]; !isHeld || fingerprint == "" || fingerprint != standing.Fingerprint {
			moved = append(moved, i)
			continue
		}
		if standing.Due {
			due = append(due, i)
		}
	}
	// Each is read in the plan's order, which is read longest ago first, and
	// one HQ holds no record of before any: what the ceiling stopped last
	// round is still moved, and now leads, so no repository waits behind the
	// same busy ones round after round. The ceiling trips on whichever request
	// crosses it, so the order holds only where a read shares the round with
	// none ranked well behind it: they go in waves of githubReadConcurrency,
	// each starting once the one before it has ended, and every one HQ holds
	// no record of ends before any it holds starts.
	byPlan := func(a, b int) int {
		rank := func(i int) int {
			if at, isHeld := order[names[i]]; isHeld {
				return at
			}
			return -1
		}
		return cmp.Compare(rank(a), rank(b))
	}
	slices.SortStableFunc(moved, byPlan)
	unknown := slices.IndexFunc(moved, func(i int) bool { _, isHeld := held[names[i]]; return isHeld })
	if unknown < 0 {
		unknown = len(moved)
	}
	for _, tier := range [][]int{moved[:unknown], moved[unknown:]} {
		for wave := range slices.Chunk(tier, githubReadConcurrency) {
			var group sync.WaitGroup
			for _, i := range wave {
				group.Go(func() { read(i, false) })
			}
			group.Wait()
		}
	}
	// One unchanged but due is read after what moved, one at a time, while the
	// round has spent under half its ceiling; the rest stay carried and due.
	slices.SortFunc(due, byPlan)
	for _, i := range due {
		if r.GitHubSpent() >= githubWaitsPast {
			break
		}
		read(i, true)
	}
	if err := ctx.Err(); err != nil {
		return githubPass{err: err}
	}
	pass := githubPass{repositories: []any{}, runs: []any{}, pulls: []any{}}
	carry := func(name string) {
		carried := githubCarried{ConnectionRef: c.ref, Repository: name, Carried: true}
		pass.repositories, pass.runs, pass.pulls = append(pass.repositories, carried), append(pass.runs, carried), append(pass.pulls, carried)
	}
	var refused []error
	for i, name := range names {
		switch {
		case failures[i] != nil:
			refuse(ctx, runtime.PartWhole, c.ref, name, failures[i])
			if _, isHeld := held[name]; isHeld {
				carry(name)
				continue
			}
			refused = append(refused, failures[i])
		case records[i] == nil:
			carry(name)
		default:
			pass.repositories = append(pass.repositories, records[i].record)
			for _, run := range records[i].runs {
				pass.runs = append(pass.runs, run)
			}
			for _, pull := range records[i].pulls {
				pass.pulls = append(pass.pulls, pull)
			}
		}
	}
	if len(names) > 0 && len(refused) == len(names) {
		return githubPass{err: fmt.Errorf("every repository refused its reading: %w", refused[0])}
	}
	return pass
}

// githubCarried is a repository sent in place of its record: HQ keeps the one
// it holds.
type githubCarried struct {
	ConnectionRef string `json:"connection_ref"`
	Repository    string `json:"repository"`
	Carried       bool   `json:"carried"`
}

// githubRepository is one repository being read, through a client under a
// token for it alone that holds githubRead.
type githubRepository struct {
	r           *Registry
	c           githubConnection
	name        string
	owner, repo string
	api         *githubapi.ClientWithResponses
	// archived is what GitHub said of the repository, which leaves its parts unread.
	archived bool
	// stopped is the spent allowance that refused one of its parts: the read
	// is refused whole, so HQ's last reading is kept and the plan, ranking it
	// by that reading, leads the next round with it.
	stopped error
	// updater is githubBot, read once: a sweep shares one across every
	// repository it reads.
	updater func() (string, error)
	// token is the one api sends, for a request outside the generated client.
	token string
	// checksAt is each commit's check runs and suitesAt each check suite's,
	// read once in a repository's read.
	checksAt map[string][]githubapi.CheckRun
	suitesAt map[int][]githubapi.CheckRun
	// failed is why each failing check run failed, by its id, read once: a
	// pull request's head and its branch's runs share their jobs, and what
	// HQ holds is never read again.
	failed map[int]GitHubFailure
	// alerted is each open pull request HQ holds the code scanning alerts of,
	// by its number.
	alerted map[int]runtime.GitHubPullHeld
	// What GitHub keeps as it was written, as HQ holds it: each completed
	// run by its id, each release by its commit, and the Compose layout with
	// the head it was read at.
	ran      map[int]runtime.GitHubRunHeld
	released map[string]runtime.GitHubReleaseHeld
	laidOut  runtime.GitHubAppsHeld
}

// holding takes what HQ holds of the repository that a read need not ask
// again: every failure of a job, what GitHub keeps as it was written (a
// completed run's jobs, a release's commit and approver, the Compose layout
// at a head), and, for a read that was not only due, each pull request's
// alerts. GitHub ties a conditional request's ETag to the token that was
// answered (https://github.com/orgs/community/discussions/75228,
// https://github.com/github/docs/issues/34689), and each pass mints its own,
// so HQ's own record is what spares a second request.
func (g *githubRepository) holding(held runtime.GitHubRepositoryHeld, due bool) {
	failures, _ := recast[[]GitHubFailure](held.Failures)
	g.failed = map[int]GitHubFailure{}
	for _, failure := range failures {
		g.failed[failure.Job] = failure
	}
	g.ran, g.released, g.laidOut = map[int]runtime.GitHubRunHeld{}, map[string]runtime.GitHubReleaseHeld{}, held.Apps
	for _, run := range held.Runs {
		g.ran[run.ID] = run
	}
	for _, release := range held.Releases {
		g.released[release.Sha] = release
	}
	if !due {
		g.alerted = map[int]runtime.GitHubPullHeld{}
		for _, pull := range held.Pulls {
			g.alerted[pull.Number] = pull
		}
	}
}

// recast is a value of a type the bridge contract generates as the reading's
// own type that names the same JSON.
func recast[T any](from any) (T, error) {
	var found T
	data, err := json.Marshal(from)
	if err == nil {
		err = json.Unmarshal(data, &found)
	}
	return found, err
}

// sameInstant is whether two RFC 3339 times, GitHub's and HQ's spelling of
// it, name one instant; never for one that does not parse.
func sameInstant(a, b string) bool {
	at, errA := time.Parse(time.RFC3339, a)
	bt, errB := time.Parse(time.RFC3339, b)
	return errA == nil && errB == nil && at.Equal(bt)
}

// githubRepositoryRead is what one repository's read reports: its record, its
// workflows' runs and its open pull requests.
type githubRepositoryRead struct {
	record GitHubRepositoryRecord
	runs   []GitHubWorkflowRunRecord
	pulls  []GitHubOpenPullRequestRecord
}

func (r *Registry) githubRepository(ctx context.Context, c githubConnection, name string) *githubRepository {
	g := &githubRepository{r: r, c: c, name: name, updater: sync.OnceValues(func() (string, error) { return r.githubBot(ctx, c) })}
	var err error
	if g.owner, g.repo, err = githubRepositoryName(name); err != nil {
		g.api = r.githubClient("", false, err)
	} else {
		g.token, err = r.githubToken(ctx, c, []string{name}, githubRead)
		g.api = r.githubClient(g.token, true, err)
	}
	return g
}

// part reads one refusable part: what it read, or ok false with the refusal
// reported. An archived repository's parts are not read: GitHub keeps it
// read-only and scans it no more, and HQ measures nothing of it. A spent
// allowance ends the read, as on any other call (stopped).
func part[T any](ctx context.Context, g *githubRepository, name runtime.ReadingPartName, read func() (T, error)) (T, bool) {
	var zero T
	if g.archived || g.stopped != nil {
		return zero, false
	}
	found, err := read()
	if limited, ok := errors.AsType[*ProviderError](err); ok && limited.Limited {
		g.stopped = err
		return zero, false
	}
	if err != nil {
		refuse(ctx, name, g.c.ref, g.name, asRepositoryRefusal(err))
		return zero, false
	}
	return found, true
}

// asRepositoryRefusal: every read runs under a token minted with all of
// githubRead, and GitHub mints none for a permission the installation lacks,
// so a 403 is a feature the repository does not offer, never a permission to grant.
// A part is read from a repository the token already reached, so its 404 is the
// same: GitHub answers a feature that is off (code scanning never set up) as not found.
// GitHub's own words say which (a plan without it, a setting left off), kept
// as its cause. It is unoffered: a fact about the repository, not a failed read.
func asRepositoryRefusal(err error) error {
	failure, _, _ := runtime.Classify(err)
	answered, _ := errors.AsType[*ProviderError](err)
	if failure != runtime.FailureClassPermission && (answered == nil || answered.HTTPStatus != http.StatusNotFound) {
		return err
	}
	off := &ProviderError{
		Message: "not available on this repository (its plan or settings leave it off)",
		Failure: runtime.FailureClassUnoffered,
	}
	if answered != nil {
		return off.Told(githubSaid(answered.Body))
	}
	return off
}

func (g *githubRepository) read(ctx context.Context) (githubRepositoryRead, error) {
	found := githubRepositoryRead{}
	var err error
	found.record, found.runs, found.pulls, err = g.readAll(ctx)
	if err == nil {
		err = g.stopped
	}
	return found, err
}

func (g *githubRepository) readAll(ctx context.Context) (GitHubRepositoryRecord, []GitHubWorkflowRunRecord, []GitHubOpenPullRequestRecord, error) {
	record, runs, pulls := GitHubRepositoryRecord{}, []GitHubWorkflowRunRecord{}, []GitHubOpenPullRequestRecord{}
	reply, err := g.api.ReposGetWithResponse(ctx, g.owner, g.repo)
	if err != nil {
		return record, runs, pulls, err
	}
	repo := deref(reply.JSON200)
	g.archived = repo.Archived
	branch := cmp.Or(repo.DefaultBranch, "main")
	commit, err := json200(g.api.ReposGetCommitWithResponse(ctx, g.owner, g.repo, branch))
	if err != nil {
		return record, runs, pulls, err
	}
	page, err := json200(g.api.ActionsListWorkflowRunsForRepoWithResponse(ctx, g.owner, g.repo, &githubapi.ActionsListWorkflowRunsForRepoParams{PerPage: new(githubRunsPage)}))
	if err != nil {
		return record, runs, pulls, err
	}
	record = GitHubRepositoryRecord{
		ConnectionRef: g.c.ref, Repository: g.name, Private: repo.Private, Archived: repo.Archived, URL: repo.HTMLURL,
		DefaultBranch: branch, PushedAt: repo.PushedAt, Head: githubHead(commit), Compose: []string{},
		ComposeImages: []GitHubComposeImage{}, Builds: []GitHubBuild{},
	}
	if uses, ok := part(ctx, g, runtime.PartWorkflowPins, func() (githubUsesFound, error) { return g.workflowUses(ctx, branch) }); ok {
		record.Pins, record.CalledWorkflows = uses.pins, uses.called
	}
	// layout is nil where the apps are not read, so no update's images are.
	var layout []string
	if g.optedIn() {
		if apps, ok := part(ctx, g, runtime.PartCompose, func() (githubLayout, error) { return g.apps(ctx, branch, commit.Sha) }); ok {
			record.Compose, record.Updater, layout = apps.compose, apps.updater, apps.compose
			record.ComposeImages, record.Builds = apps.images, apps.builds
		}
	}
	workflows, err := json200(g.api.ActionsListRepoWorkflowsWithResponse(ctx, g.owner, g.repo, &githubapi.ActionsListRepoWorkflowsParams{PerPage: new(githubListPage)}))
	if err != nil {
		return record, runs, pulls, err
	}
	onBranch, read, err := g.branchRuns(ctx, branch, workflows.Workflows)
	if err != nil {
		return record, runs, pulls, err
	}
	aside := githubAsideSuites(slices.Concat(page.WorkflowRuns, read))
	if record.Checks, err = g.branchChecks(ctx, commit.Sha, onBranch, aside); err != nil {
		return record, runs, pulls, err
	}
	if runs, err = g.workflowRuns(ctx, branch, onBranch, page.WorkflowRuns, workflows.Workflows); err != nil {
		return record, runs, pulls, err
	}
	listed, err := json200(g.api.PullsListWithResponse(ctx, g.owner, g.repo, &githubapi.PullsListParams{State: new(githubapi.PullsListParamsStateOpen), PerPage: new(githubPullsPage)}))
	if err != nil {
		return record, runs, pulls, err
	}
	pulls = githubPulls(g.c.ref, g.name, listed)
	heads := g.pullStates(ctx, pulls)
	if record.PullRequestChecks, err = g.pullChecks(ctx, pulls, layout); err != nil {
		return record, runs, pulls, err
	}
	if record.Waiting, err = g.waiting(ctx, page.WorkflowRuns); err != nil {
		return record, runs, pulls, err
	}
	releases, err := json200(g.api.ReposListReleasesWithResponse(ctx, g.owner, g.repo, &githubapi.ReposListReleasesParams{PerPage: new(1)}))
	if err != nil {
		return record, runs, pulls, err
	}
	if len(releases) > 0 {
		record.Release = &GitHubRelease{Tag: releases[0].TagName, URL: releases[0].HTMLURL, PublishedAt: releases[0].PublishedAt}
	}
	if record.Deployments, err = g.deployments(ctx); err != nil {
		return record, runs, pulls, err
	}
	record.Alerts, record.DependabotAlerts = g.alerts(ctx)
	if err := g.pullAlerts(ctx, pulls, record.Alerts); err != nil {
		return record, runs, pulls, err
	}
	artifacts, err := json200(g.api.ActionsListArtifactsForRepoWithResponse(ctx, g.owner, g.repo, &githubapi.ActionsListArtifactsForRepoParams{PerPage: new(githubRunsPage)}))
	if err != nil {
		return record, runs, pulls, err
	}
	record.Artifacts = liveArtifacts(artifacts.Artifacts)
	if rules, ok := part(ctx, g, runtime.PartBranchRules, func() (GitHubRules, error) {
		found, err := json200(g.api.ReposGetBranchRulesWithResponse(ctx, g.owner, g.repo, branch))
		if err != nil {
			return GitHubRules{}, err
		}
		return branchRules(found)
	}); ok {
		record.Rules = &rules
	}
	record.Environments, _ = part(ctx, g, runtime.PartEnvironments, func() ([]GitHubEnvironment, error) {
		found, err := json200(g.api.ReposGetAllEnvironmentsWithResponse(ctx, g.owner, g.repo))
		if err != nil {
			return nil, err
		}
		return githubEnvironments(found.Environments)
	})
	if record.Environments == nil {
		record.Environments = []GitHubEnvironment{}
	}
	record.Runners, _ = part(ctx, g, runtime.PartRunners, func() ([]GitHubRunner, error) {
		found, err := json200(g.api.ActionsListSelfHostedRunnersForRepoWithResponse(ctx, g.owner, g.repo))
		return githubRunners(found.Runners), err
	})
	if record.Runners == nil {
		record.Runners = []GitHubRunner{}
	}
	if record.Images, err = g.images(ctx); err != nil {
		return record, runs, pulls, err
	}
	if access, ok := part(ctx, g, runtime.PartAccess, func() (GitHubAccess, error) { return g.access(ctx, repo, reply.Body) }); ok {
		record.Access = &access
	}
	record.Variables, _ = part(ctx, g, runtime.PartVariables, func() ([]string, error) {
		found, err := json200(g.api.ActionsListRepoVariablesWithResponse(ctx, g.owner, g.repo, &githubapi.ActionsListRepoVariablesParams{PerPage: new(githubListPage)}))
		names := []string{}
		for _, variable := range found.Variables {
			names = append(names, variable.Name)
		}
		return names, err
	})
	return record, runs, pulls, g.pullFailures(ctx, pulls, heads)
}

func githubHead(commit githubapi.Commit) GitHubHead {
	message, _, _ := strings.Cut(commit.Commit.Message, "\n")
	author := ""
	if user, err := commit.Author.AsSimpleUser(); err == nil {
		author = user.Login
	}
	date := commit.Commit.Committer.Date
	if date == "" {
		date = commit.Commit.Author.Date
	}
	return GitHubHead{
		SHA: commit.Sha, Message: strings.TrimRight(message, "\r"), Author: cmp.Or(author, commit.Commit.Author.Name),
		Date: date, URL: commit.HTMLURL,
	}
}

// githubPullRequestEvents are the events whose runs are a pull request's,
// whatever its head branch is called.
var githubPullRequestEvents = map[string]bool{"pull_request": true, "pull_request_target": true}

// branchRuns is the newest run on branch of each active workflow, named as the
// workflow is now, and the page of the branch's runs it read them from. A run
// of a pull request, or one githubAside sets apart, is not the branch's. Where the page is
// full, a workflow it misses (a weekly schedule behind a busy week) is read
// alone.
func (g *githubRepository) branchRuns(ctx context.Context, branch string, workflows []githubapi.Workflow) ([]githubapi.WorkflowRun, []githubapi.WorkflowRun, error) {
	page, err := json200(g.api.ActionsListWorkflowRunsForRepoWithResponse(ctx, g.owner, g.repo, &githubapi.ActionsListWorkflowRunsForRepoParams{Branch: &branch, PerPage: new(githubListPage)}))
	if err != nil {
		return nil, nil, err
	}
	newest := map[int]githubapi.WorkflowRun{}
	take := func(runs []githubapi.WorkflowRun) {
		for _, run := range runs {
			if _, seen := newest[run.WorkflowID]; !seen && !githubAside(run) && !githubPullRequestEvents[run.Event] {
				newest[run.WorkflowID] = run
			}
		}
	}
	take(page.WorkflowRuns)
	found := []githubapi.WorkflowRun{}
	for _, workflow := range workflows {
		if workflow.State != githubapi.WorkflowStateActive {
			continue
		}
		run, seen := newest[workflow.ID]
		if !seen && len(page.WorkflowRuns) == githubListPage {
			alone, err := json200(g.api.ActionsListWorkflowRunsWithResponse(ctx, g.owner, g.repo, strconv.Itoa(workflow.ID), &githubapi.ActionsListWorkflowRunsParams{Branch: &branch, PerPage: new(githubRunsPage)}))
			if err != nil {
				return nil, nil, err
			}
			take(alone.WorkflowRuns)
			run, seen = newest[workflow.ID]
		}
		if seen {
			run.Name = workflow.Name
			found = append(found, run)
		}
	}
	return found, page.WorkflowRuns, nil
}

func githubPulls(ref, repository string, pulls []githubapi.PullRequestSimple) []GitHubOpenPullRequestRecord {
	found := []GitHubOpenPullRequestRecord{}
	for _, pull := range pulls {
		labels := []string{}
		for _, label := range pull.Labels {
			labels = append(labels, label.Name)
		}
		found = append(found, GitHubOpenPullRequestRecord{
			ConnectionRef: ref, Repository: repository,
			Number: pull.Number, Title: pull.Title, URL: pull.HTMLURL, Author: pull.User.Login,
			Draft: pull.Draft, CreatedAt: pull.CreatedAt, UpdatedAt: pull.UpdatedAt, Head: pull.Head.Sha, Base: pull.Base.Sha,
			Branch: pull.Head.Ref, BaseBranch: pull.Base.Ref, Labels: labels, HeadRepository: pull.Head.Repo.FullName,
			CheckRuns: []GitHubCheckRun{},
		})
	}
	return found
}

func githubRunOf(run githubapi.WorkflowRun) GitHubRun {
	return GitHubRun{
		ID: run.ID, Name: run.Name, Status: run.Status, Conclusion: run.Conclusion, Event: run.Event,
		Branch: run.HeadBranch, SHA: run.HeadSha, URL: run.HTMLURL, CreatedAt: run.CreatedAt, UpdatedAt: run.UpdatedAt,
	}
}

// workflowRuns is each workflow's newest run on the default branch (onBranch,
// as branchRuns read them) and on each other branch the page holds of the
// githubRunBranchesKept run most lately, under the workflow's name now, with
// each run's jobs (jobsOf), or kept where HQ holds a completed one GitHub
// has not changed since, which a re-run would. A run keeps the
// name its workflow had when it ran, so runs are grouped by workflow id and
// named by the repository's active workflows. GitHub's own dynamic runs are
// named per run and are not the repository's.
func (g *githubRepository) workflowRuns(ctx context.Context, branch string, onBranch, page []githubapi.WorkflowRun, workflows []githubapi.Workflow) ([]GitHubWorkflowRunRecord, error) {
	current := map[string]string{}
	for _, workflow := range workflows {
		if workflow.State == githubapi.WorkflowStateActive {
			current["id:"+strconv.Itoa(workflow.ID)] = workflow.Name
		}
	}
	chosen := slices.Clone(onBranch)
	seen, branches := map[string]bool{}, map[string]bool{}
	for _, run := range page {
		if githubAside(run) || run.HeadBranch == "" || run.HeadBranch == branch {
			continue
		}
		key := "name:" + run.Name
		if run.WorkflowID != 0 {
			key = "id:" + strconv.Itoa(run.WorkflowID)
		}
		name, active := current[key]
		if seen[run.HeadBranch+"\x00"+key] || (len(current) > 0 && !active) || (!branches[run.HeadBranch] && len(branches) == githubRunBranchesKept) {
			continue
		}
		seen[run.HeadBranch+"\x00"+key], branches[run.HeadBranch] = true, true
		if active {
			run.Name = name
		}
		chosen = append(chosen, run)
	}
	found := []GitHubWorkflowRunRecord{}
	for _, run := range chosen {
		record := GitHubWorkflowRunRecord{ConnectionRef: g.c.ref, Repository: g.name, GitHubRun: githubRunOf(run), Jobs: []GitHubCheckRun{}}
		var err error
		if held, ok := g.ran[run.ID]; ok && run.Status == "completed" && sameInstant(held.UpdatedAt, run.UpdatedAt) {
			record.Kept = true
		} else if record.Jobs, record.Failures, err = g.jobsOf(ctx, run); err != nil {
			return nil, err
		}
		found = append(found, record)
	}
	return found, nil
}

func (g *githubRepository) waiting(ctx context.Context, runs []githubapi.WorkflowRun) ([]GitHubWaitingRun, error) {
	found := []GitHubWaitingRun{}
	for _, run := range runs {
		if run.Status != "waiting" {
			continue
		}
		pending, err := json200(g.api.ActionsGetPendingDeploymentsForRunWithResponse(ctx, g.owner, g.repo, strconv.Itoa(run.ID)))
		if err != nil {
			return nil, err
		}
		environments := map[string]bool{}
		for _, deployment := range pending {
			if deployment.Environment.Name != "" {
				environments[deployment.Environment.Name] = true
			}
		}
		found = append(found, GitHubWaitingRun{GitHubRun: githubRunOf(run), Environments: sortedKeys(environments)})
	}
	return found, nil
}

// liveArtifacts is the artifacts that have not expired, soonest to expire first.
func liveArtifacts(artifacts []githubapi.Artifact) []GitHubArtifact {
	live := []GitHubArtifact{}
	for _, artifact := range artifacts {
		if !artifact.Expired && artifact.ExpiresAt != "" {
			live = append(live, GitHubArtifact{Name: artifact.Name, ExpiresAt: artifact.ExpiresAt, SHA: artifact.WorkflowRun.HeadSha})
		}
	}
	slices.SortStableFunc(live, func(a, b GitHubArtifact) int { return cmp.Compare(a.ExpiresAt, b.ExpiresAt) })
	if len(live) > githubArtifactsKept {
		live = live[:githubArtifactsKept]
	}
	return live
}
