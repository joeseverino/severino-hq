package providers

import (
	"context"
	"maps"
	"regexp"
	"strconv"
	"strings"

	"github.com/joeseverino/severino-hq/controller/api"
	"github.com/joeseverino/severino-hq/controller/providers/githubapi"
	"github.com/joeseverino/severino-hq/controller/runtime"
)

// How a repository's checks stand: the default branch's, each open pull
// request's, each workflow run's jobs, and what each failing check says of why.

type GitHubChecks struct {
	State   string   `json:"state"`
	Total   int      `json:"total"`
	Failing []string `json:"failing"`
	Running int      `json:"running"`
	Names   []string `json:"names"`
	// Failures is why each failing check failed, a job by its log and any
	// other by its output, by the check's name (githubFailure).
	Failures map[string]GitHubFailure `json:"failures,omitempty"`
}

// githubNamedCommit is a full commit name in a run's title.
var githubNamedCommit = regexp.MustCompile(`\b[0-9a-f]{40}\b`)

// githubAside is whether a run says nothing of the commit it ran at: one of
// GitHub's own dynamic runs (the dependency graph's, Copilot's), which no
// workflow file of the repository owns, or a run dispatched to check another
// commit, which reports on that commit. A dispatched run's title is its
// run-name or its workflow's name, so a commit named there is the one it was
// asked to check; a push's title is its commit message, which may name any
// commit, so only a dispatch is read this way.
func githubAside(run githubapi.WorkflowRun) bool {
	if run.Event == "dynamic" {
		return true
	}
	if run.Event != "workflow_dispatch" {
		return false
	}
	for _, sha := range githubNamedCommit.FindAllString(run.DisplayTitle, -1) {
		if sha != run.HeadSha {
			return true
		}
	}
	return false
}

// githubAsideSuites is the check suites of the runs githubAside sets apart,
// whose checks are not the repository's word on the commit they ran at.
func githubAsideSuites(runs []githubapi.WorkflowRun) map[int]bool {
	suites := map[int]bool{}
	for _, run := range runs {
		if githubAside(run) && run.CheckSuiteID != 0 {
			suites[run.CheckSuiteID] = true
		}
	}
	return suites
}

// githubWorkflowSuites is the check suites of the repository's own workflow
// runs, whose check runs are their jobs, by the same id.
func githubWorkflowSuites(runs []githubapi.WorkflowRun) map[int]bool {
	suites := map[int]bool{}
	for _, run := range runs {
		if run.Event != "dynamic" && run.CheckSuiteID != 0 {
			suites[run.CheckSuiteID] = true
		}
	}
	return suites
}

// branchChecks is the default branch's checks: its head commit's, and the
// failing jobs of each workflow whose newest run on the branch, at an older
// commit, failed. A workflow that runs on a schedule, by hand or for some
// paths fails the branch until a run of it passes, whatever lands after it;
// the count and the running are the head commit's.
func (g *githubRepository) branchChecks(ctx context.Context, head string, newest []githubapi.WorkflowRun, aside map[int]bool) (GitHubChecks, error) {
	runs, err := g.checkRuns(ctx, head)
	if err != nil {
		return summarizeChecks(nil, aside), err
	}
	checks := summarizeChecks(runs, aside)
	// A check run in a workflow run's suite is that run's job, by the same id.
	workflows := map[int]bool{}
	for _, run := range newest {
		workflows[run.CheckSuiteID] = run.CheckSuiteID != 0
	}
	failing, failures := map[string]bool{}, map[string]GitHubFailure{}
	said := func(runs []githubapi.CheckRun) ([]string, error) {
		jobs := []string{}
		for _, run := range latestChecks(runs, aside) {
			if githubFailed[string(run.Conclusion)] {
				jobs = append(jobs, run.Name)
			}
		}
		return jobs, g.failures(ctx, runs, aside, workflows, failures)
	}
	jobs, err := said(runs)
	if err != nil {
		return checks, err
	}
	for _, name := range jobs {
		failing[name] = true
	}
	for _, run := range newest {
		if run.HeadSha == head || !githubFailed[run.Conclusion] {
			continue
		}
		jobs := []string{}
		if run.CheckSuiteID != 0 {
			found, err := g.suiteChecks(ctx, run.CheckSuiteID)
			if err != nil {
				return checks, err
			}
			if jobs, err = said(found); err != nil {
				return checks, err
			}
		}
		if len(jobs) == 0 {
			jobs = []string{run.Name}
		}
		for _, name := range jobs {
			failing[name] = true
		}
	}
	if len(failing) > 0 {
		checks.State, checks.Failing = "failure", sortedKeys(failing)
	}
	checks.Failures = stated(failures)
	return checks, nil
}

// githubFailuresKept is the most failing jobs a commit's checks say why of,
// which is the most job logs read for them.
var githubFailuresKept = api.MustLimit("GitHubRepositoryChecks", "properties", "failures", "maxProperties")

// failures adds why each failing check of runs failed, by its name, until
// githubFailuresKept are read: each check run in one of the workflows' suites
// is that run's job, whose log says; any other says in its own output.
func (g *githubRepository) failures(ctx context.Context, runs []githubapi.CheckRun, aside, workflows map[int]bool, found map[string]GitHubFailure) error {
	for _, run := range latestChecks(runs, aside) {
		_, read := found[run.Name]
		if len(found) >= githubFailuresKept || read || !githubFailed[string(run.Conclusion)] {
			continue
		}
		if !workflows[run.CheckSuite.ID] {
			found[run.Name] = githubCheckOutput(run)
			continue
		}
		failure, read := g.failed[run.ID]
		if !read {
			var err error
			if failure, err = g.failure(ctx, run.ID); err != nil {
				return err
			}
			if g.failed == nil {
				g.failed = map[int]GitHubFailure{}
			}
			g.failed[run.ID] = failure
		}
		found[run.Name] = failure
	}
	return nil
}

// githubCheckOutput is why a check no workflow owns failed, as its output
// says: its title as the error, and its summary's first lines.
func githubCheckOutput(run githubapi.CheckRun) GitHubFailure {
	lines := []string{}
	for line := range strings.SplitSeq(run.Output.Summary, "\n") {
		if text := githubLogLine(line); strings.TrimSpace(text) != "" && len(lines) < githubLogLines {
			lines = append(lines, runtime.Line(text))
		}
	}
	return GitHubFailure{Error: runtime.Line(githubLogLine(run.Output.Title)), Log: lines}
}

// stated is the failures that say why, nil for none: a job that failed before
// any step did, or a check whose output is empty, says nothing.
func stated(failures map[string]GitHubFailure) map[string]GitHubFailure {
	maps.DeleteFunc(failures, func(_ string, failure GitHubFailure) bool {
		return failure.Step == "" && failure.Error == "" && len(failure.Log) == 0
	})
	if len(failures) == 0 {
		return nil
	}
	return failures
}

// checks is a commit's check runs, each standing as its last run did: a rerun
// that passed is what the commit's state is. A check in a suite aside holds
// is GitHub's own, and left out; one in a suite workflows holds is a job,
// whose failure says why.
func (g *githubRepository) checks(ctx context.Context, sha string, aside, workflows map[int]bool) (GitHubChecks, error) {
	runs, err := g.checkRuns(ctx, sha)
	checks := summarizeChecks(runs, aside)
	if err != nil || workflows == nil {
		return checks, err
	}
	failures := map[string]GitHubFailure{}
	if err := g.failures(ctx, runs, aside, workflows, failures); err != nil {
		return checks, err
	}
	checks.Failures = stated(failures)
	return checks, nil
}

// checkRuns is every check run on a commit, none for no commit, read once
// in a repository's read.
func (g *githubRepository) checkRuns(ctx context.Context, sha string) ([]githubapi.CheckRun, error) {
	if sha == "" {
		return nil, nil
	}
	if found, read := g.checksAt[sha]; read {
		return found, nil
	}
	found, err := json200(g.api.ChecksListForRefWithResponse(ctx, g.owner, g.repo, sha, &githubapi.ChecksListForRefParams{PerPage: new(githubListPage)}))
	if err != nil {
		return nil, err
	}
	if g.checksAt == nil {
		g.checksAt = map[string][]githubapi.CheckRun{}
	}
	g.checksAt[sha] = found.CheckRuns
	return found.CheckRuns, nil
}

// suiteChecks is every check run of one check suite, a workflow run's jobs,
// read once in a repository's read.
func (g *githubRepository) suiteChecks(ctx context.Context, suite int) ([]githubapi.CheckRun, error) {
	if found, read := g.suitesAt[suite]; read {
		return found, nil
	}
	found, err := json200(g.api.ChecksListForSuiteWithResponse(ctx, g.owner, g.repo, strconv.Itoa(suite), &githubapi.ChecksListForSuiteParams{PerPage: new(githubListPage)}))
	if err != nil {
		return nil, err
	}
	if g.suitesAt == nil {
		g.suitesAt = map[int][]githubapi.CheckRun{}
	}
	g.suitesAt[suite] = found.CheckRuns
	return found.CheckRuns, nil
}

// jobsOf is a workflow run's jobs, and why each that failed did: the check
// runs of its suite, from its commit's where those were read, else from the
// suite's own.
func (g *githubRepository) jobsOf(ctx context.Context, run githubapi.WorkflowRun) ([]GitHubCheckRun, map[string]GitHubFailure, error) {
	jobs := []GitHubCheckRun{}
	if run.CheckSuiteID == 0 {
		return jobs, nil, nil
	}
	checks, read := g.checksAt[run.HeadSha]
	if !read {
		var err error
		if checks, err = g.suiteChecks(ctx, run.CheckSuiteID); err != nil {
			return nil, nil, err
		}
	}
	own := []githubapi.CheckRun{}
	for _, check := range latestChecks(checks, nil) {
		if check.CheckSuite.ID == run.CheckSuiteID {
			own = append(own, check)
			jobs = append(jobs, GitHubCheckRun{Name: check.Name, Status: string(check.Status), Conclusion: string(check.Conclusion)})
		}
	}
	failures := map[string]GitHubFailure{}
	if err := g.failures(ctx, own, nil, map[int]bool{run.CheckSuiteID: true}, failures); err != nil {
		return nil, nil, err
	}
	return jobs, stated(failures), nil
}

// latestChecks is the last run of each check by name, in the order each name
// first appears, leaving out any in a suite aside holds.
func latestChecks(runs []githubapi.CheckRun, aside map[int]bool) []githubapi.CheckRun {
	latest := map[string]githubapi.CheckRun{}
	order := []string{}
	for _, run := range runs {
		if aside[run.CheckSuite.ID] {
			continue
		}
		previous, seen := latest[run.Name]
		if !seen {
			order = append(order, run.Name)
		}
		if !seen || run.StartedAt > previous.StartedAt || (run.StartedAt == previous.StartedAt && run.ID >= previous.ID) {
			latest[run.Name] = run
		}
	}
	found := make([]githubapi.CheckRun, 0, len(order))
	for _, name := range order {
		found = append(found, latest[name])
	}
	return found
}

func summarizeChecks(runs []githubapi.CheckRun, aside map[int]bool) GitHubChecks {
	latest := latestChecks(runs, aside)
	failing, names := map[string]bool{}, map[string]bool{}
	running := 0
	for _, run := range latest {
		name := run.Name
		if githubFailed[string(run.Conclusion)] {
			failing[name] = true
		}
		if githubRunning[string(run.Status)] {
			running++
		}
		if name != "" {
			names[name] = true
		}
	}
	state := ""
	switch {
	case len(failing) > 0:
		state = "failure"
	case running > 0:
		state = "pending"
	case len(latest) > 0:
		state = "success"
	}
	return GitHubChecks{State: state, Total: len(latest), Failing: sortedKeys(failing), Running: running, Names: sortedKeys(names)}
}

// pullChecks reads each open pull request's head checks onto it, why each of
// its failing jobs failed, and, for an update's, the files it changes, what
// its updater's run could not update and the images it moves where compose
// holds the repository's Compose files; it answers the check names the newest
// pull request runs: what a pull request is checked by, for the rules to
// require.
func (g *githubRepository) pullChecks(ctx context.Context, pulls []GitHubOpenPullRequestRecord, aside, workflows map[int]bool, compose []string) ([]string, error) {
	for i := range pulls {
		if pulls[i].Head == "" {
			continue
		}
		checks, err := g.checks(ctx, pulls[i].Head, aside, workflows)
		if err != nil {
			return nil, err
		}
		pulls[i].Checks = &checks
		if !strings.HasPrefix(pulls[i].Branch, githubUpdateBranch) {
			continue
		}
		if checks.State == "failure" {
			if pulls[i].ArtifactProblem, err = g.artifactProblem(ctx, pulls[i]); err != nil {
				return nil, err
			}
		}
		files, err := json200(g.api.PullsListFilesWithResponse(ctx, g.owner, g.repo, strconv.Itoa(pulls[i].Number), &githubapi.PullsListFilesParams{PerPage: new(githubPullFilesPage)}))
		if err != nil {
			return nil, err
		}
		pulls[i].Files = pullFiles(files)
		whole, err := json200(g.api.PullsGetWithResponse(ctx, g.owner, g.repo, strconv.Itoa(pulls[i].Number)))
		if err != nil {
			return nil, err
		}
		pulls[i].ChangedFiles = whole.ChangedFiles
		if compose != nil {
			pulls[i].Apps = g.appChanges(ctx, pulls[i], compose)
		}
	}
	if len(pulls) == 0 || pulls[0].Checks == nil {
		return []string{}, nil
	}
	return pulls[0].Checks.Names, nil
}

func pullFiles(entries []githubapi.DiffEntry) []GitHubPullFile {
	found := []GitHubPullFile{}
	for _, entry := range entries {
		app, _ := appDirectory(entry.Filename)
		found = append(found, GitHubPullFile{Path: entry.Filename, Status: string(entry.Status), Additions: entry.Additions, Deletions: entry.Deletions, App: app})
	}
	return found
}
