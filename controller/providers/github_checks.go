package providers

import (
	"context"
	"maps"
	"regexp"
	"slices"
	"strconv"
	"strings"

	"github.com/joeseverino/severino-hq/controller/api"
	"github.com/joeseverino/severino-hq/controller/providers/githubapi"
	"github.com/joeseverino/severino-hq/controller/runtime"
)

// How a repository's checks stand: the default branch's, each open pull
// request's, each workflow run's jobs, and what each failing check says of why.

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
// and of each dispatched on another branch than the one read, whose checks are
// not that branch's word on the commit they ran at.
func githubAsideSuites(runs []githubapi.WorkflowRun, branch string) map[int]bool {
	suites := map[int]bool{}
	for _, run := range runs {
		elsewhere := run.Event == "workflow_dispatch" && run.HeadBranch != branch
		if (elsewhere || githubAside(run)) && run.CheckSuiteID != 0 {
			suites[run.CheckSuiteID] = true
		}
	}
	return suites
}

// headChecks is every check on the default branch's head commit, and why each
// failing one failed. A job of a workflow whose newest run was at an older
// commit fails the branch too: that run's own record says it (workflowRuns).
func (g *githubRepository) headChecks(ctx context.Context, head string, newest []githubapi.WorkflowRun, aside map[int]bool) ([]runtime.CheckRun, map[string]runtime.JobFailure, error) {
	runs, err := g.checkRuns(ctx, head)
	if err != nil {
		return nil, nil, err
	}
	// A check run in a workflow run's suite is that run's job, by the same id.
	workflows := map[int]bool{}
	for _, run := range newest {
		workflows[run.CheckSuiteID] = run.CheckSuiteID != 0
	}
	latest := latestChecks(runs, aside)
	failures := map[string]runtime.JobFailure{}
	err = g.failures(ctx, latest, workflows, failures)
	return checksSaid(latest), stated(failures), err
}

// checksSaid is each check run as HQ is told of it.
func checksSaid(runs []githubapi.CheckRun) []runtime.CheckRun {
	return mapped(runs, func(run githubapi.CheckRun) runtime.CheckRun {
		return runtime.CheckRun{Name: run.Name, Status: string(run.Status), Conclusion: string(run.Conclusion), URL: run.HTMLURL}
	})
}

// checksFailing is the failing checks among checks by name.
func checksFailing(checks []runtime.CheckRun) []string {
	failing := map[string]bool{}
	for _, check := range checks {
		if githubFailed[check.Conclusion] {
			failing[check.Name] = true
		}
	}
	return sortedKeys(failing)
}

// checksEnded is whether any check is said and every one has ended.
func checksEnded(checks []runtime.CheckRun) bool {
	return len(checks) > 0 && !slices.ContainsFunc(checks, func(check runtime.CheckRun) bool { return check.Status != "completed" })
}

// githubFailuresKept is the most failing jobs a commit's checks say why of,
// which is the most job logs read for them.
var githubFailuresKept = api.MustLimit("GitHubRepositoryRecord", "properties", "failures", "maxProperties")

// failures adds why each failing check of runs failed, by its name, until
// githubFailuresKept are read: each check run in one of the workflows' suites
// is that run's job, whose log says, read while the round has not spent
// githubWaitsPast; any other says in its own output.
func (g *githubRepository) failures(ctx context.Context, runs []githubapi.CheckRun, workflows map[int]bool, found map[string]runtime.JobFailure) error {
	for _, run := range runs {
		_, read := found[run.Name]
		if len(found) >= githubFailuresKept || read || !githubFailed[string(run.Conclusion)] {
			continue
		}
		if !workflows[run.CheckSuite.ID] {
			found[run.Name] = githubCheckOutput(run)
			continue
		}
		failure, read := g.failureHeld(run.ID)
		if !read && g.r.GitHubSpent() >= githubWaitsPast {
			continue
		}
		if !read {
			var err error
			if failure, err = g.failure(ctx, run.ID); err != nil {
				return err
			}
			g.failedMu.Lock()
			g.failed[run.ID] = failure
			g.failedMu.Unlock()
		}
		found[run.Name] = failure
	}
	return nil
}

// failureHeld is why a job failed, where HQ holds it or this read has it.
func (g *githubRepository) failureHeld(job int) (runtime.JobFailure, bool) {
	g.failedMu.Lock()
	defer g.failedMu.Unlock()
	failure, held := g.failed[job]
	return failure, held
}

// githubCheckOutput is why a check no workflow owns failed, as its output
// says: its title as the error, and its summary's first lines.
func githubCheckOutput(run githubapi.CheckRun) runtime.JobFailure {
	lines := []string{}
	for line := range strings.SplitSeq(run.Output.Summary, "\n") {
		if text := githubLogLine(line); strings.TrimSpace(text) != "" && len(lines) < githubLogLines {
			lines = append(lines, runtime.Line(text))
		}
	}
	return runtime.JobFailure{Error: runtime.Line(githubLogLine(run.Output.Title)), Log: lines}
}

// stated is the failures that say why, nil for none: a job that failed before
// any step did and carries no annotation, or a check whose output is empty,
// says nothing.
func stated(failures map[string]runtime.JobFailure) map[string]runtime.JobFailure {
	maps.DeleteFunc(failures, func(_ string, failure runtime.JobFailure) bool {
		return failure.Step == "" && failure.Error == "" && len(failure.Log) == 0 && len(failure.Annotations) == 0
	})
	if len(failures) == 0 {
		return nil
	}
	return failures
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
	g.checksAt[sha] = found.CheckRuns
	return found.CheckRuns, nil
}

// suiteChecks is every check run of one check suite, a workflow run's jobs,
// read once in a sweep.
func (g *githubRepository) suiteChecks(ctx context.Context, suite int) ([]githubapi.CheckRun, error) {
	return cached(ctx, "github.suite|"+g.name+"|"+strconv.Itoa(suite), func() ([]githubapi.CheckRun, error) {
		found, err := json200(g.api.ChecksListForSuiteWithResponse(ctx, g.owner, g.repo, strconv.Itoa(suite), &githubapi.ChecksListForSuiteParams{PerPage: new(githubListPage)}))
		return found.CheckRuns, err
	})
}

// jobsOf is a workflow run's jobs, and why each that failed did: the check
// runs of its suite, from its commit's where those were read, else from the
// suite's own.
func (g *githubRepository) jobsOf(ctx context.Context, run githubapi.WorkflowRun) ([]runtime.CheckRun, map[string]runtime.JobFailure, error) {
	if run.CheckSuiteID == 0 {
		return []runtime.CheckRun{}, nil, nil
	}
	checks, read := g.checksAt[run.HeadSha]
	if !read {
		var err error
		if checks, err = g.suiteChecks(ctx, run.CheckSuiteID); err != nil {
			return nil, nil, err
		}
	}
	own := slices.DeleteFunc(latestChecks(checks, nil), func(check githubapi.CheckRun) bool { return check.CheckSuite.ID != run.CheckSuiteID })
	failures := map[string]runtime.JobFailure{}
	if err := g.failures(ctx, own, map[int]bool{run.CheckSuiteID: true}, failures); err != nil {
		return nil, nil, err
	}
	return checksSaid(own), stated(failures), nil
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

// pullChecks reads, for an update's open pull request, what its updater's run
// could not update while its checks fail, and the images its files move where
// compose holds the repository's Compose files, none for one the default
// branch's head, main, holds already (landed); it answers the check names the newest pull request runs: what a pull request
// is checked by, for the rules to require.
func (g *githubRepository) pullChecks(ctx context.Context, pulls []runtime.GitHubOpenPullRequestRecord, heads map[int]githubHeadRuns, main string, compose []string) ([]string, error) {
	landed := map[int]bool{}
	if compose != nil {
		landed = g.landed(ctx, main, pulls, heads)
	}
	if err := eachTogether(len(pulls), func(i int) (err error) {
		if pulls[i].Head == "" || !isUpdateBranch(pulls[i].Branch) {
			return nil
		}
		if len(checksFailing(pulls[i].CheckRuns)) > 0 {
			if pulls[i].ArtifactProblem, err = g.artifactProblem(ctx, pulls[i]); err != nil {
				return err
			}
		}
		if landed[i] {
			pulls[i].Apps = &[]runtime.AppChange{}
		} else if compose != nil && pulls[i].Files != nil {
			pulls[i].Apps = new(g.appChanges(ctx, pulls[i], compose))
		}
		return nil
	}); err != nil {
		return nil, err
	}
	names := map[string]bool{}
	for _, pull := range pulls[:min(1, len(pulls))] {
		for _, check := range pull.CheckRuns {
			names[check.Name] = true
		}
	}
	return sortedKeys(names), nil
}
