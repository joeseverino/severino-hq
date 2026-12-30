package providers

import (
	"cmp"
	"context"
	"errors"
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
	ActionsVariables:     githubapi.AppPermissionsActionsVariablesRead,
}

// githubReadConcurrency is how many repositories are read at once, each some
// thirty requests under a token of its own. They share the round's ceiling, so
// more at once than it covers would end every round with none read whole.
const githubReadConcurrency = 2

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
)

// githubFailed is the conclusions that fail a check, as HQ declares them.
var githubFailed = nameSet(api.MustWords("GitHubFailingConclusion", "enum"))

// githubRunBranchesKept is the most branches besides the default one whose
// runs a repository's read keeps: the ones run most lately, each a check-runs
// call for its jobs.
const githubRunBranchesKept = 10

// isUpdateBranch is whether a pull request is opened from one of the
// branches HQ's app updates come from: Renovate's, and HQ's own proposals.
func isUpdateBranch(branch string) bool {
	return slices.ContainsFunc([]runtime.GitHubPullBranch{runtime.GitHubPullBranchUpdate, runtime.GitHubPullBranchProposal}, func(prefix runtime.GitHubPullBranch) bool {
		return strings.HasPrefix(branch, string(prefix))
	})
}

// githubPullFilesPage is the one page of files an update's read keeps: one
// that changes more is a person's to review, since HQ read only some.
const githubPullFilesPage = 100

// githubPass is one read of every repository the installations cover, and
// the records of each kind it is read as: a sweep reads it once, whichever of
// the kinds asks first (cached), and each kind reports its share.
type githubPass struct {
	repositories []runtime.GitHubRepositoryRecord
	runs         []runtime.GitHubWorkflowRunRecord
	pulls        []runtime.GitHubOpenPullRequestRecord
	refused      []runtime.RefusedPart
	// unread are the repositories left for a later pass: the allowance ran low.
	unread []string
	err    error
}

// githubPassReaders are the kinds a repository's read is reported as, each
// with the refused parts that are its own: a repository refused whole is
// refused for every kind, and a part for the kind whose records it fills.
func (r *Registry) githubPassReaders() {
	githubShare(r, runtime.ResourceKindGitHubRepository, func(pass githubPass) []runtime.GitHubRepositoryRecord { return pass.repositories },
		func(part runtime.ReadingPartName) bool { return part != runtime.PartPullStates })
	githubShare(r, runtime.ResourceKindGitHubWorkflowRun, func(pass githubPass) []runtime.GitHubWorkflowRunRecord { return pass.runs },
		func(runtime.ReadingPartName) bool { return false })
	githubShare(r, runtime.ResourceKindGitHubOpenPullRequest, func(pass githubPass) []runtime.GitHubOpenPullRequestRecord { return pass.pulls },
		func(part runtime.ReadingPartName) bool { return part == runtime.PartPullStates })
}

func githubShare[T any](r *Registry, kind runtime.ResourceKind, records func(githubPass) []T, owns func(runtime.ReadingPartName) bool) {
	read(r, kind, func(ctx context.Context) ([]T, error) {
		pass, _ := cached(ctx, "github.pass", func() (githubPass, error) { return r.githubRepositories(ctx), nil })
		if ledger, _ := ctx.Value(refusalKey{}).(*refusals); ledger != nil {
			leave(ctx, pass.unread...)
			ledger.mu.Lock()
			for _, refused := range pass.refused {
				if refused.Part == runtime.PartWhole || owns(refused.Part) {
					ledger.entries = append(ledger.entries, refused)
				}
			}
			ledger.mu.Unlock()
		}
		return records(pass), pass.err
	})
	r.leftover(kind)
}

// githubRepositories reads every repository the installations cover, a few at
// once, each in full only when GitHub's change query says it moved since the
// record HQ holds, or HQ says its full read is due or asked for; the rest are
// carried, as one record of each kind that names only it. A repository that
// cannot be read is refused alone, and carried where HQ holds it; every
// repository refused is a refused read.
func (r *Registry) githubRepositories(ctx context.Context) githubPass {
	ledger := &refusals{}
	ctx = context.WithValue(ctx, refusalKey{}, ledger)
	pass := r.githubRead(ctx)
	pass.refused, pass.unread = ledger.entries, ledger.unread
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
	for i, repository := range planOf(ctx).GithubRepositories.Held {
		held[repository.Repository], order[repository.Repository] = repository, i
	}
	// Every pass probes every repository, so one whose event never arrived
	// is read at the next. It reads in full what HQ was asked for, what moved,
	// and what HQ's plan says is due. A query that failed leaves every repository unknown, so each is read
	// in full, as far as the fuse allows.
	asked := r.subjects[string(runtime.ResourceKindGitHubRepository)]
	fingerprints, _ := r.githubFingerprints(ctx, c, names)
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
		g.holding(held[names[i]], due)
		readAt := r.Now().UTC().Format(time.RFC3339)
		found, err := g.read(ctx)
		found.record.Fingerprint, found.record.ReadAt = fingerprints[names[i]], readAt
		records[i], failures[i] = &found, err
	}
	moved, due := []int{}, []int{}
	for i, name := range names {
		standing, isHeld := held[name]
		if fingerprint := fingerprints[name]; !isHeld || fingerprint == "" || fingerprint != standing.Fingerprint || slices.Contains(asked, name) {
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
	// round has spent under half its ceiling and nobody waits on a repository;
	// the rest stay carried and due.
	slices.SortFunc(due, byPlan)
	for at, i := range due {
		if len(asked) > 0 || runtime.GivesWay(ctx) || r.GitHubSpent() >= githubWaitsPast {
			for _, waits := range due[at:] {
				leave(ctx, names[waits])
			}
			break
		}
		read(i, true)
	}
	if err := ctx.Err(); err != nil {
		return githubPass{err: err}
	}
	pass := githubPass{}
	// A repository carried is sent as a record that names only it: HQ keeps the ones it holds.
	carry := func(name string) {
		pass.repositories = append(pass.repositories, runtime.GitHubRepositoryRecord{ConnectionRef: c.ref, Repository: name, Carried: true})
		pass.runs = append(pass.runs, runtime.GitHubWorkflowRunRecord{ConnectionRef: c.ref, Repository: name, Carried: true})
		pass.pulls = append(pass.pulls, runtime.GitHubOpenPullRequestRecord{ConnectionRef: c.ref, Repository: name, Carried: true})
	}
	var refused []error
	for i, name := range names {
		switch {
		case failures[i] != nil:
			refuse(ctx, runtime.PartWhole, c.ref, name, failures[i])
			if limited, ok := errors.AsType[*ProviderError](failures[i]); ok && limited.Limited {
				leave(ctx, name)
			}
			if _, isHeld := held[name]; isHeld {
				carry(name)
				continue
			}
			refused = append(refused, failures[i])
		case records[i] == nil:
			carry(name)
		default:
			pass.repositories = append(pass.repositories, records[i].record)
			pass.runs = append(pass.runs, records[i].runs...)
			pass.pulls = append(pass.pulls, records[i].pulls...)
		}
	}
	if err := everyRefused("every repository refused its reading", refused, len(names)); err != nil {
		return githubPass{err: err}
	}
	return pass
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
	// merges is the client an action merges by, as whose it is (writesAs), and
	// held the grant of theirs it is under, as HQ holds it.
	merges *githubapi.ClientWithResponses
	as     runtime.GitHubMadeAs
	held   string
	// token is the one api sends, for a request outside the generated client,
	// and grant what it holds where writesAs minted it.
	token string
	grant githubapi.AppPermissions
	// checksAt is each commit's check runs, read once in a repository's read,
	// before any of its jobs.
	checksAt map[string][]githubapi.CheckRun
	// failed is why each failing check run failed, by its id, read once: a
	// pull request's head and its branch's runs share their jobs, and what
	// HQ holds is never read again. failedMu guards it.
	failedMu sync.Mutex
	failed   map[int]runtime.JobFailure
	// alerted is each open pull request HQ holds the code scanning alerts of,
	// by its number.
	alerted map[int]runtime.GitHubPullHeld
	// What GitHub keeps as it was written, as HQ holds it: each completed
	// run by its id, each release by its commit, and the Compose layout with
	// the head it was read at.
	ran      map[int]runtime.GitHubRunHeld
	released map[string]runtime.GitHubReleaseHeld
	laidOut  *runtime.GitHubAppsHeld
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
	for _, failure := range held.Failures {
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

// sameInstant is whether two RFC 3339 times, GitHub's and HQ's spelling of
// it, name one instant; never for one that does not parse.
func sameInstant(a, b string) bool {
	at, errA := time.Parse(time.RFC3339, a)
	bt, errB := time.Parse(time.RFC3339, b)
	return errA == nil && errB == nil && at.Equal(bt)
}

// sameCheck is whether a check HQ holds stands as the one read, each moment
// spelled HQ's way or GitHub's.
func sameCheck(held, read runtime.CheckRun) bool {
	if sameInstant(held.StartedAt, read.StartedAt) {
		held.StartedAt = read.StartedAt
	}
	if sameInstant(held.CompletedAt, read.CompletedAt) {
		held.CompletedAt = read.CompletedAt
	}
	return held == read
}

// githubRepositoryRead is what one repository's read reports: its record, its
// workflows' runs and its open pull requests.
type githubRepositoryRead struct {
	record runtime.GitHubRepositoryRecord
	runs   []runtime.GitHubWorkflowRunRecord
	pulls  []runtime.GitHubOpenPullRequestRecord
}

func (r *Registry) githubRepository(ctx context.Context, c githubConnection, name string) *githubRepository {
	g := &githubRepository{r: r, c: c, name: name, failed: map[int]runtime.JobFailure{}, checksAt: map[string][]githubapi.CheckRun{}}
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
// read-only and scans it no more, and HQ measures nothing of it.
func part[T any](ctx context.Context, g *githubRepository, name runtime.ReadingPartName, read func() (T, error)) (T, bool) {
	var zero T
	if g.archived {
		return zero, false
	}
	found, err := read()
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
	failure, _ := runtime.Classify(err)
	answered := refusedBy(err)
	if answered == nil || failure != runtime.FailureClassPermission && answered.HTTPStatus != http.StatusNotFound {
		return err
	}
	return (&ProviderError{
		Message: "not on the plan, or off in the settings",
		Failure: runtime.FailureClassUnoffered,
	}).Told(messageSaid(answered.Body))
}

// read is the repository whole or not at all: a read an allowance ended is
// refused, so HQ's last reading is kept and the plan, ranking it by that
// reading, leads the next round with it. Its refused parts are told only with
// it, in one order however its requests ended.
func (g *githubRepository) read(ctx context.Context) (githubRepositoryRead, error) {
	end, refused := &githubReadEnd{}, &refusals{}
	own := context.WithValue(context.WithValue(ctx, refusalKey{}, refused), githubReadEndKey{}, end)
	found, err := g.readAll(own)
	end.by(err)
	if err := end.err(); err != nil {
		return found, err
	}
	slices.SortFunc(refused.entries, func(a, b runtime.RefusedPart) int {
		return cmp.Or(cmp.Compare(a.Part, b.Part), cmp.Compare(a.Scope, b.Scope), cmp.Compare(a.Reason, b.Reason))
	})
	if ledger, _ := ctx.Value(refusalKey{}).(*refusals); ledger != nil {
		ledger.mu.Lock()
		defer ledger.mu.Unlock()
		ledger.entries = append(ledger.entries, refused.entries...)
	}
	return found, nil
}

// readAll reads the repository and its head commit, then beside each other
// everything only those name, then what the pull requests need of the rest.
func (g *githubRepository) readAll(ctx context.Context) (githubRepositoryRead, error) {
	found := githubRepositoryRead{runs: []runtime.GitHubWorkflowRunRecord{}, pulls: []runtime.GitHubOpenPullRequestRecord{}}
	reply, err := g.api.ReposGetWithResponse(ctx, g.owner, g.repo)
	if err != nil {
		return found, err
	}
	repo := deref(reply.JSON200)
	g.archived = repo.Archived
	branch := cmp.Or(repo.DefaultBranch, "main")
	commit, err := json200(g.api.ReposGetCommitWithResponse(ctx, g.owner, g.repo, branch))
	if err != nil {
		return found, err
	}
	head, err := githubHead(commit)
	if err != nil {
		return found, err
	}
	record := &found.record
	*record = runtime.GitHubRepositoryRecord{
		ConnectionRef: g.c.ref, Repository: g.name, ID: repo.ID, Private: repo.Private, Archived: repo.Archived, URL: repo.HTMLURL,
		DefaultBranch: branch, PushedAt: repo.PushedAt, Head: head, Compose: []string{},
		ComposeImages: []runtime.ComposeImage{}, History: []runtime.MainCommit{},
		Environments: []runtime.DeployEnvironment{}, Runners: []runtime.ActionsRunner{},
	}
	// What a read cannot do without ends it as it fails.
	needed := func(read func() error) func() error {
		return func() error {
			err := read()
			endingRead(ctx).by(err)
			return err
		}
	}
	// layout is nil where the apps are not read, so no update's images are.
	var layout []string
	var heads map[int]githubHeadRuns
	if err := together(
		needed(func() error { return g.readRuns(ctx, &found, branch, commit.Sha) }),
		needed(func() error {
			listed, err := json200(g.api.PullsListWithResponse(ctx, g.owner, g.repo, &githubapi.PullsListParams{State: new(githubapi.PullsListParamsStateOpen), PerPage: new(githubPullsPage)}))
			if err != nil {
				return err
			}
			found.pulls = githubPulls(g.c.ref, g.name, listed)
			heads = g.pullStates(ctx, found.pulls)
			return nil
		}),
		needed(func() (err error) {
			record.Deployments, record.Release, err = g.deployments(ctx)
			return err
		}),
		func() error {
			if uses, ok := part(ctx, g, runtime.PartWorkflowPins, func() (githubUsesFound, error) { return g.workflowUses(ctx, branch) }); ok {
				record.Pins, record.CalledWorkflows, record.Forms = &uses.pins, &uses.called, &uses.forms
			}
			return nil
		},
		func() error {
			if !optedIn(ctx, g.name) {
				return nil
			}
			if apps, ok := part(ctx, g, runtime.PartCompose, func() (githubLayout, error) { return g.apps(ctx, commit.Sha) }); ok {
				record.Compose, record.Updater, layout = apps.compose, apps.updater, apps.compose
				record.ComposeImages, record.CaddyFolders, record.Firewalls, record.History = apps.images, &apps.folders, &apps.walls, apps.history
			}
			return nil
		},
		func() error { record.Alerts, record.DependabotAlerts = g.alerts(ctx); return nil },
		func() error {
			if rules, ok := part(ctx, g, runtime.PartBranchRules, func() (runtime.BranchRules, error) {
				found, err := json200(g.api.ReposGetBranchRulesWithResponse(ctx, g.owner, g.repo, branch))
				if err != nil {
					return runtime.BranchRules{}, err
				}
				return branchRules(found)
			}); ok {
				record.Rules = &rules
			}
			return nil
		},
		func() error {
			if environments, ok := part(ctx, g, runtime.PartEnvironments, func() ([]runtime.DeployEnvironment, error) {
				found, err := json200(g.api.ReposGetAllEnvironmentsWithResponse(ctx, g.owner, g.repo))
				if err != nil {
					return nil, err
				}
				return githubEnvironments(found.Environments)
			}); ok {
				record.Environments = environments
			}
			return nil
		},
		func() error {
			if runners, ok := part(ctx, g, runtime.PartRunners, func() ([]runtime.ActionsRunner, error) {
				found, err := json200(g.api.ActionsListSelfHostedRunnersForRepoWithResponse(ctx, g.owner, g.repo))
				return githubRunners(found.Runners), err
			}); ok {
				record.Runners = runners
			}
			return nil
		},
		func() error {
			if access, ok := part(ctx, g, runtime.PartAccess, func() (runtime.RepositoryAccess, error) { return g.access(ctx, repo, reply.Body) }); ok {
				record.Access = &access
			}
			return nil
		},
		func() error {
			if names, ok := part(ctx, g, runtime.PartVariables, func() ([]string, error) {
				found, err := json200(g.api.ActionsListRepoVariablesWithResponse(ctx, g.owner, g.repo, &githubapi.ActionsListRepoVariablesParams{PerPage: new(githubListPage)}))
				names := []string{}
				for _, variable := range found.Variables {
					names = append(names, variable.Name)
				}
				return names, err
			}); ok {
				record.Variables = &names
			}
			return nil
		},
		func() error {
			if moves, ok := part(ctx, g, runtime.PartMoves, func() ([]runtime.BranchMove, error) { return g.moves(ctx, branch) }); ok {
				record.Moves = &moves
			}
			return nil
		},
	); err != nil {
		return found, err
	}
	// The counts are filed once both have ended, since each check read takes its pull request whole.
	var alerts []map[string]map[string]int
	if err := together(
		needed(func() (err error) {
			record.PullRequestChecks, err = g.pullChecks(ctx, found.pulls, heads, commit.Sha, layout)
			return err
		}),
		func() error { alerts = g.pullAlerts(ctx, found.pulls, record.Alerts); return nil },
	); err != nil {
		return found, err
	}
	for i := range found.pulls {
		found.pulls[i].Alerts = alerts[i]
	}
	return found, g.pullFailures(ctx, found.pulls, heads)
}

// readRuns reads the workflow runs of the repository and the checks on head,
// its default branch's.
func (g *githubRepository) readRuns(ctx context.Context, found *githubRepositoryRead, branch, head string) error {
	var newest, onBranch []githubapi.WorkflowRun
	var workflows []githubapi.Workflow
	if err := together(
		into(&newest, func() ([]githubapi.WorkflowRun, error) {
			page, err := json200(g.api.ActionsListWorkflowRunsForRepoWithResponse(ctx, g.owner, g.repo, &githubapi.ActionsListWorkflowRunsForRepoParams{PerPage: new(githubRunsPage)}))
			return page.WorkflowRuns, err
		}),
		into(&onBranch, func() ([]githubapi.WorkflowRun, error) {
			page, err := json200(g.api.ActionsListWorkflowRunsForRepoWithResponse(ctx, g.owner, g.repo, &githubapi.ActionsListWorkflowRunsForRepoParams{Branch: &branch, PerPage: new(githubListPage)}))
			return page.WorkflowRuns, err
		}),
		into(&workflows, func() ([]githubapi.Workflow, error) {
			listed, err := json200(g.api.ActionsListRepoWorkflowsWithResponse(ctx, g.owner, g.repo, &githubapi.ActionsListRepoWorkflowsParams{PerPage: new(githubListPage)}))
			return listed.Workflows, err
		}),
		func() error { _, err := g.checkRuns(ctx, head); return err },
	); err != nil {
		return err
	}
	latest, err := g.branchRuns(ctx, branch, onBranch, workflows)
	if err != nil {
		return err
	}
	if err := g.timeLimits(ctx, head, latest); err != nil {
		return err
	}
	aside := githubAsideSuites(slices.Concat(newest, onBranch), branch)
	if found.record.CheckRuns, found.record.Failures, err = g.headChecks(ctx, head, latest, aside); err != nil {
		return err
	}
	return together(
		into(&found.runs, func() ([]runtime.GitHubWorkflowRunRecord, error) {
			return g.workflowRuns(ctx, branch, latest, newest, workflows)
		}),
		into(&found.record.Waiting, func() ([]runtime.WaitingRun, error) { return g.waiting(ctx, newest) }),
	)
}

// githubSubject is a commit message's first line.
func githubSubject(message string) string {
	subject, _, _ := strings.Cut(message, "\n")
	return strings.TrimRight(subject, "\r")
}

// moves is each time branch went from one commit to another, newest first, by GitHub's own record of who did it.
func (g *githubRepository) moves(ctx context.Context, branch string) ([]runtime.BranchMove, error) {
	listed, err := json200(g.api.ReposListActivitiesWithResponse(ctx, g.owner, g.repo, &githubapi.ReposListActivitiesParams{Ref: new("refs/heads/" + branch), PerPage: new(githubMovesKept)}))
	moves := []runtime.BranchMove{}
	for _, each := range listed {
		move := runtime.BranchMove{Before: each.Before, After: each.After, How: string(each.ActivityType)}
		if each.Actor.ID != 0 {
			move.Account, move.Login = strconv.Itoa(each.Actor.ID), each.Actor.Login
		}
		moves = append(moves, move)
	}
	return moves, err
}

func githubHead(commit githubapi.Commit) (runtime.HeadCommit, error) {
	author, err := githubNamed(commit.Author)
	date := commit.Commit.Committer.Date
	if date == "" {
		date = commit.Commit.Author.Date
	}
	return runtime.HeadCommit{
		Sha: commit.Sha, Message: githubSubject(commit.Commit.Message), Author: cmp.Or(author.Login, commit.Commit.Author.Name),
		Date: date, URL: commit.HTMLURL,
	}, err
}

// githubPullRequestEvents are the events whose runs are a pull request's,
// whatever its head branch is called.
var githubPullRequestEvents = map[string]bool{"pull_request": true, "pull_request_target": true}

// branchRuns is the newest run on branch of each active workflow, named as the
// workflow is now, from page, the newest of the branch's runs. A run
// of a pull request, or one githubAside sets apart, is not the branch's. Where the page is
// full, a workflow it misses (a weekly schedule behind a busy week) is read
// alone, but for GitHub's own, whose every run is set apart.
func (g *githubRepository) branchRuns(ctx context.Context, branch string, page []githubapi.WorkflowRun, workflows []githubapi.Workflow) ([]githubapi.WorkflowRun, error) {
	newest := map[int]githubapi.WorkflowRun{}
	take := func(runs []githubapi.WorkflowRun) {
		for _, run := range runs {
			if _, seen := newest[run.WorkflowID]; !seen && !githubAside(run) && !githubPullRequestEvents[run.Event] {
				newest[run.WorkflowID] = run
			}
		}
	}
	take(page)
	active := slices.DeleteFunc(slices.Clone(workflows), func(workflow githubapi.Workflow) bool { return workflow.State != githubapi.WorkflowStateActive })
	alone := make([][]githubapi.WorkflowRun, len(active))
	if err := eachTogether(len(active), func(i int) error {
		if _, seen := newest[active[i].ID]; seen || len(page) < githubListPage || strings.HasPrefix(active[i].Path, "dynamic/") {
			return nil
		}
		read, err := json200(g.api.ActionsListWorkflowRunsWithResponse(ctx, g.owner, g.repo, strconv.Itoa(active[i].ID), &githubapi.ActionsListWorkflowRunsParams{Branch: &branch, PerPage: new(githubRunsPage)}))
		alone[i] = read.WorkflowRuns
		return err
	}); err != nil {
		return nil, err
	}
	found := []githubapi.WorkflowRun{}
	for i, workflow := range active {
		take(alone[i])
		if run, seen := newest[workflow.ID]; seen {
			run.Name = workflow.Name
			found = append(found, run)
		}
	}
	return found, nil
}

func githubPulls(ref, repository string, pulls []githubapi.PullRequestSimple) []runtime.GitHubOpenPullRequestRecord {
	found := []runtime.GitHubOpenPullRequestRecord{}
	for _, pull := range pulls {
		labels := []string{}
		for _, label := range pull.Labels {
			labels = append(labels, label.Name)
		}
		found = append(found, runtime.GitHubOpenPullRequestRecord{
			ConnectionRef: ref, Repository: repository,
			Number: pull.Number, Title: pull.Title, URL: pull.HTMLURL, Author: pull.User.Login,
			Draft: pull.Draft, CreatedAt: pull.CreatedAt, UpdatedAt: pull.UpdatedAt, Head: pull.Head.Sha, Base: pull.Base.Sha,
			Branch: pull.Head.Ref, BaseBranch: pull.Base.Ref, Labels: labels, HeadRepository: pull.Head.Repo.FullName,
			CheckRuns: []runtime.CheckRun{},
		})
	}
	return found
}

// workflowRuns is each workflow's newest run on the default branch (onBranch,
// as branchRuns read them) and on each other branch the page holds of the
// githubRunBranchesKept run most lately, under the workflow's name now, with
// each run's jobs (jobsOf), or kept where HQ holds a completed one GitHub
// has not changed since, which a re-run would. A run keeps the
// name its workflow had when it ran, so runs are grouped by workflow id and
// named by the repository's active workflows. GitHub's own dynamic runs are
// named per run and are not the repository's.
func (g *githubRepository) workflowRuns(ctx context.Context, branch string, onBranch, page []githubapi.WorkflowRun, workflows []githubapi.Workflow) ([]runtime.GitHubWorkflowRunRecord, error) {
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
	found := make([]runtime.GitHubWorkflowRunRecord, len(chosen))
	return found, eachTogether(len(chosen), func(i int) (err error) {
		run := chosen[i]
		found[i] = runtime.GitHubWorkflowRunRecord{
			ConnectionRef: g.c.ref, Repository: g.name, ID: run.ID, Name: run.Name, Status: run.Status, Conclusion: run.Conclusion, Event: run.Event,
			Branch: run.HeadBranch, Sha: run.HeadSha, URL: run.HTMLURL, CreatedAt: run.CreatedAt, UpdatedAt: run.UpdatedAt,
		}
		if found[i].Kept = g.holdsRun(run); !found[i].Kept {
			found[i].Jobs, found[i].Failures, err = g.jobsOf(ctx, run)
		}
		return err
	})
}

// holdsRun is whether HQ holds a completed run GitHub has not changed since.
func (g *githubRepository) holdsRun(run githubapi.WorkflowRun) bool {
	held, ok := g.ran[run.ID]
	return ok && run.Status == "completed" && sameInstant(held.UpdatedAt, run.UpdatedAt)
}

func (g *githubRepository) waiting(ctx context.Context, runs []githubapi.WorkflowRun) ([]runtime.WaitingRun, error) {
	found := []runtime.WaitingRun{}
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
		found = append(found, runtime.WaitingRun{
			ID: run.ID, Name: run.Name, Sha: run.HeadSha, URL: run.HTMLURL, CreatedAt: run.CreatedAt, Environments: sortedKeys(environments),
		})
	}
	return found, nil
}
